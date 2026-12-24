"""Core domain logic for SeatDrop: inventory, timed holds, atomic checkout, refunds.

Every mutating function runs inside an explicit BEGIN IMMEDIATE transaction and is
all-or-nothing. The invariant we protect above all others:

    **A seat can appear in at most one paid order.**

`release_expired` is called at the top of every mutating/read path (and once per
second by the background sweeper) so an expired hold always frees its seat before
anyone can act on it.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

MAX_SEATS_PER_HOLD = 10
DEFAULT_TTL = 600.0


# --------------------------------------------------------------------------- errors

class SeatUnavailable(Exception):
    def __init__(self, seat_id: int):
        super().__init__(f"seat {seat_id} is not available")
        self.seat_id = seat_id


class InvalidHold(Exception):
    """Hold token is unknown, already consumed, or expired."""


class TooManySeats(Exception):
    pass


class OrderNotFound(Exception):
    def __init__(self, order_id: int):
        super().__init__(f"order {order_id} not found")
        self.order_id = order_id


class EventNotFound(Exception):
    def __init__(self, event_id: int):
        super().__init__(f"event {event_id} not found")
        self.event_id = event_id


# --------------------------------------------------------------------------- helpers

def now() -> float:
    return time.time()


def _rollback_if(conn) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def release_expired(conn) -> list[dict[str, Any]]:
    """Free seats whose holds have expired. Caller must hold the write lock
    (BEGIN IMMEDIATE). Returns seat-change payloads for live broadcast."""
    t = now()
    rows = conn.execute(
        "SELECT id, seat_id FROM holds WHERE expires_at <= ?", (t,)
    ).fetchall()
    changes: list[dict[str, Any]] = []
    for h in rows:
        cur = conn.execute(
            "UPDATE seats SET status = 'available' WHERE id = ? AND status = 'held'",
            (h["seat_id"],),
        )
        conn.execute("DELETE FROM holds WHERE id = ?", (h["id"],))
        if cur.rowcount:
            seat = conn.execute(
                "SELECT id, event_id FROM seats WHERE id = ?", (h["seat_id"],)
            ).fetchone()
            changes.append(
                {"id": seat["id"], "event_id": seat["event_id"], "status": "available"}
            )
    return changes


# --------------------------------------------------------------------------- reads

def has_expired_holds(conn) -> bool:
    """Read-only pre-check: are there holds the sweeper/writer should free?"""
    row = conn.execute(
        "SELECT 1 AS x FROM holds WHERE expires_at <= ? LIMIT 1", (now(),)
    ).fetchone()
    return row is not None


def get_seatmap(conn, event_id: int) -> dict[str, Any]:
    """Pure read on a WAL snapshot. Expired holds are released beforehand by
    the caller through the single-writer queue (see has_expired_holds)."""
    conn.execute("BEGIN")  # deferred read transaction -> consistent snapshot
    try:
        event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if event is None:
            raise EventNotFound(event_id)
        rows = conn.execute(
            """
            SELECT s.id, s.section, s.row_label, s.seat_no, s.price_cents, s.status,
                   h.expires_at AS hold_expires_at
            FROM seats s
            LEFT JOIN holds h ON h.seat_id = s.id
            WHERE s.event_id = ?
            ORDER BY s.section, s.row_label, s.seat_no
            """,
            (event_id,),
        ).fetchall()
        counts = {"available": 0, "held": 0, "sold": 0}
        seats = []
        for r in rows:
            counts[r["status"]] += 1
            seats.append(
                {
                    "id": r["id"],
                    "section": r["section"],
                    "row": r["row_label"],
                    "no": r["seat_no"],
                    "price_cents": r["price_cents"],
                    "status": r["status"],
                    "hold_expires_at": r["hold_expires_at"],
                }
            )
        conn.execute("COMMIT")
        return {"event": dict(event), "counts": counts, "seats": seats}
    except Exception:
        _rollback_if(conn)
        raise


def order_to_dict(conn, order_id: int) -> dict[str, Any]:
    o = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if o is None:
        raise OrderNotFound(order_id)
    items = conn.execute(
        """
        SELECT s.id AS seat_id, s.section, s.row_label, s.seat_no, oi.price_cents
        FROM order_items oi
        JOIN seats s ON s.id = oi.seat_id
        WHERE oi.order_id = ?
        ORDER BY s.section, s.row_label, s.seat_no
        """,
        (order_id,),
    ).fetchall()
    return {
        "id": o["id"],
        "customer": o["customer"],
        "status": o["status"],
        "total_cents": o["total_cents"],
        "created_at": o["created_at"],
        "items": [dict(i) for i in items],
    }


# --------------------------------------------------------------------------- writes

def create_hold(
    conn, event_id: int, seat_ids: list[int], ttl: float = DEFAULT_TTL
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Atomically hold seats under one token. All-or-nothing."""
    seat_ids = list(dict.fromkeys(seat_ids))  # de-dupe, keep order
    if not seat_ids:
        raise TooManySeats("no seats requested")
    if len(seat_ids) > MAX_SEATS_PER_HOLD:
        raise TooManySeats(f"at most {MAX_SEATS_PER_HOLD} seats per hold")

    conn.execute("BEGIN IMMEDIATE")
    try:
        release_expired(conn)
        for sid in seat_ids:
            row = conn.execute(
                "SELECT id, status FROM seats WHERE id = ? AND event_id = ?",
                (sid, event_id),
            ).fetchone()
            if row is None or row["status"] != "available":
                _rollback_if(conn)
                raise SeatUnavailable(sid)

        token = uuid.uuid4().hex
        exp = now() + ttl
        t = now()
        for sid in seat_ids:
            conn.execute(
                "INSERT INTO holds (seat_id, token, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (sid, token, exp, t),
            )
            conn.execute(
                "UPDATE seats SET status = 'held' WHERE id = ?", (sid,)
            )
        conn.execute("COMMIT")
        changes = [
            {"id": sid, "event_id": event_id, "status": "held"} for sid in seat_ids
        ]
        return {"token": token, "expires_at": exp, "seat_ids": seat_ids}, changes
    except Exception:
        _rollback_if(conn)
        raise


