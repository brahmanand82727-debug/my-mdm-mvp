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
    status          TEXT NOT NULL DEFAULT 'registered',
    approved_at     TEXT,
    revoked_at     TEXT,
    token_version   INTEGER NOT NULL DEFAULT 0,
    parent_id       TEXT,
    live_location_active INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS commands (
    command_id  TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    command     TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE','REPORT_HEALTH')),
    status      TEXT NOT NULL DEFAULT 'queued',
    created_at  TEXT NOT NULL,
    executed_at TEXT,
    params      TEXT
);

CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    command     TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE','REPORT_HEALTH')),
    -- Cron-style 5-field expression: minute hour dom month dow
    cron        TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

-- Latest device health snapshot (one row per device; upserted on each report).
-- observed_at = client time of collection (UTC); received_at = server ingest (UTC).
CREATE TABLE IF NOT EXISTS device_health (
    device_id      TEXT PRIMARY KEY REFERENCES devices(device_id),
    battery_percent INTEGER NOT NULL CHECK (battery_percent BETWEEN 0 AND 100),
    charging_state TEXT NOT NULL CHECK (charging_state IN ('charging','discharging','full','unknown')),
    network_type   TEXT NOT NULL CHECK (network_type IN ('wifi','cellular','offline','other','unknown')),
    android_version TEXT,
    sdk_int        INTEGER,
    observed_at    TEXT NOT NULL,
    received_at    TEXT NOT NULL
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

CREATE TABLE IF NOT EXISTS locations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   TEXT NOT NULL REFERENCES devices(device_id),
    latitude    REAL NOT NULL,
    longitude   REAL NOT NULL,
    accuracy    REAL,
    timestamp   TEXT NOT NULL,  -- client-reported ISO timestamp
    created_at  TEXT NOT NULL   -- server receive time
);
CREATE INDEX IF NOT EXISTS idx_locations_device_ts
    ON locations(device_id, timestamp DESC, id DESC);

