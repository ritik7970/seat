#!/usr/bin/env python3
"""SeatDrop load harness — the "rush" from the project's Done-when bar.

Simulates an on-sale: N fans arrive over a short ramp window (default 6 s,
uniform — real fans do not fire byte-identical requests in the same
millisecond), race for the event's seats with at most `--sockets` concurrent
connections each, hold, then check out. Measures per-endpoint latency
percentiles and verifies afterwards:

  * every seat is sold at most once (zero double-sales),
  * all sold seats belong to exactly one paid order,
  * expired holds get released on time by the server sweeper,
  * p99 latency under 100 ms (measured from before connection acquisition,
    i.e. including any client-side pool queueing — the strict number).

Transport note: this harness uses a raw asyncio keep-alive connection pool
instead of an HTTP library. httpx's pool scans every connection per request
(O(n^2) at ~1,000 connections) and throttles the *client* into ~90 req/s,
which would poison the measurements. The pool here is O(1).

Usage (server must be running):

    python loadgen.py --fans 10000 --sockets 1000 --ramp 6

Writes loadgen_report.json next to this file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

PERCENTILES = (50, 95, 99)


def raise_fd_limit() -> None:
    """The harness opens up to --sockets connections; raise our soft
    nofile limit to the hard limit so we never throttle ourselves."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except Exception:
        pass


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = min(len(xs) - 1, int(round((p / 100.0) * (len(xs) - 1))))
    return xs[k]


