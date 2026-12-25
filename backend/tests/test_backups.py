"""Phase 4 PR B: on-demand verified-backup API + dashboard visibility.

Temp SQLite DBs (tmp_path) and temp backup dirs (MDM_BACKUP_DIR -> tmp_path).
ZERO production/runtime DB access; no real Telegram calls.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production-32charsmin")

import tempfile as _tempfile

_TMP_DB_DIR = _tempfile.mkdtemp(prefix="mdm-backups-import-")
os.environ["MDM_DB_PATH"] = os.path.join(_TMP_DB_DIR, "import.db")

from app.main import app  # noqa: E402


def _make_client(tmp_path, monkeypatch, backup_dir=None, admin_pw="pw"):
    import app.db as db_mod
    import app.dashboard as dash_mod
    db_mod.DB_PATH = tmp_path / "test.db"
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    db_mod.init_db()
    dash_mod._reset_admin_login_hits()
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", admin_pw)
    if backup_dir is None:
        monkeypatch.delenv("MDM_BACKUP_DIR", raising=False)
    else:
        monkeypatch.setenv("MDM_BACKUP_DIR", str(backup_dir))
    return TestClient(app)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _make_client(tmp_path, monkeypatch, backup_dir=tmp_path / "backups") as c:
        yield c


def _admin(client, pw="pw"):
    r = client.post("/auth/admin", json={"password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _register(client, name="bk-phone"):
    r = client.post("/auth/register", json={"device_name": name})
    assert r.status_code in (200, 201), r.text
    return r.json()["token"]


# --------------------------------------------------------------------------- #
# Fail closed when MDM_BACKUP_DIR unset
# --------------------------------------------------------------------------- #

def test_create_backup_fails_closed_when_dir_unset(tmp_path, monkeypatch):
    with _make_client(tmp_path, monkeypatch, backup_dir=None) as c:
        ah = _admin(c)
        r = c.post("/admin/backups", headers=ah)
        assert r.status_code == 503, r.text
        # no backup artifact created anywhere under tmp_path
        assert list(tmp_path.glob("mdm-backup-*.db")) == []


# --------------------------------------------------------------------------- #
# Happy path: verified backup created, listed, audited, no absolute path leaked
# --------------------------------------------------------------------------- #

def test_create_backup_verified_listed_audited_no_path_leak(client, tmp_path):
    ah = _admin(client)
    r = client.post("/admin/backups", headers=ah)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["verified"] is True
    assert body["status"] == "verified"
    assert body["filename"].startswith("mdm-backup-") and body["filename"].endswith(".db")
    assert body["size_bytes"] > 0
    # response exposes no absolute filesystem path
    assert str(tmp_path) not in r.text
    assert "/tmp/" not in r.text

    # listed in history
    lst = client.get("/admin/backups", headers=ah)
    assert lst.status_code == 200
    data = lst.json()
    assert data["count"] >= 1
    assert any(b["filename"] == body["filename"] and b["verified"] for b in data["backups"])

    # backup file actually exists inside the backup dir and is a valid SQLite db
    import sqlite3
    files = list((tmp_path / "backups").glob("mdm-backup-*.db"))
    assert len(files) == 1
    conn = sqlite3.connect(str(files[0]))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # audit entry recorded (action=backup_create) with sanitized metadata only
    audit = client.get("/admin/audit?limit=50&offset=0", headers=ah).json()
    assert any(e["action"] == "backup_create" for e in audit["items"])
    # audit rows must not expose absolute backup dir paths
    for e in audit["items"]:
        assert str(tmp_path) not in (e.get("device_id") or "")


# --------------------------------------------------------------------------- #
# Failed verification path: recorded as failed/verified=False cleanly
# --------------------------------------------------------------------------- #

def test_create_backup_failed_verification_recorded_cleanly(client, tmp_path, monkeypatch):
    import app.backups as bk

    def _boom(path):
        raise RuntimeError("simulated integrity failure")

    monkeypatch.setattr(bk.retention, "verify_backup", _boom)
    ah = _admin(client)
    r = client.post("/admin/backups", headers=ah)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["verified"] is False
    assert body["status"] == "failed"
    assert body["error_message"] == "RuntimeError"  # sanitized: type name only

    # no leftover partial backup file
    assert list((tmp_path / "backups").glob("mdm-backup-*.db")) == []

    # listed as failed
    lst = client.get("/admin/backups", headers=ah).json()
    assert any(b["filename"] == body["filename"] and not b["verified"] for b in lst["backups"])


# --------------------------------------------------------------------------- #
# Auth gating: 401 unauth, 403 device-scope, on both endpoints
# --------------------------------------------------------------------------- #

def test_backups_auth_gating(client, tmp_path, monkeypatch):
    # 401 unauthenticated
    assert client.post("/admin/backups").status_code == 401
    assert client.get("/admin/backups").status_code == 401

    ah = _admin(client)
    # device-scope token -> 403 on both
    tok = _register(client, "scope-phone")
    dh = {"Authorization": f"Bearer {tok}"}
    assert client.post("/admin/backups", headers=dh).status_code == 403
    assert client.get("/admin/backups", headers=dh).status_code == 403


# --------------------------------------------------------------------------- #
# Limit bounds on GET /admin/backups
# --------------------------------------------------------------------------- #

def test_backups_limit_bounded(client):
    ah = _admin(client)
    client.post("/admin/backups", headers=ah)
    client.post("/admin/backups", headers=ah)
    r = client.get("/admin/backups?limit=1", headers=ah)  # honored
    assert r.status_code == 200
    assert r.json()["count"] == 1
    # out-of-range (>100) rejected with 422 (bounded by validation)
    assert client.get("/admin/backups?limit=1000", headers=ah).status_code == 422
    # limit=0 / negative -> 422 (ge=1)
    assert client.get("/admin/backups?limit=0", headers=ah).status_code == 422


# --------------------------------------------------------------------------- #
# Static XSS stays green (no sinks in app.js/index.html)
# --------------------------------------------------------------------------- #

def test_dashboard_static_no_xss_sinks():
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text().lower()
    html = (ROOT / "backend" / "static" / "dashboard" / "index.html").read_text().lower()
    for sink in ("innerhtml", "outerhtml", "document.write"):
        assert sink not in js, f"app.js sink: {sink}"
        assert sink not in html, f"index.html sink: {sink}"
    assert "onclick=" not in js and "onclick=" not in html
    assert "onerror=" not in html


# --------------------------------------------------------------------------- #
# Sanity: dashboard still serves and app.js references the backups endpoint
# --------------------------------------------------------------------------- #

def test_dashboard_serves_and_wires_backups(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "Backups" in r.text
    assert "backup-create-btn" in r.text
    js = client.get("/static/dashboard/app.js")
    assert js.status_code == 200
    assert "/admin/backups" in js.text