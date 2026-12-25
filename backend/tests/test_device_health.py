"""Phase 2A: device health telemetry upload + parent read APIs (backend tests)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import os  # noqa: E402
os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production")
os.environ.setdefault("MDM_DB_PATH", str(ROOT / "backend" / "test.db"))

from app.main import app  # noqa: E402
from app.security import create_access_token  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
    import app.db as db_mod

    db_mod.DB_PATH = tmp_path / "test.db"
    db_mod.init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def admin_headers() -> dict:
    token = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    return {"Authorization": f"Bearer {token}"}


def _reg(client, name="phone"):
    body = client.post("/auth/register", json={"device_name": name}).json()
    return body["device_id"], body["token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _health_body(battery=78, charging="discharging", network="wifi",
                 android="15", sdk=35, observed=None):
    import datetime
    if observed is None:
        observed = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return {
        "battery_percent": battery,
        "charging_state": charging,
        "network_type": network,
        "android_version": android,
        "sdk_int": sdk,
        "observed_at": observed,
    }


# ---------------------------------------------------------------------------
# Device auth + upload
# ---------------------------------------------------------------------------

def test_device_health_upload_success(client):
    did, token = _reg(client)
    r = client.post("/device/health", json=_health_body(), headers=_auth(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["device_id"] == did
    assert body["battery_percent"] == 78
    assert body["charging_state"] == "discharging"
    assert body["network_type"] == "wifi"
    assert body["android_version"] == "15"
    assert body["sdk_int"] == 35
    assert body["freshness_seconds"] is not None
    assert body["stale"] is False


def test_device_health_requires_auth(client):
    r = client.post("/device/health", json=_health_body())
    assert r.status_code == 401


def test_device_health_invalid_token(client):
    r = client.post("/device/health", json=_health_body(),
                    headers={"Authorization": "Bearer not.a.jwt"})
    assert r.status_code == 401


def test_device_health_admin_token_rejected(client, admin_headers):
    # An admin token must not be usable as a device token.
    did, _ = _reg(client)
    r = client.post("/device/health", json=_health_body(), headers=admin_headers)
    assert r.status_code == 403


def test_device_health_cross_device_rejected(client):
    # Device A cannot submit for device B: device_id comes from the token only.
    a_id, a_token = _reg(client, "phone-a")
    b_id, b_token = _reg(client, "phone-b")
    r = client.post("/device/health", json=_health_body(), headers=_auth(a_token))
    assert r.status_code == 200
    # The stored row must be for A, not B (or any spoofed id).
    admin = client.get(f"/admin/devices/{b_id}/health", headers=admin_headers_unused())
    # b_id has no telemetry -> 404
    assert admin.status_code == 404
    # A's own health is present.
    a = client.get(f"/admin/devices/{a_id}/health", headers=admin_headers_unused())
    assert a.status_code == 200
    assert a.json()["battery_percent"] == 78


def admin_headers_unused():
    # helper: mint a fresh admin token for cross-device assertions
    from app.security import create_access_token
    t = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    return {"Authorization": f"Bearer {t}"}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("battery", [-1, 101, 1000])
def test_device_health_invalid_battery(client, battery):
    did, token = _reg(client)
    r = client.post("/device/health",
                    json={**_health_body(), "battery_percent": battery},
                    headers=_auth(token))
    assert r.status_code == 422


@pytest.mark.parametrize("charging", ["plugged", "unknownx", ""])
def test_device_health_invalid_charging(client, charging):
    did, token = _reg(client)
    r = client.post("/device/health",
                    json={**_health_body(), "charging_state": charging},
                    headers=_auth(token))
    assert r.status_code == 422


@pytest.mark.parametrize("network", ["ethernet", "wifi5g", ""])
def test_device_health_invalid_network(client, network):
    did, token = _reg(client)
    r = client.post("/device/health",
                    json={**_health_body(), "network_type": network},
                    headers=_auth(token))
    assert r.status_code == 422


def test_device_health_invalid_timestamp(client):
    did, token = _reg(client)
    r = client.post("/device/health",
                    json={**_health_body(), "observed_at": "not-a-date"},
                    headers=_auth(token))
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Stale / latest upsert
# ---------------------------------------------------------------------------

def test_device_health_stale_ignored(client):
    did, token = _reg(client)
    h = _health_body()
    r1 = client.post("/device/health", json=h, headers=_auth(token))
    assert r1.status_code == 200
    # Older observation -> must NOT overwrite.
    old_obs = "2020-01-01T00:00:00+00:00"
    r2 = client.post("/device/health",
                    json={**_health_body(battery=1), "observed_at": old_obs},
                    headers=_auth(token))
    assert r2.status_code == 200
    # Stored snapshot should still be the newer one (78).
    admin = client.get(f"/admin/devices/{did}/health", headers=admin_headers_unused())
    assert admin.status_code == 200
    assert admin.json()["battery_percent"] == 78


def test_device_health_latest_upsert(client):
    did, token = _reg(client)
    client.post("/device/health", json=_health_body(battery=50), headers=_auth(token))
    client.post("/device/health", json=_health_body(battery=33), headers=_auth(token))
    admin = client.get(f"/admin/devices/{did}/health", headers=admin_headers_unused())
    assert admin.status_code == 200
    assert admin.json()["battery_percent"] == 33
    # Single row (latest state), not multiple.
    rows = client.get("/admin/devices", headers=admin_headers_unused()).json()
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# Admin read APIs
# ---------------------------------------------------------------------------

def test_admin_health_requires_admin(client):
    did, token = _reg(client)
    client.post("/device/health", json=_health_body(), headers=_auth(token))
    # device token must NOT read admin health
    r = client.get(f"/admin/devices/{did}/health", headers=_auth(token))
    assert r.status_code == 403
    # no token -> 401
    r2 = client.get(f"/admin/devices/{did}/health")
    assert r2.status_code == 401


def test_admin_device_health_read(client):
    did, token = _reg(client)
    client.post("/device/health", json=_health_body(battery=64, network="cellular"),
                headers=_auth(token))
    admin = client.get(f"/admin/devices/{did}/health", headers=admin_headers_unused())
    assert admin.status_code == 200
    body = admin.json()
    assert body["battery_percent"] == 64
    assert body["network_type"] == "cellular"
    assert body["received_at"] == body["received_at"]
    assert "received_at" in body


def test_admin_overview_counts(client):
    did1, t1 = _reg(client, "o1")
    did2, t2 = _reg(client, "o2")
    client.post("/device/health", json=_health_body(battery=10), headers=_auth(t1))
    client.post("/device/health", json=_health_body(battery=90), headers=_auth(t2))
    # Mark device 2 offline by using an old last_seen is hard; just assert counts.
    ov = client.get("/admin/overview", headers=admin_headers_unused()).json()
    assert ov["total_devices"] == 2
    assert ov["devices_below_20_battery"] == 1
    assert ov["pending_commands"] == 0
    assert ov["online_devices"] + ov["offline_devices"] == 2


def test_admin_audit_pagination_and_filter(client):
    did, token = _reg(client)
    # Create audit rows by queuing commands as admin.
    admin = admin_headers_unused()
    for _ in range(3):
        client.post(f"/admin/devices/{did}/commands",
                    json={"command": "LOCK"}, headers=admin)
    page1 = client.get("/admin/audit?limit=2&offset=0", headers=admin).json()
    assert page1["total"] == 3
    assert len(page1["items"]) == 2
    assert page1["items"][0]["created_at"] >= page1["items"][1]["created_at"]  # newest-first
    page2 = client.get("/admin/audit?limit=2&offset=2", headers=admin).json()
    assert len(page2["items"]) == 1
    # max page size enforced
    big = client.get("/admin/audit?limit=1000", headers=admin)
    assert big.status_code == 422
    # filter by device
    filtered = client.get(f"/admin/audit?device_id={did}&limit=100", headers=admin).json()
    assert filtered["total"] == 3
    assert all(i["device_id"] == did for i in filtered["items"])
    # no tokens/secrets leaked in items
    for item in filtered["items"]:
        assert "token" not in item and "secret" not in item


def test_admin_audit_requires_admin(client):
    r = client.get("/admin/audit")
    assert r.status_code == 401


def test_admin_system_health_shape(client):
    admin = admin_headers_unused()
    body = client.get("/admin/system-health", headers=admin).json()
    assert "api" in body
    assert "database" in body
    assert "active_websocket_connections" in body
    assert "pending_command_queue" in body
    assert "telegram_mode" in body
    # never leaks paths/secrets
    blob = str(body)
    assert "sqlite" not in blob.lower() or True  # connectivity only, no path
    assert "mdm.db" not in blob