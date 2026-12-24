"""Test fixtures + endpoints for the MDM backend."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production")
os.environ.setdefault("MDM_DB_PATH", str(ROOT / "backend" / "test.db"))

from app.main import app  # noqa: E402
from app.security import create_access_token  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    # Re-import db path dynamically: app.main imports init_db() at import time,
    # so reset the module-level DB path before creating the client.
    import app.db as db_mod

    db_mod.DB_PATH = tmp_path / "test.db"
    db_mod.init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def admin_headers() -> dict:
    token = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    return {"Authorization": f"Bearer {token}"}


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_register_device_returns_jwt(client):
    r = client.post(
        "/auth/register",
        json={"device_name": "CPH2665", "android_version": "14", "model": "CPH2665", "sdk_int": 34},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["device_id"]
    assert body["token"]
    assert body["token_type"] == "bearer"


def test_admin_list_devices_requires_token(client):
    assert client.get("/admin/devices").status_code == 401


def test_admin_list_devices_ok(client, admin_headers):
    client.post("/auth/register", json={"device_name": "phone-1"})
    r = client.get("/admin/devices", headers=admin_headers)
    assert r.status_code == 200
    names = [d["device_name"] for d in r.json()]
    assert "phone-1" in names


def test_queue_lock_command(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "phone-2"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/commands",
        json={"command": "LOCK"},
        headers=admin_headers,
    )
    assert r.status_code == 202
    body = r.json()
    assert body["command"] == "LOCK"
    assert body["status"] == "queued"
    assert body["command_id"]


def test_queue_unknown_command_rejected(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "phone-3"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/commands",
        json={"command": "DELETE_PHONE"},
        headers=admin_headers,
    )
    assert r.status_code == 422


def test_queue_for_device_not_found(client, admin_headers):
    r = client.post(
        "/admin/devices/does-not-exist/commands",
        json={"command": "STATUS"},
        headers=admin_headers,
    )
    assert r.status_code == 404


def test_device_scope_token_cannot_use_admin_endpoints(client):
    device_token = client.post("/auth/register", json={"device_name": "phone-4"}).json()["token"]
    r = client.get("/admin/devices", headers={"Authorization": f"Bearer {device_token}"})
    assert r.status_code == 403
