"""SQLite connection handling for SeatDrop.

One connection per request/test call. WAL journal mode gives us concurrent
readers with a single serialized writer, which is exactly the shape the
hold/checkout workload needs. Every write path opens an explicit
BEGIN IMMEDIATE transaction so writer locks are taken up front (no upgrade
deadlocks under contention, busy_timeout absorbs the queueing).
"""

import os
import sqlite3
import tempfile
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
# Runtime data, not source: keep the database on LOCAL disk. Workspace dirs
# may be backed by network filesystems where SQLite's per-commit metadata and
# locking cost ~30 ms — it belongs in the system temp dir (seeded fresh on
# first start). Override with SEATDROP_DB.
DEFAULT_DB = Path(tempfile.gettempdir()) / "seatdrop.db"


def db_path() -> str:
    # Overridable per test process via env var.
    return os.environ.get("SEATDROP_DB") or str(DEFAULT_DB)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")  # 30s writer queue patience
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    """Create schema and seed a demo event if the database is empty."""
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_PATH.read_text())
        empty = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"] == 0
        if empty:
            from . import services  # local import avoids a cycle at module load

            conn.execute("BEGIN IMMEDIATE")
            try:
                services.seed_event(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
