"""SeatDrop API — FastAPI app with WebSockets, background hold sweeper,
and static serving of the built React app (one localhost page in Chrome)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db, services, writer
from .models import CheckoutRequest, HoldRequest

_loop: asyncio.AbstractEventLoop | None = None
_clients: set[WebSocket] = set()


# --------------------------------------------------------------------- live feed

async def _broadcast(msg: str) -> None:
    dead: list[WebSocket] = []
    for ws in list(_clients):
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _clients.discard(ws)


def notify(changes: list[dict]) -> None:
    """Push seat changes to every connected browser (thread-safe)."""
    if not changes or _loop is None or not _clients:
        return
    msg = json.dumps({"type": "seats", "changes": changes})
    asyncio.run_coroutine_threadsafe(_broadcast(msg), _loop)


def _sweep_once() -> list[dict]:
    """Run the expiry sweep on the single-writer queue — the writer thread
    owns the SQLite write lock, so this never busy-waits and never blocks
    the event loop."""
    return writer.run(lambda c: services.release_expired(c))


async def _expiry_sweeper() -> None:
    """Free expired holds at most once a second, and tell the browsers."""
    while True:
        await asyncio.sleep(1.0)
        try:
            freed = await asyncio.to_thread(_sweep_once)
            if freed:
                notify(freed)
        except Exception:
            pass  # never let the sweeper die


# --------------------------------------------------------------------- lifespan

def _raise_fd_limit() -> None:
    """The rush needs ~1,000 sockets; sandbox/desktop defaults often cap
    open files at 1024 (soft), which throttles everything under load.
    Raise the soft limit up to the hard limit (allowed without privileges)."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except Exception:
        pass  # best effort; the OS default stays in effect


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop
    _raise_fd_limit()
    try:
        # sync handlers run in this pool; handlers mostly WAIT on the writer
        # queue (GIL released), so a large token count just decouples the
        # thread gate from the writer gate instead of double-queueing.
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = 1024
    except Exception:
        pass
    db.init_db()
    writer.start()
    _loop = asyncio.get_running_loop()
    task = asyncio.create_task(_expiry_sweeper())
    yield
    task.cancel()


app = FastAPI(title="SeatDrop", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ------------------------------------------------------------- server timing
# Server-side handler duration per route (receive -> response start), so
# dashboards and the load harness can separate "server was slow" from
# "the network/queue was slow".
import collections
import threading as _threading

_timing: dict[str, collections.deque] = {}
_timing_lock = _threading.Lock()


class _TimingMiddleware:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.inner(scope, receive, send)
        t0 = time.perf_counter()
        path = scope["path"]

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                dt = (time.perf_counter() - t0) * 1000
                with _timing_lock:
                    dq = _timing.setdefault(path, collections.deque(maxlen=2000))
                    dq.append(dt)
            await send(message)

        await self.inner(scope, receive, send_wrapper)


app.add_middleware(_TimingMiddleware)


@app.get("/api/admin/timing")
def timing():
    with _timing_lock:
        out = {}
        for path, dq in _timing.items():
            xs = sorted(dq)
            n = len(xs)
            if not n:
                continue
            out[path] = {
                "n": n,
                "p50_ms": round(xs[n // 2], 2),
                "p95_ms": round(xs[int(n * 0.95)], 2),
                "p99_ms": round(xs[min(n - 1, int(n * 0.99))], 2),
                "max_ms": round(xs[-1], 2),
            }
        return {"routes": out, "writer": writer.stats()}


@app.get("/api/admin/writer-arrival")
def writer_arrival():
    return writer.arrival_profile()


@app.get("/api/admin/probe")
def probe():
    """Live single-writer latency probe (idle: sub-millisecond)."""
    t0 = time.perf_counter()
    writer.run(lambda c: c.execute("SELECT 1").fetchone())
    return {"writer_roundtrip_ms": round((time.perf_counter() - t0) * 1000, 3)}


# --------------------------------------------------------------------- errors

@app.exception_handler(services.SeatUnavailable)
async def _seat_unavailable(_, exc: services.SeatUnavailable):
    return JSONResponse(
        status_code=409,
        content={"code": "seat_unavailable", "seat_id": exc.seat_id,
                 "detail": "That seat was just taken."},
    )


@app.exception_handler(services.InvalidHold)
async def _invalid_hold(_, exc: services.InvalidHold):
    return JSONResponse(
        status_code=410,
        content={"code": "hold_expired", "detail": str(exc)},
    )


@app.exception_handler(services.TooManySeats)
async def _too_many(_, exc: services.TooManySeats):
    return JSONResponse(
        status_code=400,
        content={"code": "bad_request", "detail": str(exc)},
    )


@app.exception_handler(services.OrderNotFound)
async def _order_not_found(_, exc: services.OrderNotFound):
    return JSONResponse(
        status_code=404,
        content={"code": "not_found", "detail": str(exc)},
    )


@app.exception_handler(services.EventNotFound)
async def _event_not_found(_, exc: services.EventNotFound):
    return JSONResponse(
        status_code=404,
        content={"code": "not_found", "detail": str(exc)},
    )


# --------------------------------------------------------------------- routes

@app.get("/api/health")
def health():
    return {"ok": True, "service": "seatdrop", "time": time.time()}


@app.get("/api/events")
def list_events():
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """
            SELECT e.*,
                   COUNT(s.id) AS seats_total,
                   SUM(CASE WHEN s.status = 'available' THEN 1 ELSE 0 END) AS seats_available
            FROM events e
            LEFT JOIN seats s ON s.event_id = e.id
            GROUP BY e.id
            ORDER BY e.id
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/events/{event_id}/seatmap")
def seatmap(event_id: int):
    conn = db.get_conn()
    try:
        if services.has_expired_holds(conn):
            writer.run(lambda c: services.release_expired(c))
        return services.get_seatmap(conn, event_id)
    finally:
        conn.close()


@app.post("/api/events/{event_id}/holds", status_code=201)
def create_hold(event_id: int, req: HoldRequest):
    hold, changes = writer.run(
        lambda c: services.create_hold(c, event_id, req.seat_ids, req.ttl_seconds)
    )
    notify(changes)
    return hold


@app.post("/api/checkout")
def checkout(req: CheckoutRequest):
    order, changes = writer.run(
        lambda c: services.checkout(c, req.token, req.customer)
    )
    notify(changes)
    return order


@app.get("/api/orders/{order_id}")
def get_order(order_id: int):
    conn = db.get_conn()
    try:
        return services.order_to_dict(conn, order_id)
    finally:
        conn.close()


@app.post("/api/orders/{order_id}/refund")
def refund(order_id: int):
    order, changes = writer.run(lambda c: services.refund_order(c, order_id))
    notify(changes)
    return order


@app.get("/api/admin/stats")
def admin_stats(event_id: int = 1):
    conn = db.get_conn()
    try:
        if services.has_expired_holds(conn):
            writer.run(lambda c: services.release_expired(c))
        return services.admin_stats(conn, event_id)
    finally:
        conn.close()


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    _clients.add(ws)
    try:
        while True:
            await ws.receive_text()  # clients may ping; payload ignored
    except WebSocketDisconnect:
        pass
    finally:
        _clients.discard(ws)


# --------------------------------------------------------------------- static app

_DIST = Path(__file__).resolve().parent.parent.parent / "web" / "dist"
if _DIST.exists():
    # Registered last so API routes win; serves the built React app at "/".
    app.mount("/", StaticFiles(directory=str(_DIST), html=True), name="web")