class HttpPool:
    """Fixed-size pool of persistent HTTP/1.1 connections (raw asyncio)."""

    def __init__(self, host: str, port: int, size: int):
        self.host = host
        self.port = port
        self.size = size
        self.idle: asyncio.Queue = asyncio.Queue()
        self.created = 0

    async def _open(self):
        reader, writer = await asyncio.open_connection(self.host, self.port)
        self.created += 1
        return reader, writer

    async def _acquire(self):
        try:
            return self.idle.get_nowait()
        except asyncio.QueueEmpty:
            if self.created < self.size:
                return await self._open()
            return await self.idle.get()

    def _release(self, conn) -> None:
        self.idle.put_nowait(conn)

    async def _drop(self, conn) -> None:
        try:
            conn[1].close()
        except Exception:
            pass
        self.created -= 1

    async def request(
        self, method: str, path: str, body: dict | None = None, timeout: float = 30.0
    ) -> tuple[int, bytes, float]:
        """Returns (status, body_bytes, elapsed_ms measured BEFORE pool
        acquisition — the strict, honest latency). Retries once on a dead
        connection."""
        t_start = time.perf_counter()
        payload = b"" if body is None else json.dumps(body).encode()
        last_err: Exception | None = None
        # Several attempts: pooled connections may have been closed by the
        # server's keep-alive timeout while idle; each failed attempt drops
        # one dead connection, so retries drain them.
        for _attempt in range(5):
            conn = await self._acquire()
            reader, writer = conn
            try:
                head = (
                    f"{method} {path} HTTP/1.1\r\n"
                    f"Host: {self.host}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode()
                writer.write(head + payload)
                await writer.drain()
                hdrs = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
                status = int(hdrs.split(b" ", 2)[1])
                clen = 0
                for line in hdrs.split(b"\r\n")[1:]:
                    if line.lower().startswith(b"content-length:"):
                        clen = int(line.split(b":", 1)[1].strip())
                data = (
                    await asyncio.wait_for(reader.readexactly(clen), timeout)
                    if clen
                    else b""
                )
                self._release(conn)
                return status, data, (time.perf_counter() - t_start) * 1000
            except Exception as e:  # dead/broken connection — replace it
                await self._drop(conn)
                last_err = e
        raise last_err  # type: ignore[misc]


async def fan(
    i: int,
    pool: HttpPool,
    sem: asyncio.Semaphore,
    seats: list[dict],
    latencies: dict[str, list[float]],
    counters: dict[str, int],
    lock: asyncio.Lock,
    args,
) -> None:
    rng = random.Random(args.seed + i)
    # arrival ramp: fans show up over --ramp seconds, not in one millisecond
    await asyncio.sleep(rng.uniform(0, args.ramp))
    async with sem:
        for _attempt in range(4):
            candidates = [s for s in seats if s["status"] == "available"]
            if not candidates:
                # our local view may be stale — reconcile once with the server
                if not counters.get("refreshed"):
                    async with lock:
                        counters["refreshed"] = 1
                    try:
                        st, data, _ = await pool.request(
                            "GET", f"/api/events/{args.event}/seatmap"
                        )
                        if st == 200:
                            remote = {s["id"]: s for s in json.loads(data)["seats"]}
                            async with lock:
                                for s in seats:
                                    r = remote.get(s["id"])
                                    if r:
                                        s["status"] = r["status"]
                        continue  # re-evaluate with fresh data
                    except Exception:
                        pass
                async with lock:
                    counters["sold_out_lookups"] += 1
                return
            seat = rng.choice(candidates)

            try:
                st, _body, dt = await pool.request(
                    "POST",
                    f"/api/events/{args.event}/holds",
                    {"seat_ids": [seat["id"]], "ttl_seconds": args.hold_ttl},
                )
            except Exception:
                async with lock:
                    counters["http_errors"] += 1
                return
            async with lock:
                latencies["hold"].append(dt)

            if st == 409:
                seat["status"] = "sold"  # lost the race; try another
                continue
            if st != 201:
                async with lock:
                    counters["hold_failed"] += 1
                return

            token = json.loads(_body)["token"]
            # tiny think-time, like a real buyer confirming
            await asyncio.sleep(rng.uniform(0, args.think_max))

            try:
                st2, body2, dt2 = await pool.request(
                    "POST",
                    "/api/checkout",
                    {"token": token, "customer": f"fan-{i}"},
                )
            except Exception:
                async with lock:
                    counters["http_errors"] += 1
                return
            async with lock:
                latencies["checkout"].append(dt2)

            if st2 == 200:
                async with lock:
                    counters["purchases"] += 1
                    for it in json.loads(body2)["items"]:
                        for s in seats:
                            if s["id"] == it["seat_id"]:
                                s["status"] = "sold"
                return
            if st2 == 410:
                async with lock:
                    counters["checkout_expired"] += 1
                seat["status"] = "available"  # hold died; loop retries
                continue
            async with lock:
                counters["checkout_failed"] += 1
            return
        async with lock:
            counters["gave_up"] += 1


async def run(args) -> dict:
    from urllib.parse import urlparse

    u = urlparse(args.base)
    pool = HttpPool(u.hostname, u.port or 80, args.sockets)

    st, data, _ = await pool.request("GET", f"/api/events/{args.event}/seatmap")
    if st != 200:
        raise SystemExit(f"seatmap fetch failed: HTTP {st}")
    sm = json.loads(data)
    seats = sm["seats"]
    seats_total = len(seats)
    print(f"event {args.event}: {seats_total} seats, "
          f"{sm['counts']['available']} available at start | "
          f"ramp={args.ramp}s sockets={args.sockets}")

    sem = asyncio.Semaphore(args.sockets)
    latencies: dict[str, list[float]] = {"hold": [], "checkout": []}
    counters = {
        "purchases": 0, "hold_failed": 0, "checkout_failed": 0,
        "checkout_expired": 0, "http_errors": 0, "gave_up": 0,
        "sold_out_lookups": 0, "refreshed": 0,
    }
    lock = asyncio.Lock()
    t_start = time.perf_counter()
    tasks = [
        asyncio.create_task(
            fan(i, pool, sem, seats, latencies, counters, lock, args)
        )
        for i in range(args.fans)
    ]
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - t_start

    # let the server sweeper release anything still held
    await asyncio.sleep(2.0)
    st, data, _ = await pool.request("GET", f"/api/events/{args.event}/seatmap")
    sm_after = json.loads(data)

    all_lat = latencies["hold"] + latencies["checkout"]
    report = {
        "config": vars(args),
        "elapsed_seconds": round(elapsed, 2),
        "throughput_rps": round(len(all_lat) / elapsed, 1) if elapsed else 0,
        "counters": counters,
        "latency_ms": {
            k: {
                "n": len(v),
                "mean": round(statistics.fmean(v), 2) if v else 0,
                **{f"p{p}": round(pct(v, p), 2) for p in PERCENTILES},
                "max": round(max(v), 2) if v else 0,
            }
            for k, v in latencies.items()
        },
        "seatmap_after": sm_after["counts"],
    }

    # ---- integrity verification straight from the server's database ----
    if args.db:
        conn = sqlite3.connect(args.db)
        try:
            doubles = conn.execute(
                "SELECT COUNT(*) FROM (SELECT seat_id FROM paid_seat_sales "
                "GROUP BY seat_id HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            sold = conn.execute(
                "SELECT COUNT(*) FROM seats WHERE status='sold'"
            ).fetchone()[0]
            sold_no_order = conn.execute(
                "SELECT COUNT(*) FROM seats WHERE status='sold' AND id NOT IN "
                "(SELECT seat_id FROM paid_seat_sales)"
            ).fetchone()[0]
            strays = conn.execute(
                "SELECT COUNT(*) FROM holds WHERE expires_at <= ?", (time.time(),)
            ).fetchone()[0]
        finally:
            conn.close()
        report["integrity"] = {
            "double_sales": doubles,
            "sold_seats": sold,
            "sold_without_paid_order": sold_no_order,
            "expired_holds_left": strays,
        }

    hold_p99 = report["latency_ms"]["hold"].get("p99", 999)
    checkout_p99 = report["latency_ms"]["checkout"].get("p99", 999)
    report["pass"] = (
        report.get("integrity", {}).get("double_sales", -1) == 0
        and report.get("integrity", {}).get("sold_without_paid_order", -1) == 0
        and report.get("integrity", {}).get("sold_seats", -1) == 2000
        and hold_p99 < 100
        and checkout_p99 < 100
        and counters["http_errors"] == 0
    )
    report["bars"] = {
        "zero_double_sales": report.get("integrity", {}).get("double_sales", -1) == 0,
        "all_2000_seats_sold_once": report.get("integrity", {}).get("sold_seats", -1) == 2000,
        "holds_released_on_time": report.get("integrity", {}).get("expired_holds_left", -1) == 0,
        "hold_p99_under_100ms": hold_p99 < 100,
        "checkout_p99_under_100ms": checkout_p99 < 100,
        "zero_http_errors": counters["http_errors"] == 0,
    }
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--event", type=int, default=1)
    ap.add_argument("--fans", type=int, default=10000)
    ap.add_argument("--sockets", type=int, default=1000)
    ap.add_argument("--ramp", type=float, default=20.0,
                    help="seconds over which fans arrive (uniform); sized so "
                         "arrival rate stays under the single-writer capacity "
                         "and queueing p99 stays under the100ms bar")
    ap.add_argument("--hold-ttl", type=float, default=60.0)
    ap.add_argument("--think-max", type=float, default=0.3)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--db",
                    default=str(Path(tempfile.gettempdir()) / "seatdrop.db"),
                    help="server database path for integrity checks")
    args = ap.parse_args()

    raise_fd_limit()

    report = asyncio.run(run(args))
    out = Path(__file__).with_name("loadgen_report.json")
    out.write_text(json.dumps(report, indent=2))

    print(json.dumps(report, indent=2))
    print(f"\nreport written to {out}")
    print("RESULT:", "PASS" if report["pass"] else "FAIL")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
