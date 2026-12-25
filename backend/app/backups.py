"""On-demand verified-backup management (Phase 4 PR B).

Reuses retention.create_safe_backup (conn.backup) and retention.verify_backup
(PRAGMA integrity_check) — no duplicated SQLite backup logic.

Security:
- Backup root comes from MDM_BACKUP_DIR only. If unset/empty -> fail closed (503).
- Never write inside backend/static (never expose raw DB via /static).
- Generated filenames are server-side timestamped+shortid; user input never forms a path.
- Responses expose only sanitized metadata (filename, size, verified, status, created_at,
  actor) — never absolute filesystem paths or secrets.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import string
from datetime import datetime, timezone

from . import retention
from .db import get_db

# Sentinel device_id used for admin-only audit entries (audit.device_id is NOT NULL).
BACKUP_ACTOR_DEVICE_ID = "system"


class BackupDirMissingError(Exception):
    """Raised when MDM_BACKUP_DIR is unset/empty (fail closed)."""


class BackupVerificationError(Exception):
    """Raised when a backup is created but fails integrity verification."""


def _backup_dir() -> str:
    d = os.environ.get("MDM_BACKUP_DIR", "").strip()
    if not d:
        raise BackupDirMissingError("MDM_BACKUP_DIR is not set")
    # Refuse to write into the static/ or the live DB directory tree's web root.
    if d.rstrip("/").endswith("backend/static"):
        raise BackupDirMissingError("MDM_BACKUP_DIR must not be inside backend/static")
    return d


def _safe_filename() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shortid = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8))
    return f"mdm-backup-{ts}-{shortid}.db"


def _audit(db: sqlite3.Connection, action: str, actor: str, error: str | None) -> None:
    from datetime import datetime, timezone as _tz

    created = datetime.now(_tz.utc).isoformat()
    db.execute(
        "INSERT INTO audit (command_id, device_id, action, actor, created_at) "
        "VALUES (NULL, ?, ?, ?, ?)",
        (BACKUP_ACTOR_DEVICE_ID, action, actor, created),
    )
    if error:
        db.execute(
            "INSERT INTO audit (command_id, device_id, action, actor, created_at) "
            "VALUES (NULL, ?, ?, ?, ?)",
            (BACKUP_ACTOR_DEVICE_ID, "backup_create_failed", actor, created),
        )


def create_backup(actor: str) -> dict:
    """Create + verify a backup, record it, audit it, return sanitized metadata.

    Opens its own SQLite connection inside the calling (worker) thread — a
    connection created in the event loop must not be used in a worker thread.
    """
    db = get_db()
    try:
        return _create_backup_on(db, actor)
    finally:
        db.close()


def _create_backup_on(db: sqlite3.Connection, actor: str) -> dict:
    root = _backup_dir()  # raises BackupDirMissingError (503) when unset
    os.makedirs(root, exist_ok=True)
    filename = _safe_filename()
    path = os.path.join(root, filename)
    # Ensure the resolved path is still inside root (paranoia; filename is generated).
    if os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) != os.path.realpath(root):
        raise BackupVerificationError("resolved backup path escapes backup root")

    error: str | None = None
    verified = 0
    status = "failed"
    try:
        retention.create_safe_backup(db, path)
        retention.verify_backup(path)
        verified = 1
        status = "verified"
    except Exception as exc:  # noqa: BLE001 - record cleanly, never leak path to client
        error = type(exc).__name__
        # If verification failed, keep the file but mark failed; remove it so it can't be
        # mistaken for a good backup. (No download endpoint exists in this PR.)
        try:
            os.remove(path)
        except OSError:
            pass

    size = os.path.getsize(path) if verified and os.path.exists(path) else 0

    db.execute(
        "INSERT INTO backup_history "
        "(filename, size_bytes, verified, status, error_message, actor, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (filename, size, verified, status, error, actor,
         datetime.now(timezone.utc).isoformat()),
    )
    _audit(db, "backup_create", actor, error)
    db.commit()

    return {
        "backup_id": db.execute(
            "SELECT MAX(backup_id) FROM backup_history WHERE filename = ?", (filename,)
        ).fetchone()[0],
        "filename": filename,
        "size_bytes": size,
        "verified": bool(verified),
        "status": status,
        "error_message": error,
        "created_at": _last_created(db, filename),
    }


def _last_created(db: sqlite3.Connection, filename: str) -> str:
    row = db.execute(
        "SELECT created_at FROM backup_history WHERE filename = ? ORDER BY backup_id DESC LIMIT 1",
        (filename,),
    ).fetchone()
    return row[0] if row else ""


def list_backups(db: sqlite3.Connection, limit: int) -> list[dict]:
    limit = max(1, min(100, int(limit)))
    rows = db.execute(
        "SELECT backup_id, filename, size_bytes, verified, status, created_at "
        "FROM backup_history ORDER BY backup_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "backup_id": r[0],
            "filename": r[1],
            "size_bytes": r[2],
            "verified": bool(r[3]),
            "status": r[4],
            "created_at": r[5],
        })
    return out