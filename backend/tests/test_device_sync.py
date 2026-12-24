"""Tests for device-scoped command pull + result reporting (sync worker)."""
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
    import app.db as db_mod
    db_mod.DB_PATH = tmp_path / "test.db"
    db_mod.init_db()
    with TestClient(app) as c:
        yield c


def _device_token(client, name="sync-phone"):
    return client.post("/auth/register", json={"device_name": name}).json()


def test_device_can_pull_own_queued_commands(client):
    dev = _device_token(client)
    device_id = dev["device_id"]
    dev_token = dev["token"]
    admin = create_access_token(subject="admin", scope="admin", ttl_minutes=5)

    # Queue a LOCK as admin
    r = client.post(f"/admin/devices/{device_id}/commands",
                    json={"command": "LOCK"}, headers={"Authorization": f"Bearer {admin}"})
    assert r.status_code == 202

    r = client.get("/device/commands", headers={"Authorization": f"Bearer {dev_token}"})
    assert r.status_code == 200
    cmds = r.json()
    assert len(cmds) == 1
    assert cmds[0]["command"] == "LOCK"
    assert cmds[0]["command_id"]


def test_device_can_report_result_for_own_command(client):
    dev = _device_token(client)
    device_id = dev["device_id"]
    dev_token = dev["token"]
    admin = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    cid = client.post(f"/admin/devices/{device_id}/commands",
                     json={"command": "UNLOCK"}, headers={"Authorization": f"Bearer {admin}"}).json()["command_id"]

    r = client.post(f"/device/commands/{cid}/result",
                    json={"status": "done", "detail": "unlocked"},
                    headers={"Authorization": f"Bearer {dev_token}"})
    assert r.status_code == 200
    assert r.json()["status"] == "done"

    # Now it is no longer pending
    pending = client.get("/device/commands", headers={"Authorization": f"Bearer {dev_token}"}).json()
    assert pending == []


def test_device_cannot_report_others_command(client):
    a = _device_token(client, "a")
    b = _device_token(client, "b")
    admin = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    cid = client.post(f"/admin/devices/{a['device_id']}/commands",
                     json={"command": "LOCK"}, headers={"Authorization": f"Bearer {admin}"}).json()["command_id"]

    r = client.post(f"/device/commands/{cid}/result",
                    json={"status": "done"},
                    headers={"Authorization": f"Bearer {b['token']}"})
    assert r.status_code == 404


def test_device_token_cannot_use_admin_endpoints(client):
    dev = _device_token(client)
    r = client.get("/admin/devices", headers={"Authorization": f"Bearer {dev['token']}"})
    assert r.status_code == 403


def test_missing_token_401(client):
    assert client.get("/device/commands").status_code == 401
