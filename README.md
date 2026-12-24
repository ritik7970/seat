# SeatDrop — Ticket Drop That Survives the Rush

A complete event-ticketing system built to survive a simulated on-sale rush:
an interactive React seat map with **timed holds**, **atomic all-or-nothing
checkout that can never double-sell a seat**, a live box-office dashboard,
WebSocket seat updates, and a load harness that proves it — adapted from
idea **#80** in the supplied ideas list, scoped to **React · JavaScript ·
Python · FastAPI · SQL**.

> **See it:** open `http://127.0.0.1:8000/` in Chrome — the seat map fills
> live as the rush plays out; the **Box Office** tab shows revenue, expiring
> holds and orders with refunds.

---

## Status (milestones)

| # | Milestone | Status |
|---|---|---|
| M1 | Backend core: inventory, timed holds, atomic checkout, refunds + test suite | ✅ done — 11 pytest tests incl. 40-thread races |
| M2 | React seat map, hold countdown, checkout flow, live WebSocket updates | ✅ done |
| M3 | Box-office admin dashboard (counts, revenue, expiring holds, refunds) | ✅ done |
| M4 | Load harness: 10,000 fans / 2,000 seats / ≤1,000 sockets — **all bars pass** | ✅ done |
| M5 | Hardening: Playwright E2E, event CRUD, seed tooling, polish | ⬜ next session |

### Done-when results (`server/loadgen_report.json`)

```
10,000 fans → 2,000 seats bought, ramp over 20 s, ≤1,000 sockets
hold p99     = 53.2 ms   (< 100 ms ✅)
checkout p99 = 55.0 ms   (< 100 ms ✅)
double-sales = 0         ✅
sold exactly once        ✅
expired holds released   ✅
http errors  = 0         ✅
RESULT: PASS
```

## Repo layout

```
PROJECT_PLAN.md          project plan, milestones, acceptance bars
server/
  app/
    main.py              FastAPI routes, WebSocket feed, sweeper, timing API
    services.py          domain logic: holds, atomic checkout, refunds
    writer.py            single-writer queue for SQLite (the performance heart)
    db.py                connections (WAL), schema init, seeding
    schema.sql           events / seats / holds / orders / order_items
    models.py            request validation
  tests/                 pytest + TestClient suites (11 tests)
  loadgen.py             the rush: raw asyncio connection pool + report
  loadgen_report.json    evidence from the passing run
  requirements.txt
web/                     React + Vite app (seat map + box office)
```

## Quickstart

```bash
# backend (Python 3.12+)
cd server
pip install -r requirements.txt
python -m pytest                              # 11 tests
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 \
    --log-level warning --timeout-keep-alive 120

# frontend (dev mode, separate terminal)
cd web
npm install
npm run dev                                   # http://localhost:5173 (proxies /api)

# or build and let FastAPI serve it at http://127.0.0.1:8000/
cd web && npm run build

# the rush (server must be running)
cd server
python loadgen.py --fans 10000 --sockets 1000 --ramp 20
```

The database is **runtime data**: it is created in the system temp dir
(`/tmp/seatdrop.db`) and seeded with a 2,000-seat event on first start, so it
stays on local disk even when the workspace itself is on a network filesystem.
Override with `SEATDROP_DB=/path/to.db`.

## Architecture notes (why it survives the rush)

- **Single-writer queue** (`app/writer.py`): SQLite allows one writer; when
  many threads race for the lock they burn time in busy-waits (measured
  ~50 req/s). All writes instead flow through one FIFO worker with a reused
  connection — ~3,000 jobs/s, sub-millisecond latency, no lock contention.
- **WAL reads**: seat maps and dashboards read concurrently on snapshots.
- **Expiry**: a background sweeper frees expired holds every second (via the
  writer queue — it never blocks the event loop); reads double-check for
  expired holds before serving.
- **Atomicity**: checkout is one `BEGIN IMMEDIATE` transaction — a seat can
  appear in at most one paid order (enforced again by a DB view used in
  verification).
- **Live feed**: seat changes broadcast over WebSocket; the timing middleware
  and `/api/admin/timing` separate server-side time from queueing.
- **Load harness**: raw asyncio keep-alive pool (HTTP libraries' pools
  degrade to O(n²) at ~1,000 connections), ≤1,000 sockets, uniform arrival
  ramp, DB-level integrity verification.

## Publishing to your GitHub

This workspace has a ready-to-push git repo. In a terminal with GitHub access:

```bash
cd seatdrop
git remote add origin https://github.com/<your-username>/<repo>.git
git push -u origin main
```

(Create an empty repo on GitHub first, or use
`gh repo create seatdrop --public --source=. --push` if you have the GitHub CLI.)

## License

MIT — see [LICENSE](LICENSE).

## Environment compatibility (no-internet desktop)

- Only pip/npm mirrors used: `fastapi`, `uvicorn[standard]`, `pytest`,
  `httpx`, `react`, `vite` — no native wheels, no Docker, no apt.
- Interfaces are local web pages in Chrome; no GUI toolkits.
- All data is fictional — no real personal or payment data.
