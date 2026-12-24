# SeatDrop — Project Plan

> **Ticket Drop That Survives the Rush** — adapted from idea #80 in the supplied ideas list,
> scoped to the stack I actually know: **React, JavaScript, HTML/CSS, Python, FastAPI, SQL**.

---

## 1. What the project is

SeatDrop is a complete ticketing system for live events: an interactive seat map where
thousands of fans rush to buy the same seats at once, timed holds that never strand a seat,
an atomic checkout that can never sell a seat twice, a box-office admin dashboard, and a
load generator that proves it all holds up under a simulated on-sale rush.

**Who it is for:** venue box offices and event organisers (simulated — all data is made up).

**The hard problem it is named after:** *concurrent seat inventory* — 10,000 buyers racing
for 2,000 seats through hold → expiry → checkout windows, with exactly-once semantics,
on-time hold release, and p99 request latency under 100 ms. This is a real distributed-systems
concurrency problem (optimistic atomic transactions over a shared inventory), not a CRUD wrapper.

## 2. Why this project

- It is genuinely useful: every ticketing failure mode (double-sold seats, stuck holds,
  checkout races) is a real production incident class.
- It has many parts that must work together: seat inventory, hold TTLs, atomic checkout,
  refunds, live WebSocket updates, an admin console, and a load harness.
- The acceptance bar is objective and checkable on the desktop (tests + load report), exactly
  as the brief requires.

## 3. Stack and environment fit

| Layer | Choice | Why it fits the no-internet desktop |
|---|---|---|
| Backend | Python 3.12 + FastAPI + uvicorn | pip mirror; stdlib-only SQLite binding (`sqlite3`) — no native wheels needed |
| Database | SQLite in WAL mode | ships with Python; no server to start; WAL gives concurrent readers + serialized writers |
| Live updates | WebSockets (FastAPI native) | no external broker |
| Frontend | React + Vite (JS/JSX, CSS) | npm mirror; single build served by the backend → one localhost page in Chrome |
| Tests | pytest + FastAPI TestClient | pip mirror |
| Load test | Python asyncio harness (stdlib + httpx) | ≤1,000 sockets per process, measured p99 |

No internet, no Docker, no GPU, no native GUI toolkits — everything is a local web app
opened in the desktop's Chrome. ✔

## 4. Success bars ("Done when")

1. **10,000 simulated fans** (≤1,000 sockets per process) buy **2,000 seats** — every seat
   sells exactly once, **zero double-sales**.
2. **Holds expire on time**: an expired hold releases its seat within the sweeper interval
   and the seat becomes buyable again.
3. **p99 request latency under 100 ms** during the rush (measured by the project's own
   load harness).
4. **Zero integrity violations**: `order_items` never contains a seat twice under a paid
   order; seat state always matches hold/order state.
5. **See it:** localhost pages in Chrome — (a) the seat map filling live as the rush plays
   out, (b) the box-office admin dashboard with revenue, holds expiring, and recent orders.

## 5. Milestones (each ≥ 3 hours of real work, finished and tested before moving on)

| # | Milestone | Deliverable / bar |
|---|---|---|
| **M1** | **Backend core: inventory, holds, atomic checkout** | Schema + REST API + hold TTL + all-or-nothing checkout + refunds. Bar: pytest suite green, including a 40-thread race where exactly one thread wins a seat. |
| **M2** | **React seat map with live updates** | Interactive sectioned seat map, selection, hold countdown, checkout flow, WebSocket live status. Bar: two browser windows show the same seat flipping sold within a second. |
| **M3** | **Box-office admin dashboard** | Live counts, revenue, expiring holds, recent orders, refund action. Bar: admin reflects a purchase without reload. |
| **M4** | **The rush: load generator + performance** | asyncio harness: 10k fans / 2k seats / ≤1k sockets per process, latency percentiles, integrity verification, report page. Bar: all five success bars above pass, report saved as JSON. |
| **M5** | **Hardening & product polish** | Event CRUD + seat-chart generator, re-release after refund, seed-data tool, Playwright E2E of the full purchase journey, README. |

Sessions continue from M2 onward; the project is meant to run for several days.

## 6. Scope and compliance notes

- **Made-up data only** — fictional event, fictional customers, no real personal/financial data.
- No payments are processed; checkout produces a fictional order confirmation.
- Not employer/client work; no NDA'd code; no AI/ML, security, or biology components.
- All code in this repository is written for this project and shareable.

## 7. ⚠️ Note on the Meridian questionnaire

The submission process says **answers must be written in your own words** (AI-written answers
are flagged). Use this plan as your material, but **rephrase every answer yourself** before
pasting it into Meridian — do not submit these paragraphs verbatim.
