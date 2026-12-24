"""Tests for the Telegram bot interface (allowlist + commands)."""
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
from app.main import app  # noqa: E402
from app.security import create_access_token  # noqa: E402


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
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111,222")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("MDM_BASE_URL", "http://testserver")
    # Disable the live poller in tests (fake token; we test dispatch via webhook).
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
    db_mod.DB_PATH = tmp_path / "test.db"
    db_mod.init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def admin_headers() -> dict:
    token = create_access_token(subject="admin", scope="admin", ttl_minutes=5)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def captured(monkeypatch):
    """Record the internal admin HTTP calls the bot makes."""
    calls: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers})
        # For sendMessage, return ok; for admin calls, queue/schedule success.
        if "/sendMessage" in url:
            return FakeResp({"ok": True})
        if "/commands" in url:
            return FakeResp({"command_id": "abc", "status": "queued", "command": json["command"]})
        if "/schedules" in url:
            return FakeResp({"schedule_id": "sch1", "next_run": "2030-01-01T00:00:00+00:00"})
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post)
    return calls


def _register(client, name="phone-1"):
    return client.post("/auth/register", json={"device_name": name}).json()["device_id"]


def _send(client, text, user_id=111, chat_id=100):
    return client.post(
        "/telegram/webhook",
        json={"update_id": 1, "message": {"chat": {"id": chat_id}, "from": {"id": user_id}, "text": text}},
    )


@pytest.fixture()
def replies(monkeypatch):
    """Record sendMessage text payloads and admin calls."""
    admin_calls: list[dict] = []
    sent: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            sent.append(json.get("text", ""))
            return FakeResp({"ok": True})
        admin_calls.append({"url": url, "json": json})
        if "/commands" in url:
            return FakeResp({"command_id": "abc", "status": "queued", "command": json["command"]})
        if "/schedules" in url:
            return FakeResp({"schedule_id": "sch1", "next_run": "2030-01-01T00:00:00+00:00"})
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post)
    return admin_calls, sent


def test_unauthorized_user_rejected(client, replies):
    admin_calls, sent = replies
    r = _send(client, "/devices", user_id=999)
    assert r.status_code == 200
    assert not any("/commands" in c["url"] or "/schedules" in c["url"] for c in admin_calls)
    assert any("Not authorized" in t for t in sent)


def test_webhook_requires_secret_when_configured(client, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cr3t")
    r = client.post("/telegram/webhook", json={"update_id": 1, "message": {"chat": {"id": 1}, "from": {"id": 111}, "text": "/devices"}},
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    assert r.status_code == 403


def test_devices_lists_registered(client, replies):
    admin_calls, sent = replies
    _register(client, "alpha")
    _register(client, "beta")
    r = _send(client, "/devices")
    assert r.status_code == 200
    assert any("alpha" in t and "beta" in t for t in sent)


def test_lock_all_queues_commands(client, replies):
    admin_calls, sent = replies
    _register(client, "phone-A")
    _register(client, "phone-B")
    r = _send(client, "/lock all")
    assert r.status_code == 200
    lock_calls = [c for c in admin_calls if "/commands" in c["url"] and c["json"]["command"] == "LOCK"]
    assert len(lock_calls) == 2


def test_schedule_creates_daily_lock(client, replies):
    admin_calls, sent = replies
    _register(client, "phone-S")
    r = _send(client, "/schedule MON 09:00")
    assert r.status_code == 200
    sched_calls = [c for c in admin_calls if "/schedules" in c["url"]]
    assert sched_calls, "expected a schedule creation call"
    assert sched_calls[0]["json"]["cron"] == "0 9 * * 1"
    assert any("Schedule created" in t for t in sent)


def test_clear_schedule_deletes_active_schedules(client, replies, admin_headers):
    admin_calls, sent = replies
    did = _register(client, "phone-C")
    # Seed an active schedule via the real admin endpoint
    r = client.post(f"/admin/devices/{did}/schedules", json={"command": "LOCK", "cron": "0 9 * * MON"}, headers=admin_headers)
    assert r.status_code == 201
    r = _send(client, "/clear_schedule phone-C")
    assert r.status_code == 200
    # Verify the schedule was actually removed from the DB
    remaining = client.get(f"/admin/devices/{did}/schedules", headers=admin_headers).json()
    assert remaining == []
    assert any("Cleared" in t for t in sent)


def test_unknown_command_replies(client, replies):
    admin_calls, sent = replies
    r = _send(client, "/frobnicate")
    assert r.status_code == 200
    assert not any("/commands" in c["url"] or "/schedules" in c["url"] for c in admin_calls)
    assert any("Unknown command" in t or "Not allowed" in t for t in sent)


# ---------------------------------------------------------------------------
# Long-polling (getUpdates) tests
# ---------------------------------------------------------------------------

def test_extract_update_parses_message():
    from app.telegram import _extract_update
    upd = {"update_id": 5, "message": {"chat": {"id": 777}, "from": {"id": 111}, "text": "/devices"}}
    assert _extract_update(upd) == (777, 111, "/devices")


def test_extract_update_ignores_non_message():
    from app.telegram import _extract_update
    assert _extract_update({"update_id": 1, "edited_message": {"text": "/devices"}}) is None
    assert _extract_update({"update_id": 2, "message": {"chat": {"id": 1}}}) is None  # no text


def test_use_polling_defaults_true_and_honours_false(monkeypatch):
    from app import telegram
    monkeypatch.delenv("TELEGRAM_USE_POLLING", raising=False)
    assert telegram._use_polling() is True
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
    assert telegram._use_polling() is False
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "0")
    assert telegram._use_polling() is False


def test_start_polling_noop_when_disabled(monkeypatch):
    from app import telegram
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "false")
    assert telegram.start_polling() is None
    telegram.stop_polling()


def test_start_polling_noop_without_token(monkeypatch):
    from app import telegram
    monkeypatch.setenv("TELEGRAM_USE_POLLING", "true")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert telegram.start_polling() is None


def test_polling_dispatches_allowed_message(monkeypatch):
    """One getUpdates batch -> allowed command dispatched via _handle_command."""
    import asyncio
    from app import telegram

    monkeypatch.setenv("TELEGRAM_USE_POLLING", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:TEST")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111")

    handled: list[tuple[int, str]] = []
    monkeypatch.setattr(telegram, "_handle_command",
                        lambda chat, text: handled.append((chat, text)))

    class Resp:
        status_code = 200
        def json(self): return {"result": [
            {"update_id": 10, "message": {"chat": {"id": 500}, "from": {"id": 111}, "text": "/devices"}},
            {"update_id": 11, "message": {"chat": {"id": 501}, "from": {"id": 999}, "text": "/devices"}},  # unauthorized
        ]}

    class FakeClient:
        def __init__(self): self.calls = 0
        async def get(self, url, params=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                return Resp()
            raise asyncio.CancelledError()  # stop after first batch

    async def main():
        client = FakeClient()
        task = asyncio.create_task(telegram._poll_updates(client))
        try:
            await asyncio.wait_for(task, timeout=3)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    asyncio.run(main())
    # Only the allowed user (111, chat 500) should be dispatched; offset advanced past 11.
    assert handled == [(500, "/devices")]
    assert telegram._offset >= 12
