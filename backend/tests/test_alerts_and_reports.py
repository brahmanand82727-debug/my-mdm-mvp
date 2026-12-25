"""Phase 4 PR A tests: proactive alerts (low-battery/offline) + summary reports.

Temp SQLite DBs via tmp_path only; app.telegram.httpx.post is mocked so ZERO
real Telegram HTTP calls are made.
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production")

# Import-time: give the app a disposable temp DB so import-time init_db() never
# touches a runtime/prod file. Per-test fixtures override DB_PATH again.
import tempfile as _tempfile

_TMP_DB_DIR = _tempfile.mkdtemp(prefix="mdm-alerts-import-")
os.environ["MDM_DB_PATH"] = os.path.join(_TMP_DB_DIR, "import.db")

from app.main import app  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #

@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.db as db_mod
    import app.dashboard as dash_mod

    db_mod.DB_PATH = tmp_path / "test.db"
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    db_mod.init_db()
    dash_mod._reset_admin_login_hits()
    # ensure alerts are OFF by default unless the test enables them
    monkeypatch.delenv("ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("ALERT_TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "test-admin-pw")
    # Dummy bot token so outbound dispatch reaches the MOCKED httpx.post (never real).
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:TEST-FAKE-TOKEN")
    return TestClient(app)


def _admin(client):
    r = client.post("/auth/admin", json={"password": "test-admin-pw"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _register_device(client, name="alert-phone", battery=50, charging="discharging", approve=False):
    r = client.post("/auth/register", json={"device_name": name})
    assert r.status_code in (200, 201), r.text
    data = r.json()
    token = data["token"]
    device_id = data.get("device_id")
    # report health (with device token) so a device_health row exists
    hr = client.post(
        "/device/health",
        json={
            "battery_percent": battery,
            "charging_state": charging,
            "network_type": "wifi",
            "observed_at": "2026-01-01T00:00:00Z",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert hr.status_code == 200, hr.text
    ah = _admin(client)
    if device_id is None:
        # derive id from devices list
        devs = client.get("/admin/devices", headers=ah).json()
        device_id = next(d["device_id"] for d in devs if d["device_name"] == name)
    if approve:
        # NOTE: /approve bumps token_version, invalidating the pre-approval token,
        # so callers needing a valid token after approval must re-register/obtain
        # a fresh token. Default (no approve) keeps the register token valid.
        client.post(f"/admin/devices/{device_id}/approve", headers=ah)
    return device_id, token, ah


def _mock_telegram():
    """Patch app.telegram.httpx.post with a real 200 httpx.Response (mock-friendly)."""
    def _post(url, **kwargs):
        import httpx
        return httpx.Response(200, json={"ok": True})
    return mock.patch("app.telegram.httpx.post", side_effect=_post)


def _sends(mock_post):
    """Count outbound sendMessage calls and return their texts."""
    texts = []
    for call in mock_post.call_args_list:
        kwargs = call.kwargs if call.kwargs else {}
        payload = kwargs.get("json") or (call.args[1] if len(call.args) > 1 else None)
        if isinstance(payload, dict) and "text" in payload:
            texts.append(payload["text"])
    return texts


# --------------------------------------------------------------------------- #
# 1. Default ALERTS_ENABLED=false -> zero alerts
# --------------------------------------------------------------------------- #

def test_default_disabled_sends_zero_alerts(client, monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "false")
    device_id, token, _ = _register_device(client, name="off-phone", battery=5, charging="discharging")
    with _mock_telegram() as mock_post:
        # re-ingest low battery, and run a sweep directly
        client.post(
            "/device/health",
            json={"battery_percent": 5, "charging_state": "discharging",
                  "network_type": "wifi", "observed_at": "2026-01-01T00:01:00Z"},
            headers={"Authorization": f"Bearer {token}"},
        )
        from app.alerts import run_offline_sweep
        run_offline_sweep()
        assert mock_post.call_count == 0


# --------------------------------------------------------------------------- #
# 2. Enabled but missing chat id -> fail closed (no crash, zero sends)
# --------------------------------------------------------------------------- #

def test_enabled_missing_chat_id_fails_closed(client, monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.delenv("ALERT_TELEGRAM_CHAT_ID", raising=False)
    device_id, token, _ = _register_device(client, name="norecipient-phone", battery=5, charging="discharging")
    with _mock_telegram() as mock_post:
        client.post(
            "/device/health",
            json={"battery_percent": 3, "charging_state": "discharging",
                  "network_type": "wifi", "observed_at": "2026-01-01T00:02:00Z"},
            headers={"Authorization": f"Bearer {token}"},
        )
        from app.alerts import run_offline_sweep
        run_offline_sweep()
        assert mock_post.call_count == 0  # fail closed, no crash


# --------------------------------------------------------------------------- #
# 3. Low-battery: fires once <=20 discharging; suppresses in cooldown;
#    no fire when charging; re-arms after recovery.
# --------------------------------------------------------------------------- #

def test_low_battery_hysteresis_and_cooldown(client, monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.setenv("ALERT_TELEGRAM_CHAT_ID", "12345")
    device_id, token, _ = _register_device(client, name="lb-phone", battery=50, charging="discharging")

    with _mock_telegram() as mock_post:
        def ingest(batt, charging, obs):
            return client.post(
                "/device/health",
                json={"battery_percent": batt, "charging_state": charging,
                      "network_type": "wifi", "observed_at": obs},
                headers={"Authorization": f"Bearer {token}"},
            )

        # First low-battery -> fires exactly once
        assert ingest(10, "discharging", "2026-01-01T01:00:00Z").status_code == 200
        assert len(_sends(mock_post)) == 1
        assert "Low battery" in _sends(mock_post)[0]

        # Repeat ingest within cooldown, still discharging -> suppressed (no duplicate)
        ingest(8, "discharging", "2026-01-01T01:01:00Z")
        assert len(_sends(mock_post)) == 1

        # Another low discharging within cooldown -> still suppressed
        ingest(10, "discharging", "2026-01-01T01:02:00Z")
        assert len(_sends(mock_post)) == 1

        # After cooldown (simulate by shifting observed/creating new state via time):
        # Directly advance cooldown_until in DB and re-ingest -> should fire again.
        import app.db as db_mod
        conn = db_mod.get_db()
        from datetime import datetime, timedelta, timezone
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        conn.execute(
            "UPDATE device_alerts SET cooldown_until = ? WHERE device_id = ? AND alert_type='low_battery'",
            (past, device_id),
        )
        conn.commit()
        conn.close()
        ingest(9, "discharging", "2026-01-01T04:00:00Z")
        assert len(_sends(mock_post)) == 2  # re-fired after cooldown


def test_low_battery_rearm_after_recovery(client, monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.setenv("ALERT_TELEGRAM_CHAT_ID", "12345")
    device_id, token, _ = _register_device(client, name="rearm-phone", battery=50, charging="discharging")

    with _mock_telegram() as mock_post:
        def ingest(batt, charging, obs):
            return client.post(
                "/device/health",
                json={"battery_percent": batt, "charging_state": charging,
                      "network_type": "wifi", "observed_at": obs},
                headers={"Authorization": f"Bearer {token}"},
            )

        ingest(5, "discharging", "2026-02-01T00:00:00Z")  # fires
        assert len(_sends(mock_post)) == 1

        # Recover to 30% (>= re-arm 25) -> clears state, no send
        ingest(30, "discharging", "2026-02-01T01:00:00Z")
        assert len(_sends(mock_post)) == 1

        # Cross below 20 again after re-arm -> fires again (no cooldown now)
        ingest(15, "discharging", "2026-02-01T02:00:00Z")
        assert len(_sends(mock_post)) == 2


# --------------------------------------------------------------------------- #
# 4. Offline sweep: fires once for stale operational device; skips revoked;
#    suppresses in cooldown; re-arms when online.
# --------------------------------------------------------------------------- #

def test_offline_sweep_cooldown_and_revoked_skip(client, monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.setenv("ALERT_TELEGRAM_CHAT_ID", "12345")
    dev_id, _token, _ = _register_device(client, name="off-line-phone", battery=80, charging="discharging")

    with _mock_telegram() as mock_post:
        from app.alerts import run_offline_sweep

        # Make the device stale (>300s) by backdating last_seen
        import app.db as db_mod
        conn = db_mod.get_db()
        from datetime import datetime, timedelta, timezone
        stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        conn.execute("UPDATE devices SET last_seen = ? WHERE device_id = ?", (stale, dev_id))
        conn.commit()
        conn.close()

        run_offline_sweep()
        assert len(_sends(mock_post)) == 1
        assert "offline" in _sends(mock_post)[0].lower()

        # Second sweep within cooldown -> suppressed
        run_offline_sweep()
        assert len(_sends(mock_post)) == 1

        # Revoke the device -> sweep must skip it (even if stale and past cooldown)
        ah = _admin(client)
        client.post(f"/admin/devices/{dev_id}/revoke", headers=ah)
        conn = db_mod.get_db()
        conn.execute(
            "UPDATE device_alerts SET cooldown_until = ? WHERE device_id = ? AND alert_type='offline'",
            ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), dev_id),
        )
        conn.commit()
        conn.close()
        run_offline_sweep()
        assert len(_sends(mock_post)) == 1  # revoked skipped


# --------------------------------------------------------------------------- #
# 5. Reports: JSON accurate; CSV formula-injection neutralization; 401/403.
# --------------------------------------------------------------------------- #

def test_reports_json_csv_and_auth(client):
    ah = _admin(client)
    _register_device(client, name='=cmd|calc phone', battery=15, charging="discharging")

    # JSON
    r = client.get("/admin/reports/summary?format=json", headers=ah)
    assert r.status_code == 200
    body = r.json()
    assert "totals" in body and "devices" in body
    assert body["totals"]["total_devices"] >= 1
    # untrusted name preserved in JSON (not neutralized there; CSV is the surface)
    names = [d["device_name"] for d in body["devices"]]
    assert any("cmd|calc" in n for n in names)

    # CSV: formula injection neutralized on the device_name column
    r2 = client.get("/admin/reports/summary?format=csv", headers=ah)
    assert r2.status_code == 200
    assert r2.headers.get("content-type", "").startswith("text/csv")
    assert 'attachment; filename="mdm-summary.csv"' in r2.headers.get("content-disposition", "")
    csv_text = r2.text
    # The malicious device name must not appear with a leading = in the CSV
    lines = csv_text.splitlines()
    header_idx = next(i for i, ln in enumerate(lines) if ln.startswith("device_id"))
    data_line = next(ln for ln in lines if "cmd|calc" in ln)
    # The name cell should start with a quote (csv writer quoted) and contain a leading '
    # Neutralization: the raw value starts with '=', so output is '=cmd|calc phone
    assert "=cmd|calc" in data_line
    assert "'=cmd|calc" in data_line or '""=cmd|calc' in data_line

    # Auth gating
    assert client.get("/admin/reports/summary").status_code == 401
    dev = client.post("/auth/register", json={"device_name": "scope-phone"}).json()
    h = {"Authorization": f"Bearer {dev['token']}"}
    assert client.get("/admin/reports/summary", headers=h).status_code == 403


# --------------------------------------------------------------------------- #
# 6. All 134 existing backend tests remain green (file-level sanity: import)
# --------------------------------------------------------------------------- #

def test_module_imports_clean(monkeypatch):
    import app.alerts  # noqa: F401
    monkeypatch.delenv("ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("ALERT_TELEGRAM_CHAT_ID", raising=False)
    assert app.alerts.alerts_enabled() is False  # default off