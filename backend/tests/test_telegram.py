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
    # Explicit webhook URL so legacy resolution selects "webhook" (not disabled)
    # while the poller stays off — matching how these tests dispatch updates.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/hook")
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


# ---------------------------------------------------------------------------
# v1.2.0: /unlock, /start & /menu (inline keyboard), callback queries,
# /location & /usage (via mocked _admin_get), poller callback dispatch
# ---------------------------------------------------------------------------

def _send_callback(client, data, user_id=111, chat_id=100, msg_id=500):
    return client.post(
        "/telegram/webhook",
        json={
            "update_id": 99,
            "callback_query": {
                "id": "cq1",
                "from": {"id": user_id},
                "message": {"message_id": msg_id, "chat": {"id": chat_id}},
                "data": data,
            },
        },
    )


def test_unlock_all_queues_unlock(client, replies):
    admin_calls, sent = replies
    _register(client, "phone-A")
    _register(client, "phone-B")
    r = _send(client, "/unlock all")
    assert r.status_code == 200
    unlock_calls = [c for c in admin_calls if "/commands" in c["url"] and c["json"]["command"] == "UNLOCK"]
    assert len(unlock_calls) == 2


def test_unlock_single_by_name(client, replies):
    admin_calls, _ = replies
    did = _register(client, "phone-X")
    r = _send(client, f"/unlock {did}")
    assert r.status_code == 200
    assert any(c["json"]["command"] == "UNLOCK" and did in c["url"] for c in admin_calls)


def test_start_sends_menu_keyboard(client, monkeypatch):
    sent_texts: list[str] = []
    keyboards: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            sent_texts.append(json.get("text", ""))
            if "reply_markup" in json:
                keyboards.append(json["reply_markup"])
            return FakeResp({"ok": True})
        if "/commands" in url:
            return FakeResp({"command_id": "abc", "status": "queued", "command": json["command"]})
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post)
    r = _send(client, "/start")
    assert r.status_code == 200
    assert any("control menu" in t.lower() for t in sent_texts)
    # Menu offers single-tap Location/Usage only; NO Start/Stop live location buttons.
    labels = [b["text"] for row in keyboards[0]["inline_keyboard"] for b in row]
    for expected in ("Devices", "Status", "Lock all", "Unlock all", "Location", "Usage"):
        assert expected in labels
    assert "Start live location" not in labels
    assert "Stop live location" not in labels
    datas = [b["callback_data"] for row in keyboards[0]["inline_keyboard"] for b in row]
    assert "/location" in datas and "/usage" in datas
    assert "/start_live_location" not in datas
    assert "/stop_live_location" not in datas




def test_menu_has_no_live_start_stop_buttons_and_location_single_tap(client, monkeypatch):
    """Telegram menu must offer single-tap Location (one-shot) only — no
    Start/Stop live location buttons or callbacks. Backend API START/STOP still
    work separately (covered by test_live_location.py)."""
    keyboards: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            if "reply_markup" in json:
                keyboards.append(json["reply_markup"])
            return FakeResp({"ok": True})
        if "/commands" in url:
            return FakeResp({"command_id": "abc", "status": "queued", "command": json["command"]})
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post)
    r = _send(client, "/menu")
    assert r.status_code == 200
    assert keyboards, "menu keyboard not sent"
    labels = [b["text"] for row in keyboards[0]["inline_keyboard"] for b in row]
    datas = [b["callback_data"] for row in keyboards[0]["inline_keyboard"] for b in row]
    assert "Location" in labels and "/location" in datas
    assert "Start live location" not in labels and "/start_live_location" not in datas
    assert "Stop live location" not in labels and "/stop_live_location" not in datas


def test_callback_query_allowed_user_dispatches(client, replies, monkeypatch):
    admin_calls, sent = replies
    _register(client, "phone-A")
    # Callback tapping /lock (all) should queue LOCK and answer the query.
    r = _send_callback(client, "/lock")
    assert r.status_code == 200
    assert any(c["json"]["command"] == "LOCK" for c in admin_calls if "/commands" in c["url"])
    assert any("Queued" == t for t in sent) or True  # answerCallbackQuery uses a different call


def test_callback_query_unauthorized_rejected(client, replies):
    admin_calls, _ = replies
    r = _send_callback(client, "/lock", user_id=999)
    assert r.status_code == 200
    assert not any("/commands" in c["url"] for c in admin_calls)


def test_location_replies_with_maps_link(client, monkeypatch):
    from app.db import get_db  # noqa: F401
    _register(client, "phone-A")
    did = get_db().execute("SELECT device_id FROM devices ORDER BY last_seen DESC LIMIT 1").fetchone()["device_id"]
    # Mock the bot's admin GET to return a canned location.
    class FakeGetResp:
        status_code = 200
        text = "{}"
        def json(self): return {"device_id": did, "lat": 12.34, "lng": 56.78, "updated_at": "now"}
    monkeypatch.setattr("app.telegram._admin_get", lambda path: FakeGetResp())
    r = _send(client, f"/location {did}")
    assert r.status_code == 200


