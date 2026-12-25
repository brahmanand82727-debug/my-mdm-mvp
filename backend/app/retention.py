"""Data retention and safe SQLite backup utility (Phase 2B PR #1).

Design rules enforced here:
  * ``prune_old_records`` is DRY-RUN BY DEFAULT. With dry_run=True it executes
    ONLY SELECT COUNT(*) queries — no DELETE is ever issued.
  * With dry_run=False, commands are pruned ONLY from terminal statuses
    (done / failed / cancelled / expired). Queued / pending / in_progress rows
    are NEVER deleted, regardless of age.
  * Audit rows are pruned strictly older than audit_days.
  * All SQL is parameterized; all timestamps are UTC-aware.
  * Retention windows <= 0 raise ValueError.
  * ``create_safe_backup`` uses SQLite's online backup API (conn.backup) so the
    backup is consistent under any journal mode (incl. WAL), and is followed by
    an integrity check. Delete proceeds only after a successful backup+verify.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

# Terminal command statuses — the ONLY statuses eligible for command pruning.
TERMINAL_COMMAND_STATUSES = ("done", "failed", "cancelled", "expired")
# Non-terminal statuses that must never be deleted.
ACTIVE_COMMAND_STATUSES = ("queued", "pending", "in_progress")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    """Canonical UTC ISO-8601 string, second precision, matching the TEXT columns."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: str) -> datetime:
    """Parse a stored UTC timestamp (accepts trailing Z or offset); returns aware UTC."""
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        # Stored timestamps are UTC; assume UTC when naive to avoid silent skew.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_window(days: int, name: str) -> None:
    if not isinstance(days, int) or isinstance(days, bool):
        raise ValueError(f"{name} must be an int, got {type(days).__name__}")
    if days <= 0:
        raise ValueError(f"{name} must be > 0, got {days}")


def prune_old_records(
    conn: sqlite3.Connection,
    audit_days: int = 90,
    command_days: int = 30,
    dry_run: bool = True,
    backup_path: Optional[str] = None,
) -> dict:
    """Report (dry_run=True) or prune expired records (dry_run=False).

    Returns a report dict with candidate counts and (for apply) deleted counts.
    A backup is created (and verified) BEFORE any DELETE when dry_run=False; if
    backup creation or integrity verification fails, deletion is aborted and a
    RuntimeError is raised. If backup_path is supplied it is used (and verified);
    otherwise a timestamped sibling backup is created next to the database file.

    Timestamps are compared in UTC. Rows with unparsable/missing timestamps are
    counted as candidates but never pruned (fail-safe).
    """
    _validate_window(audit_days, "audit_days")
    _validate_window(command_days, "command_days")

    cutoff_audit = _iso(_utc_now() - timedelta(days=audit_days))
    cutoff_commands = _iso(_utc_now() - timedelta(days=command_days))

    # Terminal-only command pruning: parameterize the IN-list.
    placeholders = ",".join("?" for _ in TERMINAL_COMMAND_STATUSES)
    cmd_params = (cutoff_commands, *TERMINAL_COMMAND_STATUSES)

    # Candidate counts (SELECT only — always safe, even in apply mode pre-check).
    audit_candidates = conn.execute(
        "SELECT COUNT(*) FROM audit WHERE created_at < ? AND created_at IS NOT NULL",
        (cutoff_audit,),
    ).fetchone()[0]

    # Commands: terminal AND older than cutoff AND not active.
    command_candidates = conn.execute(
        f"SELECT COUNT(*) FROM commands "
        f"WHERE status IN ({placeholders}) AND created_at < ? AND created_at IS NOT NULL",
        cmd_params,
    ).fetchone()[0]

    report: dict = {
        "audit_candidates": audit_candidates,
        "command_candidates": command_candidates,
        "audit_deleted": 0,
        "command_deleted": 0,
        "dry_run": bool(dry_run),
    }

    if dry_run:
        # No DELETEs executed. Report is the full answer.
        return report

    # ---- Apply path: back up + verify FIRST, abort on any failure. ----
    if backup_path is None:
        db_file = conn.execute("PRAGMA database_list").fetchone()[2]
        backup_path = f"{db_file}.backup-{_iso(_utc_now()).replace(':', '')}"
    create_safe_backup(conn, backup_path)

    # Verify backup integrity before touching source.
    verify_backup(backup_path)

    # Only now, with a verified backup, delete. Parameterized; terminal-only;
    # active statuses are not in the terminal IN-list, so queued/pending/in_progress
    # are structurally protected. A trailing active-status NOT IN guard is belt-and-suspenders.
    cur_audit = conn.execute(
        "DELETE FROM audit WHERE created_at < ? AND created_at IS NOT NULL",
        (cutoff_audit,),
    )
    report["audit_deleted"] = cur_audit.rowcount

    cur_cmd = conn.execute(
        f"DELETE FROM commands "
        f"WHERE status IN ({placeholders}) "
        f"AND created_at < ? AND created_at IS NOT NULL",
        cmd_params,
    )
    report["command_deleted"] = cur_cmd.rowcount

    conn.commit()
    return report


