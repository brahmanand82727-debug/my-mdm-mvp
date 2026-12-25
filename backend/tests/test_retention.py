"""Phase 2B PR #1: data retention (dry-run default, terminal-only command pruning,
UTC/parameterized SQL) and safe WAL-mode SQLite backup via the online backup API."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app import retention  # noqa: E402


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _old_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS audit (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            command_id TEXT,
            device_id TEXT,
            action TEXT,
            actor TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS commands (
            command_id TEXT PRIMARY KEY,
            device_id TEXT,
            action TEXT,
            status TEXT NOT NULL DEFAULT 'queued',
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def _seed(conn: sqlite3.Connection) -> None:
    # Audit: 100 days old (prunable), 5 days old (keep).
    conn.execute("INSERT INTO audit (command_id, device_id, action, actor, created_at) VALUES (?,?,?,?,?)",
                 ("c1", "d1", "LOCK", "admin", _old_iso(100)))
    conn.execute("INSERT INTO audit (command_id, device_id, action, actor, created_at) VALUES (?,?,?,?,?)",
                 ("c2", "d1", "STATUS", "admin", _old_iso(5)))
    # Commands: old terminal (prunable), old QUEUED (MUST keep), old IN_PROGRESS (MUST keep),
    # old FAILED (prunable), recent queued (keep).
    conn.execute("INSERT INTO commands (command_id, device_id, action, status, created_at) VALUES (?,?,?,?,?)",
                 ("old_done", "d1", "LOCK", "done", _old_iso(100)))
    conn.execute("INSERT INTO commands (command_id, device_id, action, status, created_at) VALUES (?,?,?,?,?)",
                 ("old_queued", "d1", "UNLOCK", "queued", _old_iso(100)))
    conn.execute("INSERT INTO commands (command_id, device_id, action, status, created_at) VALUES (?,?,?,?,?)",
                 ("old_inprogress", "d1", "STATUS", "in_progress", _old_iso(100)))
    conn.execute("INSERT INTO commands (command_id, device_id, action, status, created_at) VALUES (?,?,?,?,?)",
                 ("old_failed", "d1", "LOCATION", "failed", _old_iso(100)))
    conn.execute("INSERT INTO commands (command_id, device_id, action, status, created_at) VALUES (?,?,?,?,?)",
                 ("new_queued", "d1", "LOCK", "queued", _old_iso(1)))
    conn.commit()


def _count(conn: sqlite3.Connection, table: str, where: str = "") -> int:
    sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
    return conn.execute(sql).fetchone()[0]


def test_dry_run_default_executes_no_deletes(tmp_path):
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    # default dry_run=True
    report = retention.prune_old_records(conn, audit_days=90, command_days=30)
    assert report["dry_run"] is True
    assert report["audit_candidates"] == 1          # only the 100-day-old audit
    assert report["command_candidates"] == 2         # old_done + old_failed (terminal old)
    assert report["audit_deleted"] == 0 and report["command_deleted"] == 0
    # nothing deleted
    assert _count(conn, "audit") == 2
    assert _count(conn, "commands") == 5
    conn.close()


def test_dry_run_explicit_is_noop(tmp_path):
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    report = retention.prune_old_records(conn, dry_run=True)
    assert report["dry_run"] is True
    assert _count(conn, "audit") == 2
    assert _count(conn, "commands") == 5
    conn.close()


def test_apply_deletes_only_expired_terminal_and_audit(tmp_path):
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    report = retention.prune_old_records(conn, audit_days=90, command_days=30, dry_run=False)
    assert report["dry_run"] is False
    assert report["audit_deleted"] == 1
    assert report["command_deleted"] == 2  # old_done, old_failed only
    # audit: old one gone, recent kept
    assert _count(conn, "audit") == 1
    assert _count(conn, "commands", "status='queued'") == 2      # old_queued + new_queued preserved
    assert _count(conn, "commands", "status='in_progress'") == 1  # old_inprogress preserved
    assert _count(conn, "commands", "status='done'") == 0
    assert _count(conn, "commands", "status='failed'") == 0
    # verify a specific old queued survived by id
    survivor = conn.execute("SELECT command_id FROM commands WHERE command_id='old_queued'").fetchone()
    assert survivor is not None
    conn.close()


def test_invalid_windows_raise(tmp_path):
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    with pytest.raises(ValueError):
        retention.prune_old_records(conn, audit_days=0, dry_run=True)
    with pytest.raises(ValueError):
        retention.prune_old_records(conn, command_days=-5, dry_run=True)
    # no deletes on invalid input
    assert _count(conn, "audit") == 2
    assert _count(conn, "commands") == 5
    conn.close()


def test_backup_in_wal_mode_is_readable_and_restorable(tmp_path):
    db = tmp_path / "wal.db"
    conn = _make_db(db)
    _seed(conn)
    # enable WAL on the source
    conn.execute("PRAGMA journal_mode=WAL")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    backup = tmp_path / "wal_backup.db"
    retention.create_safe_backup(conn, backup)
    retention.verify_backup(str(backup))
    # backup is restorable: open it and see seeded rows
    b = sqlite3.connect(backup)
    try:
        assert b.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert b.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 2
        assert b.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 5
        # restore into a fresh DB and confirm content
        restored = tmp_path / "restored.db"
        src = sqlite3.connect(backup)
        dst = sqlite3.connect(restored)
        try:
            src.backup(dst)
        finally:
            src.close(); dst.close()
        r = sqlite3.connect(restored)
        try:
            assert r.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 5
        finally:
            r.close()
    finally:
        b.close()
    conn.close()


def test_backup_aborts_deletion_when_integrity_fails(tmp_path, monkeypatch):
    """If verify_backup raises, prune must NOT delete and must propagate."""
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    # Force verification failure to simulate a corrupted/unreadable backup.
    monkeypatch.setattr(retention, "verify_backup", lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        retention.prune_old_records(conn, dry_run=False)
    # nothing deleted because backup/verify step aborted first
    assert _count(conn, "audit") == 2
    assert _count(conn, "commands") == 5
    conn.close()


def test_cli_defaults_to_dry_run(tmp_path, capsys):
    db = tmp_path / "t.db"
    conn = _make_db(db)
    _seed(conn)
    conn.close()
    rc = retention.main(["--db", str(db)])  # no --apply -> dry run
    out = capsys.readouterr().out
    assert rc == 0
    assert "DRY RUN" in out
    assert "dry_run=True" in out
    conn2 = sqlite3.connect(db)
    assert _count(conn2, "audit") == 2
    assert _count(conn2, "commands") == 5
    conn2.close()