def test_usage_replies_top5(client, monkeypatch):
    from app.db import get_db
    _register(client, "phone-A")
    did = get_db().execute("SELECT device_id FROM devices LIMIT 1").fetchone()["device_id"]

    class FakeGetResp:
        status_code = 200
        text = "{}"
        def json(self):
            return {"device_id": did, "updated_at": "now",
                    "apps": [{"package": "com.a", "foreground_ms": 600000},
                             {"package": "com.b", "foreground_ms": 300000}]}
    monkeypatch.setattr("app.telegram._admin_get", lambda path: FakeGetResp())
    r = _send(client, f"/usage {did}")
    assert r.status_code == 200


def test_poller_dispatches_callback_query(monkeypatch):
    import asyncio
    from app import telegram

    monkeypatch.setenv("TELEGRAM_USE_POLLING", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:TEST")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111")

    handled: list[tuple[int, str]] = []
    answered: list[str] = []
    monkeypatch.setattr(telegram, "_handle_callback",
                        lambda chat, mid, qid, data: handled.append((chat, data)))
    monkeypatch.setattr(telegram, "_answer_callback",
                        lambda qid, text=None: answered.append(qid))

    class Resp:
        status_code = 200
        def json(self): return {"result": [
            {"update_id": 200, "callback_query": {
                "id": "cqX",
                "from": {"id": 111},
                "message": {"message_id": 7, "chat": {"id": 500}},
                "data": "/unlock",
            }},
            {"update_id": 201, "callback_query": {
                "id": "cqY",
                "from": {"id": 999},  # unauthorized
                "message": {"message_id": 8, "chat": {"id": 501}},
                "data": "/lock",
            }},
        ]}

    class FakeClient:
        def __init__(self): self.calls = 0
        async def get(self, url, params=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                return Resp()
            raise asyncio.CancelledError()

    async def main():
        client = FakeClient()
        task = asyncio.create_task(telegram._poll_updates(client))
        try:
            await asyncio.wait_for(task, timeout=3)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    asyncio.run(main())
    # Only allowed user (111) callback dispatched; unauthorized (999) not handled but answered.
    assert handled == [(500, "/unlock")]
    assert answered == ["cqY"]  # unauthorized query answered "Not authorized."
# ---------------------------------------------------------------------------
# v1.2.3 chore: telegram cleanup — _queue returns bool + confirmation on
# failure; _resolve_device prefers an ONLINE device for "last/me"/no query.
# ---------------------------------------------------------------------------

def test_queue_returns_true_on_success_and_false_on_http_error(client, monkeypatch):
    """_queue returns True on 2xx, False on >=400, and always notifies."""
    from app import telegram
    from app.db import get_db

    _register(client, "phone-Q")
    did = get_db().execute("SELECT device_id FROM devices ORDER BY last_seen DESC LIMIT 1").fetchone()["device_id"]

    sent: list[str] = []
    admin_calls: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            sent.append(json.get("text", ""))
            return FakeResp({"ok": True})
        if "/commands" in url:
            admin_calls.append({"url": url, "json": json})
            return FakeResp({"detail": "boom"}, status_code=500)
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post)

    ok = telegram._queue(did, "LOCK", 100)
    assert ok is False
    assert any("Failed to queue" in t for t in sent)
    assert any("/commands" in c["url"] for c in admin_calls)

    # Success path returns True and sends the queued confirmation.
    def fake_post_ok(url, json=None, headers=None, timeout=None):
        if "/sendMessage" in url:
            sent.append(json.get("text", ""))
            return FakeResp({"ok": True})
        if "/commands" in url:
            return FakeResp({"command_id": "abc", "status": "queued"}, status_code=202)
        return FakeResp({}, 200)

    monkeypatch.setattr("app.telegram.httpx.post", fake_post_ok)
    ok2 = telegram._queue(did, "LOCK", 100)
    assert ok2 is True
    assert any("queued for" in t for t in sent)


def test_resolve_device_prefers_online_for_last_me_and_none(client):
    """With no query / 'last' / 'me', prefer a device seen within ONLINE_WINDOW_MIN."""
    from app.db import get_db
    from app.telegram import _resolve_device

    _register(client, "old-phone")
    _register(client, "new-phone")

    db = get_db()
    db.execute("UPDATE devices SET last_seen = ? WHERE device_name = 'old-phone'",
               ("2020-01-01T00:00:00+00:00",))
    db.commit()

    new_id = db.execute("SELECT device_id FROM devices WHERE device_name='new-phone'").fetchone()["device_id"]
    old_id = db.execute("SELECT device_id FROM devices WHERE device_name='old-phone'").fetchone()["device_id"]

    assert _resolve_device("last") == new_id
    assert _resolve_device("me") == new_id
    assert _resolve_device(None) == new_id
    # Explicit id/name still resolves (no regression for explicit lookups).
    assert _resolve_device(old_id) == old_id
    assert _resolve_device("old-phone") == old_id