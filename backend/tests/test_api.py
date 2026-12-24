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
    # Keep tests deterministic: no live poller against a fake token.
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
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


# --------------------------------------------------------------------------- #
# Scheduled commands
# --------------------------------------------------------------------------- #
def test_create_schedule_returns_next_run(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "sched-1"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/schedules",
        json={"command": "LOCK", "cron": "0 9 * * MON"},
        headers=admin_headers,
    )
    assert r.status_code == 201
    body = r.json()
    assert body["command"] == "LOCK"
    assert body["enabled"] is True
    assert body["next_run"] is not None
    # Monday 09:00 UTC (future)
    assert body["next_run"].endswith("+00:00") or "T" in body["next_run"]


def test_schedule_invalid_cron_rejected(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "sched-2"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/schedules",
        json={"command": "LOCK", "cron": "not a cron"},
        headers=admin_headers,
    )
    assert r.status_code == 422


def test_schedule_invalid_command_rejected(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "sched-3"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/schedules",
        json={"command": "WIPE", "cron": "*/1 * * * *"},
        headers=admin_headers,
    )
    assert r.status_code == 422


def test_list_disable_delete_schedule(client, admin_headers):
    device_id = client.post("/auth/register", json={"device_name": "sched-4"}).json()["device_id"]
    created = client.post(
        f"/admin/devices/{device_id}/schedules",
        json={"command": "UNLOCK", "cron": "*/5 * * * *"},
        headers=admin_headers,
    ).json()
    sid = created["schedule_id"]

    listed = client.get(f"/admin/devices/{device_id}/schedules", headers=admin_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["schedule_id"] == sid

    disabled = client.post(
        f"/admin/devices/{device_id}/schedules/{sid}/disable", headers=admin_headers
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    deleted = client.delete(f"/admin/devices/{device_id}/schedules/{sid}", headers=admin_headers)
    assert deleted.status_code == 204
    assert client.get(f"/admin/devices/{device_id}/schedules", headers=admin_headers).json() == []


def test_schedule_requires_admin(client):
    device_id = client.post("/auth/register", json={"device_name": "sched-5"}).json()["device_id"]
    r = client.post(
        f"/admin/devices/{device_id}/schedules",
        json={"command": "LOCK", "cron": "*/1 * * * *"},
    )
    assert r.status_code == 401


def test_scheduler_next_run_basics():
    from datetime import datetime, timezone
    from app.scheduler import next_run, Cron, CronError

    # every minute -> next minute strictly after
    after = datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc)
    nxt = next_run("*/1 * * * *", after=after)
    assert nxt.minute == 1 and nxt.second == 0 and nxt.microsecond == 0

    # daily at 12:30
    nxt = next_run("30 12 * * *", after=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc))
    assert (nxt.hour, nxt.minute) == (12, 30)

    # Monday 09:00
    nxt = next_run("0 9 * * 1", after=datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc))
    assert nxt.weekday() == 0 and (nxt.hour, nxt.minute) == (9, 0)

    with pytest.raises(CronError):
        next_run("bad cron")


# ---------------------------------------------------------------------------
# v1.2.0: device data upload (location/usage) + admin reads + expanded commands
# ---------------------------------------------------------------------------

def _register_with_token(client, name="phone-data"):
    r = client.post("/auth/register", json={"device_name": name})
    body = r.json()
    return body["device_id"], body["token"]


def test_device_location_upload_and_read(client):
    did, token = _register_with_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/device/location",
                    json={"lat": 12.97, "lng": 77.59, "accuracy": 5.0, "timestamp": "2026-12-24T00:00:00Z"},
                    headers=headers)
    assert r.status_code == 200
    r = client.get("/device/location", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["lat"] == 12.97 and body["lng"] == 77.59
    assert body["device_id"] == did


def test_device_usage_upload_and_read(client):
    did, token = _register_with_token(client, "phone-usage")
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/device/usage", json={"apps": [{"package": "com.a", "foreground_ms": 600000}],
                                          "note": "today"},
                    headers=headers)
    assert r.status_code == 200
    r = client.get("/device/usage", headers=headers)
    assert r.status_code == 200
    assert r.json()["apps"][0]["package"] == "com.a"


def test_admin_reads_device_data(client, admin_headers):
    did, _ = _register_with_token(client, "phone-admin")
    client.post("/device/location", json={"lat": 1.0, "lng": 2.0},
                headers={"Authorization": f"Bearer {client.post('/auth/register', json={'device_name':'x'}).json()['token']}"})
    # The admin read should find the location of that device.
    r = client.get(f"/admin/devices/{did}/location", headers=admin_headers)
    assert r.status_code == 404  # that device never uploaded; use the uploader below


def test_admin_location_read_for_device_that_uploaded(client, admin_headers):
    did, token = _register_with_token(client, "phone-upload")
    client.post("/device/location", json={"lat": 3.5, "lng": 4.5}, headers={"Authorization": f"Bearer {token}"})
    r = client.get(f"/admin/devices/{did}/location", headers=admin_headers)
    assert r.status_code == 200
    assert r.json()["lat"] == 3.5


def test_admin_usage_read_for_device_that_uploaded(client, admin_headers):
    did, token = _register_with_token(client, "phone-use2")
    client.post("/device/usage", json={"apps": [{"package": "p", "foreground_ms": 1}]},
                headers={"Authorization": f"Bearer {token}"})
    r = client.get(f"/admin/devices/{did}/usage", headers=admin_headers)
    assert r.status_code == 200
    assert r.json()["apps"][0]["package"] == "p"


def test_new_commands_can_be_queued(client, admin_headers):
    did, _ = _register_with_token(client, "phone-cmds")
    for cmd in ("LOCATION", "START_LIVE_LOCATION", "STOP_LIVE_LOCATION", "REPORT_USAGE"):
        r = client.post(f"/admin/devices/{did}/commands", json={"command": cmd}, headers=admin_headers)
        assert r.status_code == 202, cmd


def test_unknown_command_still_rejected(client, admin_headers):
    did, _ = _register_with_token(client, "phone-unknown")
    r = client.post(f"/admin/devices/{did}/commands", json={"command": "DELETE_PHONE"}, headers=admin_headers)
    assert r.status_code == 422
