"""PR #17 bugfix tests:

1. Register -> Approve -> GET /device/commands with the ORIGINAL registration
   token returns 200 (NOT 403).  Regression for: approve_device bumped
   token_version 0->1 on initial approval, invalidating the freshly minted
   token (ver 0) -> 403/4403.
2. Revoke -> GET /device/commands with the old token still returns 403.
3. GET /admin/devices/{device_id} and GET /admin/devices/{device_id}/usage
   return 200 cleanly even before the first usage upload (no 404).

Temp SQLite DBs via tmp_path only; zero prod DB access.
"""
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


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.main as main_mod
    main_mod._register_hits.clear()
    with _make_client(tmp_path, monkeypatch) as c:
        yield c


@pytest.fixture()
def admin_headers() -> dict:
    token = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    return {"Authorization": f"Bearer {token}"}


def _register(client, name="pr17-phone"):
    r = client.post("/auth/register", json={"device_name": name})
    assert r.status_code == 200, r.text
    return r.json()


def _approve(client, admin_headers, device_id):
    return client.post(f"/admin/devices/{device_id}/approve",
                       headers=admin_headers)


def _revoke(client, admin_headers, device_id):
    return client.post(f"/admin/devices/{device_id}/revoke",
                       headers=admin_headers)


def test_01_approve_does_not_invalidate_fresh_registration_token(client, admin_headers):
    """Register -> Approve -> original registration token still works (200)."""
    dev = _register(client, "approve-fresh")
    device_id = dev["device_id"]
    token = dev["token"]

    # Before approve: token works (ver 0 == token_version 0)
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    r = _approve(client, admin_headers, device_id)
    assert r.status_code == 200
    assert r.json()["status"] == "approved"

    # CRITICAL regression: after initial approve the SAME token must still work.
    # (Old code bumped token_version to 1 here -> 403.)
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_02_revoke_still_blocks_original_token(client, admin_headers):
    """Revoke -> GET /device/commands with the old token returns 403."""
    dev = _register(client, "revoke-pr17")
    device_id = dev["device_id"]
    token = dev["token"]

    _approve(client, admin_headers, device_id)
    # sanity: works after approve
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    r = _revoke(client, admin_headers, device_id)
    assert r.status_code == 200
    assert r.json()["status"] == "revoked"

    # Old token invalid after revoke (revoke bumps token_version / sets revoked)
    assert client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_03_admin_device_detail_and_usage_200_before_first_upload(client, admin_headers):
    """GET /admin/devices/{id} and /usage return 200 (no 404) before first upload."""
    dev = _register(client, "no-usage-yet")
    device_id = dev["device_id"]
    _approve(client, admin_headers, device_id)

    # Single-device detail endpoint
    r_detail = client.get(f"/admin/devices/{device_id}", headers=admin_headers)
    assert r_detail.status_code == 200, r_detail.text
    body = r_detail.json()
    assert body["device_id"] == device_id
    assert body["status"] == "approved"

    # Usage before first upload: 200 with empty apps list (NOT 404)
    r_usage = client.get(f"/admin/devices/{device_id}/usage", headers=admin_headers)
    assert r_usage.status_code == 200, r_usage.text
    ubody = r_usage.json()
    assert ubody["device_id"] == device_id
    assert ubody["apps"] == []

    # Unknown device -> 404 is still correct
    assert client.get("/admin/devices/doesnotexist", headers=admin_headers).status_code == 404