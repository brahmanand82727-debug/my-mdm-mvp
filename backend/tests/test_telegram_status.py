"""Phase 2A: Telegram /status displays device health telemetry."""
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
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST"
os.environ["ALLOWED_TELEGRAM_USER_IDS"] = "111,222"

import app.db as db_mod  # noqa: E402
import app.telegram as tg  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111,222")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("MDM_BASE_URL", "http://testserver")
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
    # Explicit webhook URL so legacy resolution selects "webhook" (not disabled)
    # while the poller stays off — matching how these tests dispatch updates.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/hook")
    db_mod.DB_PATH = tmp_path / "test.db"
    db_mod.init_db()
    with TestClient(app) as c:
        yield c


def _send(client, text, user_id=111, chat_id=100):
    return client.post(
        "/telegram/webhook",
        json={"update_id": 1, "message": {"chat": {"id": chat_id},
                                         "from": {"id": user_id}, "text": text}},
    )


class FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)
    def json(self):
        return self._payload
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture()
def replies(monkeypatch):
    sent: list[str] = []
    def fake_post(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            sent.append(json.get("text", ""))
            return FakeResp({"ok": True})
        return FakeResp({}, 200)
    monkeypatch.setattr("app.telegram.httpx.post", fake_post)
    return sent


def _register(client, name="phone-1"):
    return client.post("/auth/register", json={"device_name": name}).json()["device_id"]


def test_status_shows_health_telemetry(client, replies, monkeypatch):
    did = _register(client, "phone-health")
    health = {
        "device_id": did,
        "battery_percent": 78,
        "charging_state": "discharging",
        "network_type": "wifi",
        "android_version": "15",
        "sdk_int": 35,
        "observed_at": "2026-12-25T10:00:00+00:00",
        "received_at": "2026-12-25T10:00:01+00:00",
        "freshness_seconds": 5,
        "stale": False,
    }
    monkeypatch.setattr(tg, "_fetch_health", lambda _did: health)
    r = _send(client, f"/status {did}")
    assert r.status_code == 200
    text = "\n".join(replies)
    assert "Battery: 78%" in text
    assert "Charging: Discharging" in text
    assert "Network: Wifi" in text
    assert "Last Health Update:" in text
    assert "2026-12-25T10:00:00" in text


def test_status_missing_telemetry_is_distinct_from_offline(client, replies, monkeypatch):
    did = _register(client, "phone-none")
    monkeypatch.setattr(tg, "_fetch_health", lambda _did: None)
    _send(client, f"/status {did}")
    text = "\n".join(replies)
    assert "Health: unavailable" in text
    # Device online badge is based on last_seen (just registered -> online)
    assert "🟢" in text or "Online" in text


def test_health_lines_stale_note():
    lines = tg._health_lines({
        "battery_percent": 10, "charging_state": "charging",
        "network_type": "cellular", "observed_at": "2020-01-01T00:00:00+00:00",
        "stale": True,
    })
    text = "\n".join(lines)
    assert "Battery: 10%" in text
    assert "Charging: Charging" in text
    assert "Network: Cellular" in text
    assert "telemetry may be stale" in text


def test_health_lines_unknown_values():
    lines = tg._health_lines({
        "battery_percent": None, "charging_state": None,
        "network_type": None, "observed_at": None, "stale": False,
    })
    text = "\n".join(lines)
    assert "Battery: None%" in text
    assert "Charging: Unknown" in text
    assert "Network: Unknown" in text


def test_unauthorized_user_cannot_read_device_status(client, replies, monkeypatch):
    did = _register(client, "phone-auth")
    monkeypatch.setattr(tg, "_fetch_health", lambda _did: {"battery_percent": 1})
    r = _send(client, f"/status {did}", user_id=999)  # not allowlisted
    assert r.status_code == 200
    text = "\n".join(replies)
    assert "Not authorized" in text
    assert "Battery" not in text