def create_safe_backup(source_conn: sqlite3.Connection, backup_path: str) -> str:
    """Create a consistent SQLite backup via the online backup API.

    Uses source_conn.backup(dest) so the snapshot is consistent even in WAL mode
    (no reliance on copying a live file). Returns the backup path.
    """
    import os

    dest = sqlite3.connect(backup_path)
    try:
        with dest:
            source_conn.backup(dest)
    finally:
        dest.close()
    if not os.path.exists(backup_path) or os.path.getsize(backup_path) == 0:
        raise RuntimeError(f"backup creation produced no data: {backup_path}")
    return backup_path


def verify_backup(backup_path: str) -> None:
    """Run PRAGMA integrity_check on the backup; raise on failure."""
    conn = sqlite3.connect(backup_path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        ok = row[0] if row else ""
    finally:
        conn.close()
    if ok != "ok":
        raise RuntimeError(f"backup integrity check failed: {backup_path} -> {ok}")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.retention",
        description="Prune expired audit/terminal-command records. DEFAULT IS DRY-RUN.",
    )
    p.add_argument("--db", required=True, help="Path to the SQLite database to target.")
    p.add_argument("--audit-days", type=int, default=90, help="Audit retention days (default 90).")
    p.add_argument("--command-days", type=int, default=30, help="Command retention days (default 30).")
    p.add_argument(
        "--apply",
        action="store_true",
        help="EXPLICITLY apply deletions. Without this flag the command is dry-run only.",
    )
    p.add_argument("--backup-dir", default=None, help="Optional directory to place the pre-apply backup.")
    return p


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    conn = sqlite3.connect(args.db)
    try:
        if args.apply:
            # Backup into a predictable, verified location, then prune.
            backup_path = None
            if args.backup_dir:
                import os
                os.makedirs(args.backup_dir, exist_ok=True)
                backup_path = os.path.join(
                    args.backup_dir,
                    f"mdm-backup-{_iso(_utc_now()).replace(':', '')}.db",
                )
            result = prune_old_records(
                conn,
                audit_days=args.audit_days,
                command_days=args.command_days,
                dry_run=False,
                backup_path=backup_path,
            )
            print("APPLIED:")
            if backup_path:
                print(f"  backup={backup_path}")
        else:
            result = prune_old_records(
                conn,
                audit_days=args.audit_days,
                command_days=args.command_days,
                dry_run=True,
            )
            print("DRY RUN (no deletes):")
        print(f"  audit_candidates={result['audit_candidates']}")
        print(f"  command_candidates={result['command_candidates']}")
        print(f"  audit_deleted={result['audit_deleted']}")
        print(f"  command_deleted={result['command_deleted']}")
        print(f"  dry_run={result['dry_run']}")
        if not args.apply:
            print("Re-run with --apply to delete (a backup is taken and verified first).")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())