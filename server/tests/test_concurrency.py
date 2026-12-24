"""The core guarantee, hammered from threads: a seat can never be sold twice."""

import random
import threading

from app import db, services


def _fresh_db(tmp_path, monkeypatch, name="conc.db"):
    monkeypatch.setenv("SEATDROP_DB", str(tmp_path / name))
    db.init_db()


def _pick_seats(n, offset=0):
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT id FROM seats ORDER BY id LIMIT ? OFFSET ?", (n, offset)
        ).fetchall()
        return [r["id"] for r in rows]
    finally:
        conn.close()


def test_forty_threads_one_seat_exactly_one_winner(tmp_path, monkeypatch):
    _fresh_db(tmp_path, monkeypatch)
    (sid,) = _pick_seats(1)

    results = []
    lock = threading.Lock()

    def worker():
        conn = db.get_conn()
        try:
            services.create_hold(conn, 1, [sid], ttl=60)
            with lock:
                results.append("won")
        except services.SeatUnavailable:
            with lock:
                results.append("lost")
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("won") == 1, f"exactly one winner expected, got {results.count('won')}"
    assert results.count("lost") == 39

    conn = db.get_conn()
    try:
        holds = conn.execute(
            "SELECT COUNT(*) AS c FROM holds WHERE seat_id = ?", (sid,)
        ).fetchone()["c"]
        assert holds == 1  # no orphan/duplicate holds
    finally:
        conn.close()


def test_rush_pool_never_double_sells(tmp_path, monkeypatch):
    """60 racing buyers, 5 seats, each buyer: hold 1-3 seats then checkout."""
    _fresh_db(tmp_path, monkeypatch, "rush.db")
    pool = _pick_seats(5)
    errors = []
    lock = threading.Lock()

    def buyer(i):
        rng = random.Random(i)
        conn = db.get_conn()
        try:
            picks = rng.sample(pool, k=rng.randint(1, 3))
            try:
                hold, _ = services.create_hold(conn, 1, picks, ttl=60)
            except services.SeatUnavailable:
                return  # someone beat us to part of the pick; that's normal
            try:
                services.checkout(conn, hold["token"], customer=f"fan-{i}")
            except services.InvalidHold:
                pass
        except Exception as e:  # noqa: BLE001 — any unexpected error fails the test
            with lock:
                errors.append(repr(e))
        finally:
            conn.close()

    threads = [threading.Thread(target=buyer, args=(i,)) for i in range(60)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors

    conn = db.get_conn()
    try:
        # THE invariant: no seat in more than one paid order.
        doubles = conn.execute(
            "SELECT COUNT(*) AS c FROM ("
            "  SELECT seat_id FROM paid_seat_sales "
            "  GROUP BY seat_id HAVING COUNT(*) > 1"
            ")"
        ).fetchone()["c"]
        assert doubles == 0, "double sale detected!"

        # every seat's stored status matches its order/hold reality
        orphans = conn.execute(
            """
            SELECT COUNT(*) AS c FROM seats s
            WHERE s.status = 'sold'
              AND s.id NOT IN (SELECT seat_id FROM paid_seat_sales)
            """
        ).fetchone()["c"]
        assert orphans == 0, "seat marked sold with no paid order"

        sold = conn.execute(
            "SELECT COUNT(*) AS c FROM seats WHERE status = 'sold'"
        ).fetchone()["c"]
        # sold seats == distinct seats across paid orders (no overlaps)
        distinct = conn.execute(
            "SELECT COUNT(DISTINCT seat_id) AS c FROM paid_seat_sales"
        ).fetchone()["c"]
        assert sold == distinct
        assert sold > 0, "rush should have sold something"
    finally:
        conn.close()


def test_expired_hold_races_with_new_buyer(tmp_path, monkeypatch):
    """A new buyer grabbing an expired-held seat must not corrupt the old hold."""
    _fresh_db(tmp_path, monkeypatch, "exp.db")
    (sid,) = _pick_seats(1)

    conn1 = db.get_conn()
    hold1, _ = services.create_hold(conn1, 1, [sid], ttl=0.05)
    import time

    time.sleep(0.06)  # let it expire

    conn2 = db.get_conn()
    try:
        hold2, _ = services.create_hold(conn2, 1, [sid], ttl=60)
        services.checkout(conn2, hold2["token"], "new-buyer")
    finally:
        conn2.close()

    # the old token is dead
    conn3 = db.get_conn()
    try:
        try:
            services.checkout(conn3, hold1["token"], "old-buyer")
            raise AssertionError("expired token must not check out")
        except services.InvalidHold:
            pass

        doubles = conn3.execute(
            "SELECT COUNT(*) AS c FROM ("
            "  SELECT seat_id FROM paid_seat_sales "
            "  GROUP BY seat_id HAVING COUNT(*) > 1"
            ")"
        ).fetchone()["c"]
        assert doubles == 0
        status = conn3.execute(
            "SELECT status FROM seats WHERE id = ?", (sid,)
        ).fetchone()["status"]
        assert status == "sold"
    finally:
        conn3.close()
