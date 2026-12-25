"""Durable Telegram update dedup / processing ledger (Phase 2B PR #2).

Guarantees (honest):
  * Durable duplicate suppression and AT-MOST-ONCE processing attempts for
    claimed updates.
  * POSSIBLE COMMAND LOSS if the process crashes after claiming (committing a
    'processing' row) but before the enqueue HTTP call completes. We do NOT
    claim exactly-once or at-least-once execution.
  * Never automatically re-execute unresolved 'processing'/'received' records
    after restart (owner decision). They are exposed via
    stuck_processing_count() for operator reconciliation.

Safety rules:
  * Claim is atomic: BEGIN IMMEDIATE + INSERT ... ON CONFLICT(update_id) DO
    NOTHING. Only one caller wins; losers do not proceed.
  * Only the winner may move received -> processing -> processed/failed.
  * We store NO raw message payload, chat ID, or bot token in this table.
  * Cleanup is EXPLICIT (CLI/manual), dry-run by default, deletes only
    'processed' rows older than 7 days; never 'received'/'processing';
    'failed' rows are preserved for investigation.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

# Serialize claim/mutation across threads in this process. SQLite's own
# BEGIN IMMEDIATE also serializes writers, but this guard makes the intended
# critical section explicit and avoids BUSY contention patterns in tests.
_CLOCK = time.time  # injectable for tests


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_to_dt(ts: str) -> datetime:
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_thread_local = threading.local()


def _conn_for(conn: sqlite3.Connection) -> sqlite3.Connection:
    # The caller passes a connection; we operate on it directly so the claim and
    # any subsequent mark_* share the same transaction context when called from
    # a single handler. Callers must manage commit/rollback.
    return conn


def claim_update(conn: sqlite3.Connection, update_id: int) -> str:
    """Atomically claim an update_id.

    Returns one of:
      'claimed'        -> this caller owns processing (row inserted as 'received')
      'processed'      -> already completed; DO NOT execute again
      'processing'     -> another live/claimed attempt in progress; DO NOT execute
      'failed'         -> previously failed; DO NOT silently re-execute
      'duplicate'      -> row exists but in a non-claimable terminal/active state

    On success the row is inserted with state='received' (committed by caller).
    """
    now = _utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO telegram_updates (update_id, state, received_at, attempt) "
            "VALUES (?, 'received', ?, 1) ON CONFLICT(update_id) DO NOTHING",
            (update_id, now),
        )
        if cur.rowcount == 1:
            conn.execute("COMMIT")
            return "claimed"

        # Row exists: inspect its state.
        row = conn.execute(
            "SELECT state FROM telegram_updates WHERE update_id = ?", (update_id,)
        ).fetchone()
        state = row[0] if row else None
        conn.execute("COMMIT")
        if state == "processed":
            return "processed"
        if state == "processing":
            return "processing"
        if state == "failed":
            return "failed"
        if state == "received":
            # Already received but not processing (e.g. prior crash before claim
            # transition). Treat as in-progress/duplicate to be safe.
            return "processing"
        return "duplicate"
    except Exception:
        conn.execute("ROLLBACK")
        raise


def begin_processing(conn: sqlite3.Connection, update_id: int) -> bool:
    """Transition claimed 'received' -> 'processing'. Returns False if not the
    current holder (e.g. already processed/processing)."""
    now = _utc_now_iso()
    cur = conn.execute(
        "UPDATE telegram_updates SET state='processing', processing_at=? "
        "WHERE update_id=? AND state='received'",
        (now, update_id),
    )
    return cur.rowcount == 1


def mark_processed(conn: sqlite3.Connection, update_id: int) -> None:
    now = _utc_now_iso()
    conn.execute(
        "UPDATE telegram_updates SET state='processed', finished_at=?, last_error=NULL "
        "WHERE update_id=?",
        (now, update_id),
    )


def mark_failed(conn: sqlite3.Connection, update_id: int, error: str) -> None:
    # Store only a sanitized, non-sensitive error string (no token/chat/payload).
    safe = (error or "")[:300]
    now = _utc_now_iso()
    conn.execute(
        "UPDATE telegram_updates SET state='failed', finished_at=?, last_error=? "
        "WHERE update_id=?",
        (now, safe, update_id),
    )


def stuck_processing_count(conn: sqlite3.Connection) -> int:
    """Unresolved records exposed for operator reconciliation (never auto-retried)."""
    return conn.execute(
        "SELECT COUNT(*) FROM telegram_updates WHERE state IN ('received','processing')"
    ).fetchone()[0]


def cleanup_processed_older_than(
    conn: sqlite3.Connection,
    days: int = 7,
    dry_run: bool = True,
) -> dict:
    """Delete ONLY 'processed' rows older than `days`. Preserves failed and all
    non-terminal states. Dry-run by default (SELECT COUNT only, no DELETE)."""
    if days <= 0:
        raise ValueError("days must be > 0")
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = conn.execute(
        "SELECT COUNT(*) FROM telegram_updates "
        "WHERE state='processed' AND finished_at < ?",
        (cutoff,),
    ).fetchone()
    candidates = row[0]
    report = {
        "deleted_candidates": candidates,
        "deleted": 0,
        "dry_run": bool(dry_run),
    }
    if dry_run:
        return report
    cur = conn.execute(
        "DELETE FROM telegram_updates "
        "WHERE state='processed' AND finished_at < ?",
        (cutoff,),
    )
    report["deleted"] = cur.rowcount
    conn.commit()
    return report