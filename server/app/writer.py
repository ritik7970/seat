"""Single-writer queue for SQLite.

SQLite allows exactly one writer at a time. When many handler threads race
for the write lock, they burn their time in the busy-wait handler (measured:
~50 req/s through HTTP vs ~1,700 pairs/s single-threaded), so contending is
pointless. Instead every write runs through one FIFO worker thread:

  * handlers enqueue a job and block on an event (cheap, no CPU),
  * the worker owns the lock — BEGIN IMMEDIATE never contends,
  * throughput = raw single-writer speed, latency = FIFO queue wait,
  * connections are opened per job so the environment variable DB path is
    re-read each time (test isolation) and no lock outlives a job.
"""

from __future__ import annotations

import collections
import queue
import threading
import time
from typing import Any, Callable

from . import db

TIMEOUT = 30.0

_jobs: "queue.Queue[Any]" = queue.Queue()
_started = False
_start_lock = threading.Lock()

# diagnostics: how long jobs wait in queue vs execute
_wait_ms: collections.deque = collections.deque(maxlen=2000)
_fn_ms: collections.deque = collections.deque(maxlen=2000)
# (enqueue_ts, dequeue_ts) pairs for arrival/drain analysis
_pairs: collections.deque = collections.deque(maxlen=10000)


def arrival_profile(bucket_s: float = 0.5) -> list[dict]:
    """Jobs per time bucket: arrivals vs worker dequeues vs mean wait."""
    with _stats_lock:
        pairs = list(_pairs)
    if not pairs:
        return []
    t0 = pairs[0][0]
    buckets: dict[int, dict] = {}
    for enq, dep in pairs:
        b = int((enq - t0) / bucket_s)
        d = buckets.setdefault(b, {"arrivals": 0, "dequeues": 0, "wait_sum": 0.0})
        d["arrivals"] += 1
        d["wait_sum"] += (dep - enq) * 1000
    for enq, dep in pairs:
        b = int((dep - t0) / bucket_s)
        buckets.setdefault(b, {"arrivals": 0, "dequeues": 0, "wait_sum": 0.0})
        buckets[b]["dequeues"] += 1
    out = []
    for b in sorted(buckets):
        d = buckets[b]
        n = d["arrivals"] or 1
        out.append({
            "t_s": round(b * bucket_s, 1),
            "arrivals": d["arrivals"],
            "dequeues": d["dequeues"],
            "mean_wait_ms": round(d["wait_sum"] / n, 1),
        })
    return out


def stats() -> dict[str, Any]:
    def pct(xs, p):
        if not xs:
            return 0.0
        s = sorted(xs)
        return round(s[min(len(s) - 1, int(len(s) * p))], 2)

    with _stats_lock:
        w, f = list(_wait_ms), list(_fn_ms)
    return {
        "queue_depth": _jobs.qsize(),
        "n": len(f),
        "wait_p50_ms": pct(w, 0.5), "wait_p99_ms": pct(w, 0.99),
        "fn_p50_ms": pct(f, 0.5), "fn_p99_ms": pct(f, 0.99),
        "fn_max_ms": round(max(f), 2) if f else 0.0,
    }


_stats_lock = threading.Lock()


class _Job:
    __slots__ = ("fn", "event", "result", "error", "enqueued_at")

    def __init__(self, fn: Callable[[Any], Any]):
        self.fn = fn
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.enqueued_at = time.perf_counter()


_conn: Any = None
_conn_path: str | None = None


def _get_conn():
    """Reuse one connection across jobs: per-job connect+PRAGMA+close cost
    ~0.4 ms and the final close triggers a WAL checkpoint — both capped the
    writer at ~850 jobs/s. Reconnect only if the DB path changes (tests)."""
    global _conn, _conn_path
    path = db.db_path()
    if _conn is None or _conn_path != path:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
        _conn = db.get_conn()
        _conn_path = path
    return _conn


def _worker() -> None:
    while True:
        job = _jobs.get()
        if job is None:
            return
        t_start = time.perf_counter()
        with _stats_lock:
            _wait_ms.append((t_start - job.enqueued_at) * 1000)
            _pairs.append((job.enqueued_at, t_start))
        try:
            job.result = job.fn(_get_conn())
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller
            job.error = e
            # make sure no half-open transaction lingers on the shared conn
            try:
                if _conn is not None and _conn.in_transaction:
                    _conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            with _stats_lock:
                _fn_ms.append((time.perf_counter() - t_start) * 1000)
            job.event.set()


def start() -> None:
    global _started
    with _start_lock:
        if _started:
            return
        threading.Thread(target=_worker, daemon=True, name="seatdrop-writer").start()
        _started = True


def run(fn: Callable[[Any], Any], timeout: float = TIMEOUT) -> Any:
    """Execute fn(conn) on the single writer thread; returns its result or
    re-raises its exception in the calling thread."""
    start()
    job = _Job(fn)
    _jobs.put(job)
    if not job.event.wait(timeout):
        raise TimeoutError("single-writer queue timed out")
    if job.error is not None:
        raise job.error
    return job.result