def checkout(
    conn, token: str, customer: str = "Guest"
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Consume a hold token and buy every seat under it, all-or-nothing.

    Idempotent: re-posting a consumed token returns the original order.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT id FROM orders WHERE checkout_token = ?", (token,)
        ).fetchone()
        if existing:
            conn.execute("ROLLBACK")
            return order_to_dict(conn, existing["id"]), []

        release_expired(conn)
        holds = conn.execute(
            """
            SELECT h.id AS hold_id, h.expires_at,
                   s.id AS seat_id, s.event_id, s.section, s.row_label,
                   s.seat_no, s.price_cents, s.status
            FROM holds h
            JOIN seats s ON s.id = h.seat_id
            WHERE h.token = ?
            """,
            (token,),
        ).fetchall()
        if not holds:
            _rollback_if(conn)
            raise InvalidHold("hold token unknown, consumed or expired")

        # Every seat must still be held under this token (we hold the write
        # lock, so nothing can change underneath us here).
        for h in holds:
            if h["status"] != "held":
                _rollback_if(conn)
                raise InvalidHold("seat no longer held by this token")

        total = sum(h["price_cents"] for h in holds)
        t = now()
        cur = conn.execute(
            "INSERT INTO orders (checkout_token, customer, total_cents, created_at) "
            "VALUES (?, ?, ?, ?)",
            (token, customer, total, t),
        )
        order_id = cur.lastrowid
        changes = []
        for h in holds:
            conn.execute(
                "INSERT INTO order_items (order_id, seat_id, price_cents) "
                "VALUES (?, ?, ?)",
                (order_id, h["seat_id"], h["price_cents"]),
            )
            conn.execute(
                "UPDATE seats SET status = 'sold' WHERE id = ? AND status = 'held'",
                (h["seat_id"],),
            )
            conn.execute("DELETE FROM holds WHERE id = ?", (h["hold_id"],))
            changes.append(
                {"id": h["seat_id"], "event_id": h["event_id"], "status": "sold"}
            )
        conn.execute("COMMIT")
        return order_to_dict(conn, order_id), changes
    except Exception:
        _rollback_if(conn)
        raise


