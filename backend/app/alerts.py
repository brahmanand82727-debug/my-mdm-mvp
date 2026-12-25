"""Phase 4 PR A: proactive low-battery / offline alerts.

Reusable only with ALERTS_ENABLED=true (default false, opt-in) and a dedicated
recipient ALERT_TELEGRAM_CHAT_ID (NOT ALLOWED_TELEGRAM_USER_IDS, which is the
command allowlist). Fail-closed: if enabled but the recipient is unset, no-op.

Design:
- Hysteresis + cooldown via the durable `device_alerts` table (PK
  (device_id, alert_type)). An alert fires when the condition holds AND there is
  no row OR the cooldown expired. When the condition clears, the row is deleted
  so the next crossing fires again (re-arm).
- Never logs secrets: no token, chat ID, or message payload.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Safe defaults (owner-approved).
LOW_BATTERY_THRESHOLD = 20          # fire when battery <= this and discharging
LOW_BATTERY_REARM = 25              # re-arm when battery >= this (or charging)
OFFLINE_THRESHOLD_SEC = 300         # offline when last_seen older than this
COOLDOWN_SEC = 3600                # per (device_id, alert_type)
SWEEP_INTERVAL_SEC = 60             # lifespan sweep cadence

ALERTS_ENABLED_ENV = "ALERTS_ENABLED"
ALERT_CHAT_ID_ENV = "ALERT_TELEGRAM_CHAT_ID"


def _env_bool(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def alerts_enabled() -> bool:
    return _env_bool(ALERTS_ENABLED_ENV)


def _chat_id() -> int | None:
    raw = os.environ.get(ALERT_CHAT_ID_ENV, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        # Fail closed on malformed recipient; do not log the raw value.
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _device_is_operational(conn: sqlite3.Connection, device_id: str) -> bool:
    """Operational = exists and not revoked (regardless of approval)."""
    row = conn.execute(
        "SELECT status FROM devices WHERE device_id = ?", (device_id,)
    ).fetchone()
    if row is None:
        return False
    return row["status"] != "revoked"


def _load_state(conn: sqlite3.Connection, device_id: str, alert_type: str):
    return conn.execute(
        "SELECT last_fired_at, cooldown_until, last_state FROM device_alerts "
        "WHERE device_id = ? AND alert_type = ?",
        (device_id, alert_type),
    ).fetchone()


def _store_fired(conn, device_id, alert_type, last_state: str) -> None:
    now = _now_iso()
    conn.execute(
        "INSERT INTO device_alerts "
        "(device_id, alert_type, first_fired_at, last_fired_at, last_state, cooldown_until) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(device_id, alert_type) DO UPDATE SET "
        "last_fired_at = excluded.last_fired_at, "
        "last_state = excluded.last_state, "
        "cooldown_until = excluded.cooldown_until",
        (device_id, alert_type, now, now, last_state,
         (datetime.now(timezone.utc) + timedelta(seconds=COOLDOWN_SEC)).isoformat()),
    )


def _clear_state(conn, device_id, alert_type) -> None:
    conn.execute(
        "DELETE FROM device_alerts WHERE device_id = ? AND alert_type = ?",
        (device_id, alert_type),
    )


async def _dispatch(chat_id: int, text: str) -> None:
    """Awaited send (lifespan sweep path). Failures are swallowed but logged
    without payload/secret."""
    from . import telegram

    try:
        await telegram._send_message_async(chat_id, text)
    except Exception as exc:  # noqa: BLE001 - never break sweep/health
        logger.warning("alert dispatch failed: %s", type(exc).__name__)


def _dispatch_sync(chat_id: int, text: str) -> None:
    """Non-blocking bounded send (ingest path). Failures never propagate."""
    from . import telegram

    try:
        telegram._send_message(chat_id, text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("alert dispatch failed: %s", type(exc).__name__)


def _maybe_fire(conn: sqlite3.Connection, device_id: str, alert_type: str,
                should_fire: bool, text: str | None, chat_id: int | None) -> bool:
    """State-aware single evaluation. Returns True if an alert was dispatched.

    - not enabled / no chat_id / not operational -> False (fail closed)
    - should_fire False -> clear row (re-arm), no send
    - should_fire True  -> fire only if no row or past cooldown; else suppress
    """
    if not alerts_enabled() or chat_id is None or not _device_is_operational(conn, device_id):
        return False

    row = _load_state(conn, device_id, alert_type)
    if not should_fire:
        if row is not None:
            _clear_state(conn, device_id, alert_type)
            conn.commit()
        return False

    if row is not None:
        try:
            cooldown_until = _parse_iso(row["cooldown_until"])
        except ValueError:
            cooldown_until = datetime.min.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < cooldown_until:
            # Still within cooldown: suppress duplicate/spam.
            return False

    _store_fired(conn, device_id, alert_type, last_state="fired")
    conn.commit()
    _dispatch_sync(chat_id, text)
    return True


def evaluate_low_battery(conn: sqlite3.Connection, device_id: str, battery_percent: int,
                        charging_state: str) -> bool:
    """Post-ingest low-battery check. Non-blocking; failures never raise."""
    if not alerts_enabled():
        return False
    chat_id = _chat_id()
    if chat_id is None:
        if alerts_enabled():
            logger.warning("ALERTS_ENABLED set but ALERT_TELEGRAM_CHAT_ID unset; alerts disabled (fail closed)")
        return False

    discharging = charging_state not in ("charging", "full")
    should_fire = battery_percent <= LOW_BATTERY_THRESHOLD and discharging
    recovered = battery_percent >= LOW_BATTERY_REARM or charging_state in ("charging", "full")

    if recovered and not should_fire:
        # Re-arm: clear any lingering row so the next crossing fires again.
        row = _load_state(conn, device_id, "low_battery")
        if row is not None:
            _clear_state(conn, device_id, "low_battery")
            conn.commit()
        return False

    text = (f"Low battery on device {device_id}: {battery_percent}% "
            f"({charging_state}).")
    return _maybe_fire(conn, device_id, "low_battery", should_fire, text, chat_id)


def run_offline_sweep() -> None:
    """Periodic offline sweep (call from lifespan task). Fires offline alerts for
    operational devices stale > OFFLINE_THRESHOLD_SEC. Durable-cooldown guarded."""
    if not alerts_enabled():
        return
    chat_id = _chat_id()
    if chat_id is None:
        logger.warning("ALERTS_ENABLED set but ALERT_TELEGRAM_CHAT_ID unset; sweep disabled (fail closed)")
        return

    conn = None
    try:
        from .db import get_db

        conn = get_db()
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=OFFLINE_THRESHOLD_SEC)).isoformat()
        rows = conn.execute(
            "SELECT device_id, last_seen FROM devices "
            "WHERE status != 'revoked' AND last_seen < ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            device_id = row["device_id"]
            _maybe_fire(conn, device_id, "offline",
                        True, f"Device {device_id} has been offline for > "
                              f"{OFFLINE_THRESHOLD_SEC}s.", chat_id)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - sweep must never crash the loop
        logger.warning("offline sweep failed: %s", type(exc).__name__)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass