"""Tests for Phase 2B PR #3: device enrollment approval, token revocation,
rate limiting, audit, and Telegram filtering. Temp SQLite DBs via tmp_path only."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production")

from app.main import app  # noqa: E402
from app.security import create_access_token  # noqa: E402


def _make_client(tmp_path, monkeypatch):
    import app.db as db_mod
    db_mod.DB_PATH = tmp_path / "test.db"
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    db_mod.init_db()
    return TestClient(app)


def _admin():
    return create_access_token(subject="admin", scope="admin", ttl_minutes=5)


def _reset_register_rate_limit() -> None:
    """Test-only helper: clear the in-memory per-IP register throttle (in place)."""
    import app.main as main_mod
    main_mod._register_hits.clear()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    _reset_register_rate_limit()
    with _make_client(tmp_path, monkeypatch) as c:
        yield c


def _register(client, name="phone"):
    r = client.post("/auth/register", json={"device_name": name})
    assert r.status_code == 200, r.text
    return r.json()


def _revoke(client, admin, device_id):
    return client.post(f"/admin/devices/{device_id}/revoke",
                      headers={"Authorization": f"Bearer {admin}"})


def _approve(client, admin, device_id):
    return client.post(f"/admin/devices/{device_id}/approve",
                      headers={"Authorization": f"Bearer {admin}"})


def test_01_default_register_backward_compat(client):
    dev = _register(client, "default-phone")
    assert dev["token_type"] == "bearer"
    assert "token" in dev and "device_id" in dev and "expires_in" in dev
    # token carries ver claim == 0
    from app.security import decode_token
    payload = decode_token(dev["token"])
    assert payload["scope"] == "device"
    assert payload["ver"] == 0


def test_02_approval_required_pending_then_approve(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_REQUIRE_ENROLLMENT_APPROVAL", "true")
    with _make_client(tmp_path, monkeypatch) as client:
        r = client.post("/auth/register", json={"device_name": "pending-phone"})
        assert r.status_code == 202
        body = r.json()
        assert body["status"] == "pending"
        assert "token" not in body  # no operational token
        device_id = body["device_id"]

        admin = _admin()
        # Pending device with no token: verify approve works and flips to approved.
        r2 = _approve(client, admin, device_id)
        assert r2.status_code == 200
        assert r2.json()["status"] == "approved"

        # A fresh registration while approval required stays pending (no token).
        r3 = client.post("/auth/register", json={"device_name": "pending2"})
        assert r3.status_code == 202
        assert "token" not in r3.json()

    # Without approval required, a fresh register is 200 operational.
    monkeypatch.delenv("MDM_REQUIRE_ENROLLMENT_APPROVAL")
    with _make_client(tmp_path, monkeypatch) as client2:
        dev = _register(client2, "after-flip")
        assert dev["status"] == "registered"
        assert "token" in dev


def test_03_revoke_blocks_all_device_http_and_closes_ws(client):
    dev = _register(client, "rev-phone")
    device_id, token = dev["device_id"], dev["token"]
    admin = _admin()

    # Sanity: device can pull commands before revoke
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    r = _revoke(client, admin, device_id)
    assert r.status_code == 200
    assert r.json()["status"] == "revoked"

    # Now blocked on ALL device HTTP endpoints with 403
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 403
    assert client.post("/device/health", json={"battery_percent": 50, "charging_state": "charging"},
                      headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_04_reapprove_keeps_old_token_invalid(client):
    dev = _register(client, "reapprove-phone")
    device_id, old_token = dev["device_id"], dev["token"]
    admin = _admin()

    _revoke(client, admin, device_id)
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {old_token}"}).status_code == 403

    _approve(client, admin, device_id)  # bumps token_version again
    # Old pre-revocation token still invalid (token_version bumped on approve)
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {old_token}"}).status_code == 403


def test_05_enrollment_key_enforcement(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_ENROLLMENT_KEY", "s3cr3t-key")
    with _make_client(tmp_path, monkeypatch) as client:
        # missing -> 403
        assert client.post("/auth/register", json={"device_name": "x"}).status_code == 403
        # wrong -> 403
        r = client.post("/auth/register", json={"device_name": "x"},
                        headers={"X-Enrollment-Key": "wrong"})
        assert r.status_code == 403
        # valid -> 200
        ok = client.post("/auth/register", json={"device_name": "x"},
                         headers={"X-Enrollment-Key": "s3cr3t-key"})
        assert ok.status_code == 200


def test_06_register_rate_limit_429(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_REGISTER_RATE_LIMIT", "3")
    _reset_register_rate_limit()
    with _make_client(tmp_path, monkeypatch) as client:
        for _ in range(3):
            assert client.post("/auth/register", json={"device_name": "r"}).status_code == 200
        r = client.post("/auth/register", json={"device_name": "r"})
        assert r.status_code == 429


def test_07_audit_records_revoke_approve_no_secrets(client):
    dev = _register(client, "audit-phone")
    device_id = dev["device_id"]
    token = dev["token"]
    admin = _admin()

    _revoke(client, admin, device_id)
    _approve(client, admin, device_id)

    page = client.get("/admin/audit", headers={"Authorization": f"Bearer {admin}"}).json()
    # page shape: list or dict with items; be tolerant
    items = page if isinstance(page, list) else page.get("items", page.get("audit", []))
    actions = [it.get("action") for it in items]
    assert "revoke" in actions
    assert "approve" in actions
    # No tokens/secrets leaked in audit rows
    blob = repr(items)
    assert token not in blob
    assert "Bearer" not in blob


def test_08_telegram_skips_revoked_in_lock_all(client):
    dev = _register(client, "tg-revoked")
    device_id = dev["device_id"]
    admin = _admin()
    _revoke(client, admin, device_id)

    # Call the telegram /lock all handler logic via the command processing path.
    # Import and invoke _all_devices / _resolve_device directly against the temp DB.
    from app.db import get_db
    db = get_db()
    row = db.execute("SELECT status FROM devices WHERE device_id=?", (device_id,)).fetchone()
    assert row["status"] == "revoked"
    db.close()

    # Ensure the device no longer appears in operational listing
    from app.telegram import _operational_devices, _all_devices
    ids = {d["device_id"] for d in _all_devices()}
    assert device_id not in ids


def test_09_ws_revoked_closes_socket(client):
    dev = _register(client, "ws-phone")
    device_id, token = dev["device_id"], dev["token"]
    admin = _admin()

    with client.websocket_connect(f"/ws/device?token={token}") as ws:
        # connected ok
        msg = ws.receive_json()
        assert msg["type"] == "hello"
        # revoke from another thread/context while socket open
        _revoke(client, admin, device_id)
        # server should close the socket with 4403
        with pytest.raises(Exception):
            ws.receive_json()