def refund_order(
    conn, order_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Refund a paid order and return its seats to the pool (idempotent)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        o = conn.execute(
            "SELECT id, status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if o is None:
            _rollback_if(conn)
            raise OrderNotFound(order_id)
        if o["status"] == "refunded":
            conn.execute("ROLLBACK")
            return order_to_dict(conn, order_id), []

        conn.execute(
            "UPDATE orders SET status = 'refunded' WHERE id = ?", (order_id,)
        )
        rows = conn.execute(
            """
            SELECT s.id, s.event_id
            FROM order_items oi
            JOIN seats s ON s.id = oi.seat_id
            WHERE oi.order_id = ?
            """,
            (order_id,),
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE seats SET status = 'available' WHERE id = ? AND status = 'sold'",
                (r["id"],),
            )
        conn.execute("COMMIT")
        changes = [
            {"id": r["id"], "event_id": r["event_id"], "status": "available"}
            for r in rows
        ]
        return order_to_dict(conn, order_id), changes
    except Exception:
        _rollback_if(conn)
        raise


def admin_stats(conn, event_id: int = 1) -> dict[str, Any]:
    """Pure read on a WAL snapshot (expiry handled by the caller)."""
    conn.execute("BEGIN")
    try:
        event = conn.execute(
            "SELECT id, name FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if event is None:
            raise EventNotFound(event_id)
        counts = {
            r["status"]: r["c"]
            for r in conn.execute(
                "SELECT status, COUNT(*) AS c FROM seats WHERE event_id = ? GROUP BY status",
                (event_id,),
            ).fetchall()
        }
        for k in ("available", "held", "sold"):
            counts.setdefault(k, 0)

        revenue = conn.execute(
            "SELECT COALESCE(SUM(total_cents), 0) AS v FROM orders WHERE status = 'paid'"
        ).fetchone()["v"]
        paid_orders = conn.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE status = 'paid'"
        ).fetchone()["c"]
        refunded = conn.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE status = 'refunded'"
        ).fetchone()["c"]
        expiring_soon = conn.execute(
            "SELECT COUNT(*) AS c FROM holds WHERE expires_at <= ?", (now() + 15.0,)
        ).fetchone()["c"]
        recent = conn.execute(
            "SELECT id, customer, total_cents, status, created_at "
            "FROM orders ORDER BY id DESC LIMIT 10"
        ).fetchall()

        # Invariant check: a seat in more than one paid order would be a double sale.
        double_sales = conn.execute(
            "SELECT COUNT(*) AS c FROM ("
            "  SELECT seat_id FROM paid_seat_sales GROUP BY seat_id HAVING COUNT(*) > 1"
            ")"
        ).fetchone()["c"]

        conn.execute("COMMIT")
        return {
            "event": dict(event),
            "counts": counts,
            "revenue_cents": revenue,
            "paid_orders": paid_orders,
            "refunded_orders": refunded,
            "expiring_soon": expiring_soon,
            "double_sales": double_sales,
            "recent_orders": [dict(r) for r in recent],
        }
    except Exception:
        _rollback_if(conn)
        raise


# --------------------------------------------------------------------------- seed

def seed_event(
    conn,
    name: str = "Neon Pulse Live — Opening Night",
    venue: str = "Meridian Hall, Kolkata",
) -> int:
    """Create the demo event: 5 sections x 20 rows x 20 seats = 2,000 seats."""
    sections = [
        ("Orchestra", 5000),
        ("Parquet", 4500),
        ("Mezzanine", 3500),
        ("Balcony", 2500),
        ("Gallery", 1500),
    ]
    cur = conn.execute(
        "INSERT INTO events (name, venue, starts_at) VALUES (?, ?, ?)",
        (name, venue, "2027-03-14T19:30:00"),
    )
    event_id = cur.lastrowid
    letters = [chr(ord("A") + i) for i in range(20)]
    batch = []
    for sec_name, price in sections:
        for row in letters:
            for seat_no in range(1, 21):
                batch.append((event_id, sec_name, row, seat_no, price))
    conn.executemany(
        "INSERT INTO seats (event_id, section, row_label, seat_no, price_cents) "
        "VALUES (?, ?, ?, ?, ?)",
        batch,
    )
    return event_id