CREATE TABLE IF NOT EXISTS audit (
    audit_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT,
    device_id  TEXT NOT NULL,
    action     TEXT NOT NULL,
    actor      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Durable Telegram update dedup / processing ledger (Phase 2B PR #2).
-- Stores ONLY operational metadata — never raw message payloads, chat IDs, or
-- tokens. States: received / processing / processed / failed.
CREATE TABLE IF NOT EXISTS telegram_updates (
    update_id     INTEGER PRIMARY KEY,
    state         TEXT NOT NULL DEFAULT 'received'
                  CHECK (state IN ('received','processing','processed','failed')),
    received_at   TEXT NOT NULL,
    processing_at TEXT,
    finished_at   TEXT,
    attempt       INTEGER NOT NULL DEFAULT 1,
    last_error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_telegram_updates_state_finished
    ON telegram_updates(state, finished_at);

-- Proactive alert state (Phase 4 PR A): cooldown/hysteresis ledger for
-- low-battery and offline alerts. One row per (device_id, alert_type). Only
-- operational metadata (no tokens, chat IDs, or message payloads).
CREATE TABLE IF NOT EXISTS device_alerts (
    device_id       TEXT NOT NULL,
    alert_type      TEXT NOT NULL CHECK (alert_type IN ('low_battery','offline')),
    first_fired_at  TEXT NOT NULL,
    last_fired_at   TEXT NOT NULL,
    last_state      TEXT NOT NULL,
    cooldown_until  TEXT NOT NULL,
    PRIMARY KEY (device_id, alert_type)
);

-- Durable on-demand verified-backup history (Phase 4 PR B).
-- Stores ONLY operational metadata — never absolute server paths or secrets.
-- status: 'verified' | 'failed'. verified: 0/1.
CREATE TABLE IF NOT EXISTS backup_history (
    backup_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    filename       TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    verified       INTEGER NOT NULL CHECK (verified IN (0,1)),
    status         TEXT NOT NULL CHECK (status IN ('verified','failed')),
    error_message  TEXT,
    actor          TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
"""


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row[0] if row else ""


def _rebuild_commands(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE commands RENAME TO commands_old")
    conn.execute(
        "CREATE TABLE commands ("
        " command_id TEXT PRIMARY KEY,"
        " device_id TEXT NOT NULL REFERENCES devices(device_id),"
        " command TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE','REPORT_HEALTH')),"
        " status      TEXT NOT NULL DEFAULT 'queued',"
        " created_at TEXT NOT NULL,"
        " executed_at TEXT,"
        " params TEXT)"
    )
    conn.execute("INSERT INTO commands SELECT * FROM commands_old")
    conn.execute("DROP TABLE commands_old")


def _rebuild_schedules(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE schedules RENAME TO schedules_old")
    conn.execute(
        "CREATE TABLE schedules ("
        " schedule_id TEXT PRIMARY KEY,"
        " device_id TEXT NOT NULL REFERENCES devices(device_id),"
        " command TEXT NOT NULL CHECK (command IN ('LOCK','UNLOCK','STATUS','LOCATION','START_LIVE_LOCATION','STOP_LIVE_LOCATION','REPORT_USAGE','REPORT_HEALTH')),"
        " cron TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 1,"
        " created_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schedules SELECT * FROM schedules_old")
    conn.execute("DROP TABLE schedules_old")


def _rebuild_audit(conn: sqlite3.Connection) -> None:
    """Make audit.command_id nullable while preserving all existing rows."""
    conn.execute("ALTER TABLE audit RENAME TO audit_old")
    conn.execute(
        "CREATE TABLE audit ("
        " audit_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " command_id TEXT,"
        " device_id TEXT NOT NULL,"
        " action TEXT NOT NULL,"
        " actor TEXT NOT NULL,"
        " created_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO audit (audit_id, command_id, device_id, action, actor, created_at) "
                 "SELECT audit_id, command_id, device_id, action, actor, created_at FROM audit_old")
    conn.execute("DROP TABLE audit_old")


def _migrate_devices_columns(conn: sqlite3.Connection) -> None:
    """Idempotent additive migration for device lifecycle columns.

    Adds revoked_at, approved_at, token_version (default 0), parent_id (nullable)
    if absent. Existing rows remain operational (revoked_at NULL, token_version 0).
    Never drops or rewrites rows.
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(devices)").fetchall()}
    if "revoked_at" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN revoked_at TEXT")
    if "approved_at" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN approved_at TEXT")
    if "token_version" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
    if "parent_id" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN parent_id TEXT")
    if "live_location_active" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN live_location_active INTEGER NOT NULL DEFAULT 0")


def _migrate_commands_params(conn: sqlite3.Connection) -> None:
    """Idempotent additive migration: add commands.params (JSON) if absent."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(commands)").fetchall()}
    if "params" not in existing:
        conn.execute("ALTER TABLE commands ADD COLUMN params TEXT")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(SCHEMA)
        # Migrate legacy CHECK constraints (idempotent): rebuild if REPORT_HEALTH
        # is not present (covers both the old 3-value and the pre-2A schema).
        if "REPORT_HEALTH" not in _table_sql(conn, "commands"):
            _rebuild_commands(conn)
        if "REPORT_HEALTH" not in _table_sql(conn, "schedules"):
            _rebuild_schedules(conn)
        # Make audit.command_id nullable on legacy schemas without losing rows.
        if _table_sql(conn, "audit") and "command_id TEXT NOT NULL" in _table_sql(conn, "audit"):
            _rebuild_audit(conn)
        # Additive device lifecycle columns (idempotent).
        _migrate_devices_columns(conn)
        # Additive commands.params column (idempotent).
        _migrate_commands_params(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_commands_device ON commands(device_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_schedules_device ON schedules(device_id, enabled)")
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    # Bounded wait for writers so atomic BEGIN IMMEDIATE dedup claims don't
    # immediately fail with SQLITE_BUSY under concurrent duplicates.
    try:
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return conn


# ---------------------------------------------------------------------------
# Device health (latest-state per device) + audit read helpers (Phase 2A)
# ---------------------------------------------------------------------------

def get_device_auth_state(conn: sqlite3.Connection, device_id: str) -> dict | None:
    """Return device auth-relevant columns or None if not present.

    Callers must treat: revoked_at IS NOT NULL OR status=='revoked' as revoked;
    status=='pending' as pending (only blocking when approval required);
    token_version compared against the JWT 'ver' claim.
    """
    row = conn.execute(
        "SELECT device_id, status, revoked_at, approved_at, token_version FROM devices WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    return dict(row) if row else None


def upsert_device_health(
    conn: sqlite3.Connection,
    device_id: str,
    battery_percent: int,
    charging_state: str,
    network_type: str,
    android_version: str | None,
    sdk_int: int | None,
    observed_at: str,
    received_at: str,
) -> str:
    """Insert the latest health snapshot for a device.

    Returns one of: 'inserted', 'updated', 'stale' (older observed_at than stored).
    Idempotent: repeated identical observations converge.
    """
    row = conn.execute(
        "SELECT observed_at FROM device_health WHERE device_id = ?", (device_id,)
    ).fetchone()
    if row is not None and row["observed_at"] > observed_at:
        # Client observation is older than what we already hold: ignore (stale).
        return "stale"
    conn.execute(
        """
        INSERT INTO device_health
            (device_id, battery_percent, charging_state, network_type,
             android_version, sdk_int, observed_at, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id) DO UPDATE SET
            battery_percent = excluded.battery_percent,
            charging_state = excluded.charging_state,
            network_type   = excluded.network_type,
            android_version= excluded.android_version,
            sdk_int        = excluded.sdk_int,
            observed_at    = excluded.observed_at,
            received_at    = excluded.received_at
        """,
        (device_id, battery_percent, charging_state, network_type,
         android_version, sdk_int, observed_at, received_at),
    )
    return "inserted" if row is None else "updated"


def get_device_health(conn: sqlite3.Connection, device_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM device_health WHERE device_id = ?", (device_id,)
    ).fetchone()


def audit_latest(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def audit_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0])


def audit_page(
    conn: sqlite3.Connection,
    limit: int,
    offset: int,
    device_id: str | None = None,
) -> list[sqlite3.Row]:
    if device_id is None:
        return conn.execute(
            "SELECT * FROM audit ORDER BY audit_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM audit WHERE device_id = ? ORDER BY audit_id DESC LIMIT ? OFFSET ?",
        (device_id, limit, offset),
    ).fetchall()
