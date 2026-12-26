"""Live-location interval (5/10/20/30/60) + auto-Telegram-while-active + stop.

Covers: START_LIVE_LOCATION with interval_sec stored/forwarded, invalid intervals
rejected, live_location_active toggling, latest-location exposure, and STOP
clearing live state. Runtime DB is isolated per-test (tmp_path).
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

import pytest
from fastapi.testclient import TestClient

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


def _register(client, name="phone-live"):
    r = client.post("/auth/register", json={"device_name": name})
    assert r.status_code == 200, r.text
    return r.json()["device_id"], r.json()["token"]


def _admin_device(client, admin_headers, did):
    r = client.get("/admin/devices", headers=admin_headers)
    for d in r.json():
        if d["device_id"] == did:
            return d
    raise AssertionError("device not in /admin/devices")


def test_start_live_location_with_interval_sets_active(client, admin_headers):
    did, _ = _register(client)
    r = client.post(f"/admin/devices/{did}/commands",
                    json={"command": "START_LIVE_LOCATION", "params": {"interval_sec": 20}},
                    headers=admin_headers)
    assert r.status_code == 202, r.text
    # Admin view reports live_location_active true.
    d = _admin_device(client, admin_headers, did)
    assert d["live_location_active"] is True


def test_start_live_location_forwards_interval_via_device_token(client, admin_headers):
    did, token = _register(client)
    r = client.post(f"/admin/devices/{did}/commands",
                    json={"command": "START_LIVE_LOCATION", "params": {"interval_sec": 30}},
                    headers=admin_headers)
    assert r.status_code == 202, r.text
    pend = client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).json()
    start = next(c for c in pend if c["command"] == "START_LIVE_LOCATION")
    assert start["params"]["interval_sec"] == 30


def test_invalid_location_interval_rejected(client, admin_headers):
    did, _ = _register(client)
    for bad in (7, 4, 120, "abc"):
        r = client.post(f"/admin/devices/{did}/commands",
                        json={"command": "START_LIVE_LOCATION", "params": {"interval_sec": bad}},
                        headers=admin_headers)
        assert r.status_code == 422, (bad, r.status_code, r.text)


def test_start_live_location_admin_endpoint_uses_interval(client, admin_headers):
    did, _ = _register(client)
    r = client.post(f"/admin/devices/{did}/start-live-location",
                    json={"interval_sec": 60}, headers=admin_headers)
    assert r.status_code == 202, r.text
    # verify via live-location status instead (avoid extra register)
    st = client.get(f"/admin/devices/{did}/live-location", headers=admin_headers).json()
    assert st["live_location_active"] is True


def test_stop_live_location_clears_state_and_queues(client, admin_headers):
    did, token = _register(client)
    client.post(f"/admin/devices/{did}/commands",
                json={"command": "START_LIVE_LOCATION", "params": {"interval_sec": 10}},
                headers=admin_headers)
    assert _admin_device(client, admin_headers, did)["live_location_active"] is True

    r = client.post(f"/admin/devices/{did}/stop-live-location", headers=admin_headers)
    assert r.status_code == 202, r.text
    assert _admin_device(client, admin_headers, did)["live_location_active"] is False

    pend = client.get("/device/commands", headers={"Authorization": f"Bearer {token}"}).json()
    stop = next(c for c in pend if c["command"] == "STOP_LIVE_LOCATION")
    assert stop.get("params") is None


def test_location_upload_while_active_is_ok_and_exposes_latest(client, admin_headers):
    did, token = _register(client)
    client.post(f"/admin/devices/{did}/commands",
                json={"command": "START_LIVE_LOCATION", "params": {"interval_sec": 5}},
                headers=admin_headers)
    r = client.post("/device/location",
                    json={"lat": 28.6139, "lng": 77.2090, "accuracy": 5.0,
                          "timestamp": "2026-12-26T12:00:00Z"},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text

    loc = client.get(f"/admin/devices/{did}/location", headers=admin_headers).json()
    assert loc["lat"] == 28.6139 and loc["lng"] == 77.2090
    st = client.get(f"/admin/devices/{did}/live-location", headers=admin_headers).json()
    assert st["live_location_active"] is True
    assert st["latest_location"]["lat"] == 28.6139


def test_location_upload_inactive_does_not_error(client, admin_headers):
    did, token = _register(client)
    r = client.post("/device/location",
                    json={"lat": 1.0, "lng": 2.0},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    st = client.get(f"/admin/devices/{did}/live-location", headers=admin_headers).json()
    assert st["live_location_active"] is False


def test_dashboard_has_live_location_controls(client, admin_headers):
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text()
    for needle in ("Start Live", "Stop Live", "Location", "Usage", "interval_sec",
                   "maps.google.com", "live_location_active", "LIVE"):
        assert needle in js, f"dashboard missing: {needle}"
    # New admin endpoints reachable.
    did, _ = _register(client)
    assert client.post(f"/admin/devices/{did}/start-live-location",
                      json={"interval_sec": 20}, headers=admin_headers).status_code == 202
    assert client.post(f"/admin/devices/{did}/stop-live-location",
                      headers=admin_headers).status_code == 202
    assert client.get(f"/admin/devices/{did}/live-location",
                     headers=admin_headers).status_code == 200


def test_dashboard_ui_polish_tokens():
    css = (ROOT / "backend" / "static" / "dashboard" / "styles.css").read_text()
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text()
    # Wider layout + grouped action rows + dark dropdown + readable live column.
    for needle in ("max-width: 1400px", "actions-grid", "actions-row", "gap: 8px",
                   "btn-success", "btn-stop", "btn-info", "select.sel", "#1e293b",
                   "badge.live", "badge.idle", "map-link", "Open Map"):
        assert needle in css or needle in js, f"UI polish missing: {needle}"
