"""SQLite connection + schema for the MDM MVP."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("MDM_DB_PATH", "mdm.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id       TEXT PRIMARY KEY,
    device_name     TEXT NOT NULL,
    android_version TEXT,
    model           TEXT,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'registered'
);

CREATE TABLE IF NOT EXISTS commands (
    command_id  TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    command     TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE')),
    status      TEXT NOT NULL DEFAULT 'queued',
    created_at  TEXT NOT NULL,
    executed_at TEXT
);

CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    command     TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE')),
    -- Cron-style 5-field expression: minute hour dom month dow
    cron        TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_commands_device ON commands(device_id, status);
CREATE INDEX IF NOT EXISTS idx_schedules_device ON schedules(device_id, enabled);

CREATE TABLE IF NOT EXISTS device_data (
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    kind        TEXT NOT NULL,  -- 'location' | 'usage'
    payload     TEXT NOT NULL,  -- JSON
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (device_id, kind)
);

CREATE TABLE IF NOT EXISTS audit (
    audit_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT NOT NULL,
    device_id  TEXT NOT NULL,
    action     TEXT NOT NULL,
    actor      TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _migrate_expand_command_check() -> None:
    """SQLite can't ALTER a CHECK; rebuild commands/schedules if they still
    carry the old 3-value constraint. Idempotent."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN")
        rows = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='commands'").fetchall()
        old = bool(rows) and "START_LIVE_LOCATION" not in (rows[0][0] or "")
        if old:
            conn.execute("ALTER TABLE commands RENAME TO commands_old")
            conn.execute(SCHEMA.split("CREATE TABLE IF NOT EXISTS device_data")[0])  # commands+schedules new
            conn.execute("INSERT INTO commands SELECT * FROM commands_old")
            conn.execute("DROP TABLE commands_old")
            # schedules rebuild
            srows = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='schedules'").fetchall()
            if srows and "START_LIVE_LOCATION" not in (srows[0][0] or ""):
                conn.execute("ALTER TABLE schedules RENAME TO schedules_old")
                conn.execute(SCHEMA.split("CREATE TABLE IF NOT EXISTS device_data")[0])
                conn.execute("INSERT INTO schedules SELECT * FROM schedules_old")
                conn.execute("DROP TABLE schedules_old")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row[0] if row else ""


def _rebuild_commands(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE commands RENAME TO commands_old")
    conn.execute(
        "CREATE TABLE commands ("
        " command_id TEXT PRIMARY KEY,"
        " device_id TEXT NOT NULL REFERENCES devices(device_id),"
        " command TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE')),"
        " status TEXT NOT NULL DEFAULT 'queued',"
        " created_at TEXT NOT NULL,"
        " executed_at TEXT)"
    )
    conn.execute("INSERT INTO commands SELECT * FROM commands_old")
    conn.execute("DROP TABLE commands_old")


def _rebuild_schedules(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE schedules RENAME TO schedules_old")
    conn.execute(
        "CREATE TABLE schedules ("
        " schedule_id TEXT PRIMARY KEY,"
        " device_id TEXT NOT NULL REFERENCES devices(device_id),"
        " command TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE')),"
        " cron TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 1,"
        " created_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schedules SELECT * FROM schedules_old")
    conn.execute("DROP TABLE schedules_old")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(SCHEMA)
        # Migrate legacy 3-value CHECK constraints (idempotent).
        if "START_LIVE_LOCATION" not in _table_sql(conn, "commands"):
            _rebuild_commands(conn)
        if "START_LIVE_LOCATION" not in _table_sql(conn, "schedules"):
            _rebuild_schedules(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_commands_device ON commands(device_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_schedules_device ON schedules(device_id, enabled)")
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn
