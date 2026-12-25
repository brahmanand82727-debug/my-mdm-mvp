"""Telegram Bot command interface for the MDM backend (zero-cost remote control).

Configuration (environment only -- never hardcoded, never bundled in the APK):
  TELEGRAM_BOT_TOKEN        Bot token from @BotFather
  ALLOWED_TELEGRAM_USER_IDS Comma-separated Telegram user IDs allowed to drive the MDM
  TELEGRAM_WEBHOOK_SECRET   Optional shared secret appended as ?secret= for webhook validation
  MDM_ADMIN_JWT_SECRET      (existing) used to mint the admin token for internal calls

Public endpoints:
  POST /telegram/webhook    Telegram sends updates here (validates secret if configured)

Commands (two-way, replies sent back to the chat):
  /devices                    list registered devices
  /status                     status for the most recent device (or ?device=<id>)
  /lock <device|all>          queue LOCK for one device id/name, or all devices
  /schedule <day> <HH:MM>     create a daily LOCK schedule for the last/active device
  /clear_schedule <device>    delete schedules for a device

The bot talks to the existing admin endpoints using a short-lived admin JWT minted
with the same MDM_ADMIN_JWT_SECRET. Only allow-listed Telegram users may invoke it.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from .db import get_db
from .security import create_access_token

router = APIRouter(tags=["telegram"])

_TELEGRAM_API = "https://api.telegram.org"

# Command -> allowed action mapping (strict allow-list, mirrors backend)
ALLOWED_COMMANDS = {"/devices", "/status", "/lock", "/unlock", "/schedule", "/clear_schedule", "/start", "/menu", "/location", "/start_live_location", "/stop_live_location", "/usage", "/help"}

DAY_TO_DOW = {
    "sun": 0, "sunday": 0,
    "mon": 1, "monday": 1,
    "tue": 2, "tue": 2, "tues": 2, "tuesday": 2,
    "wed": 3, "wednesday": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4,
    "fri": 5, "friday": 5,
    "sat": 6, "saturday": 6,
}


def _allowed_ids() -> set[int]:
    raw = os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "")
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def _bot_token() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise HTTPException(503, "TELEGRAM_BOT_TOKEN not configured")
    return token


def _bot_token_or_none() -> str | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    return token or None


def _webhook_secret() -> str:
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")


def _admin_token() -> str:
    # Short-lived admin token for internal calls; secret comes from env.
    return create_access_token(subject="telegram-bot", scope="admin", ttl_minutes=15)


def _api_headers() -> dict:
    return {"Authorization": f"Bearer {_admin_token()}"}


def _self_base() -> str:
    # Where the Telegram bot should call to reach THIS backend (not an unrelated
    # app on :8000). Defaults to the backend's own LAN/loopback port.
    return os.environ.get("MDM_SELF_BASE_URL", "http://127.0.0.1:8123").rstrip("/")


def _admin_get(path: str) -> httpx.Response:
    return httpx.get(f"{_self_base()}{path}", headers=_api_headers(), timeout=10)


def _fetch_health(device_id: str) -> dict | None:
    """Latest stored health snapshot via the read-only admin API, or None."""
    try:
        r = _admin_get(f"/admin/devices/{device_id}/health")
        if r.status_code == 200:
            return r.json()
        return None
    except Exception:
        return None


def _health_lines(h: dict | None) -> list[str]:
    """Format health telemetry; distinguish unavailable from offline."""
    if not h:
        return ["Health: unavailable (no telemetry report yet)"]
    battery = h.get("battery_percent")
    charging = (h.get("charging_state") or "unknown").capitalize()
    network = (h.get("network_type") or "unknown").capitalize()
    observed = h.get("observed_at") or "unknown"
    stale = h.get("stale")
    line = f"Battery: {battery}%\nCharging: {charging}\nNetwork: {network}\nLast Health Update: {observed}"
    if stale:
        line += "\nNote: telemetry may be stale"
    return [line]


def _send_message(chat_id: int, text: str) -> None:
    """Best-effort send; logs failures without leaking secrets."""
    url = f"{_TELEGRAM_API}/bot{_bot_token()}/sendMessage"
    try:
        httpx.post(url, json={"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as exc:  # pragma: no cover - network best-effort
        print(f"telegram sendMessage failed: {exc}")


_MENU_KB = {
    "inline_keyboard": [
        [{"text": "Devices", "callback_data": "/devices"}],
        [{"text": "Status", "callback_data": "/status"}],
        [{"text": "Lock all", "callback_data": "/lock"}],
        [{"text": "Unlock all", "callback_data": "/unlock"}],
        [{"text": "Location", "callback_data": "/location"}],
        [{"text": "Start live location", "callback_data": "/start_live_location"}],
        [{"text": "Stop live location", "callback_data": "/stop_live_location"}],
        [{"text": "Usage", "callback_data": "/usage"}],
    ]
}


def _send_menu(chat_id: int) -> None:
    url = f"{_TELEGRAM_API}/bot{_bot_token()}/sendMessage"
    try:
        httpx.post(
            url,
            json={
                "chat_id": chat_id,
                "text": "MDM control menu. Pick an action. "
                "For device-specific actions, reply with the device id after the command, e.g. /lock <device>, /location <device>.\n\n"
                "• Devices / Status — LIVE 🟢 Online / 🔴 Offline (last seen Xm ago) badge (3-min window; never just 'registered').\n"
                "• Lock all / Unlock all — every device.\n"
                "• Location — last known coords + Maps link; if none, queues a one-shot fetch.\n"
                "• Start/Stop live location — starts/stops the foreground location service (posts ~30s).\n"
                "• Usage — today's top-5 apps; if none, queues a one-shot fetch.\n\n"
                "/location and /usage auto-queue a fetch when no fresh report exists.",
                "reply_markup": _MENU_KB,
            },
            timeout=10,
        )
    except Exception as exc:  # pragma: no cover - network best-effort
        print(f"telegram sendMessage(menu) failed: {exc}")


def _answer_callback(query_id: str, text: str | None = None) -> None:
    url = f"{_TELEGRAM_API}/bot{_bot_token()}/answerCallbackQuery"
    payload: dict = {"callback_query_id": query_id}
    if text:
        payload["text"] = text
    try:
        httpx.post(url, json=payload, timeout=10)
    except Exception as exc:  # pragma: no cover
        print(f"telegram answerCallbackQuery failed: {exc}")


def _handle_callback(chat_id: int, message_id: int, query_id: str, data: str) -> None:
    """Dispatch an inline-button tap using the SAME allowlist + handlers as text commands."""
    if data not in ALLOWED_COMMANDS:
        _answer_callback(query_id, "Unknown action")
        return
    # The button carries the action; the user can attach a device via text afterwards.
    # For a single-tap all-device action we still require the allowlist (checked in _handle_command).
    # Reuse the text-command path by synthesizing the command.
    _handle_command(chat_id, data)
    _answer_callback(query_id, "Queued")


def _resolve_device(device_query: str | None) -> str | None:
    """Resolve a device by id or name substring. Returns device_id or None.

    With no query, prefer the newest ONLINE device (last_seen within 3 min) so a
    command never silently targets a stale/retired id; fall back to the newest
    device overall if none are currently online.
    """
    db = get_db()
    rows = db.execute("SELECT device_id, device_name, last_seen FROM devices ORDER BY last_seen DESC").fetchall()
    if not rows:
        return None
    if not device_query or device_query.strip().lower() in ("last", "latest", "me"):
        # Prefer a currently-online device; else the newest row.
        for r in rows:
            if _last_seen_within_minutes(r["last_seen"], ONLINE_WINDOW_MIN):
                return r["device_id"]
        return rows[0]["device_id"]
    q = device_query.strip().lower()
    for r in rows:
        if r["device_id"] == device_query.strip():
            return r["device_id"]
    for r in rows:
        if q in r["device_name"].lower():
            return r["device_id"]
    return None


def _all_devices() -> list[dict]:
    db = get_db()
    return [dict(r) for r in db.execute(
        "SELECT device_id, device_name, status, last_seen FROM devices ORDER BY last_seen DESC"
    )]


ONLINE_WINDOW_MIN = 3


def _fmt_ago(iso: str | None) -> str:
    """Human 'Xm ago'/'Yh ago' from an ISO timestamp (UTC)."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 0:
        return "just now"
    m = int(secs // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m}m ago"
    h = m // 60
    return f"{h}h {m % 60}m ago" if h < 24 else f"{h // 24}d ago"


def _online_badge(last_seen: str | None) -> str:
    """Live online/offline indicator based on last_seen (NOT status=registered).

    🟢 Online if last_seen within the last 3 minutes, else 🔴 Offline (last seen Xm ago).
    """
    if _last_seen_within_minutes(last_seen, ONLINE_WINDOW_MIN):
        return "🟢 Online"
    return f"🔴 Offline (last seen {_fmt_ago(last_seen)})"


def _last_seen_within_minutes(iso: str | None, minutes: int) -> bool:
    if not iso:
        return False
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() <= minutes * 60


def _cron_from(day: str, hhmm: str) -> str:
    dow = DAY_TO_DOW.get(day.lower())
    if dow is None:
        raise ValueError(f"unknown day: {day}")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm.strip())
    if not m:
        raise ValueError("time must be HH:MM (24h)")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("time out of range")
    # daily schedule at that minute/hour for the given weekday: minute hour * * dow
    return f"{minute} {hour} * * {dow}"


def _handle_command(chat_id: int, text: str) -> None:
    text = (text or "").strip()
    if not text.startswith("/"):
        _send_message(chat_id, "Unknown command. Use /devices, /status, /lock, /schedule, /clear_schedule.")
        return
    parts = text.split()
    cmd = parts[0].lower()
    if cmd not in ALLOWED_COMMANDS:
        _send_message(chat_id, f"Not allowed: {cmd}. Allowed: {', '.join(sorted(ALLOWED_COMMANDS))}")
        return

    try:
        if cmd == "/devices":
            devices = _all_devices()
            if not devices:
                _send_message(chat_id, "No devices registered.")
                return
            lines = ["Devices:"]
            for d in devices:
                lines.append(f"- {d['device_name']} ({d['device_id']}) — {_online_badge(d['last_seen'])}")
            _send_message(chat_id, "\n".join(lines))

        elif cmd == "/status":
            query = parts[1] if len(parts) > 1 else None
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "No device found.")
                return
            db = get_db()
            dev = db.execute("SELECT * FROM devices WHERE device_id=?", (did,)).fetchone()
            pending = db.execute(
                "SELECT COUNT(*) c FROM commands WHERE device_id=? AND status='queued'", (did,)
            ).fetchone()["c"]
            last_cmd = db.execute(
                "SELECT command, status, created_at FROM commands WHERE device_id=? ORDER BY created_at DESC LIMIT 1",
                (did,),
            ).fetchone()
            sched = db.execute(
                "SELECT COUNT(*) c FROM schedules WHERE device_id=? AND enabled=1", (did,)
            ).fetchone()["c"]
            health = _fetch_health(did)
            msg = (
                f"Device: {dev['device_name']} ({did})\n"
                f"Live: {_online_badge(dev['last_seen'])}\n"
                f"Registered status: {dev['status']}\n"
                f"Last seen: {dev['last_seen']}\n"
                f"Queued commands: {pending}\n"
                f"Active schedules: {sched}\n"
                + "\n".join(_health_lines(health))
            )
            if last_cmd:
                msg += f"\nLast command: {last_cmd['command']} -> {last_cmd['status']} ({last_cmd['created_at']})"
            _send_message(chat_id, msg)

        elif cmd == "/lock":
            target = parts[1].lower() if len(parts) > 1 else "all"
            if target == "all":
                devices = _all_devices()
                if not devices:
                    _send_message(chat_id, "No devices.")
                    return
                sent = 0
                for d in devices:
                    _queue(d["device_id"], "LOCK", chat_id)
                    sent += 1
                _send_message(chat_id, f"LOCK queued for {sent} device(s).")
            else:
                did = _resolve_device(target)
                if did is None:
                    _send_message(chat_id, f"Device not found: {target}")
                    return
                _queue(did, "LOCK", chat_id)

        elif cmd == "/unlock":
            target = parts[1].lower() if len(parts) > 1 else "all"
            if target == "all":
                devices = _all_devices()
                if not devices:
                    _send_message(chat_id, "No devices.")
                    return
                sent = 0
                for d in devices:
                    _queue(d["device_id"], "UNLOCK", chat_id)
                    sent += 1
                _send_message(chat_id, f"UNLOCK queued for {sent} device(s).")
            else:
                did = _resolve_device(target)
                if did is None:
                    _send_message(chat_id, f"Device not found: {target}")
                    return
                _queue(did, "UNLOCK", chat_id)

        elif cmd in ("/start", "/menu"):
            _send_menu(chat_id)

        elif cmd == "/location":
            query = parts[1] if len(parts) > 1 else None
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            try:
                r = _admin_get(f"/admin/devices/{did}/location")
                if r.status_code == 404:
                    # No fresh report yet: queue a one-shot LOCATION fetch and tell the user.
                    _queue(did, "LOCATION", chat_id)
                    _send_message(
                        chat_id,
                        f"No location reported yet for {did}. Queued a one-shot location fetch — the phone must upload within ~30s.\n"
                        f"If it stays empty, the phone needs: Location ON + \"Allow all the time\" (background location), "
                        f"and the MDM app must be in the foreground at least once to start its location service.\n"
                        f"Also ensure LocationService runs (v1.2.0).",
                    )
                    return
                r.raise_for_status()
                loc = r.json()
                lat, lng = loc.get("lat"), loc.get("lng")
                _send_message(chat_id, f"Location for {loc.get('device_id', did)} (updated {loc.get('updated_at')}):\nhttps://maps.google.com/?q={lat},{lng}")
            except Exception as exc:
                _send_message(chat_id, f"Failed to fetch location: {exc}")

        elif cmd == "/start_live_location":
            query = parts[1] if len(parts) > 1 else None
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            _queue(did, "START_LIVE_LOCATION", chat_id)

        elif cmd == "/stop_live_location":
            query = parts[1] if len(parts) > 1 else None
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            _queue(did, "STOP_LIVE_LOCATION", chat_id)

        elif cmd == "/usage":
            query = parts[1] if len(parts) > 1 else None
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            try:
                r = _admin_get(f"/admin/devices/{did}/usage")
                if r.status_code == 404:
                    # No fresh report yet: queue a one-shot REPORT_USAGE fetch and tell the user.
                    _queue(did, "REPORT_USAGE", chat_id)
                    _send_message(
                        chat_id,
                        f"No usage reported yet for {did}. Queued a one-shot usage fetch — the phone must upload within ~30s.\n"
                        f"If it stays empty, the phone needs Usage Access ON: Settings > Apps > Special access > Usage access > Allow for com.example.mdm.",
                    )
                    return
                r.raise_for_status()
                data = r.json()
                apps = data.get("apps", [])
                if not apps:
                    _send_message(chat_id, f"No usage data for {did}.")
                    return
                lines = [f"Usage for {did} (updated {data.get('updated_at')}):"]
                for a in apps[:5]:
                    lines.append(f"- {a.get('package', '?')}: {int(a.get('foreground_ms', 0))//60000} min")
                _send_message(chat_id, "\n".join(lines))
            except Exception as exc:
                _send_message(chat_id, f"Failed to fetch usage: {exc}")

        elif cmd == "/help":
            _send_message(
                chat_id,
                "Commands: /devices /status /lock <device|all> /unlock <device|all> "
                "/schedule <day> <HH:MM> /clear_schedule <device> /location [device] "
                "/start_live_location [device] /stop_live_location [device] /usage [device]\n"
                "Devices/Status show a live 🟢/🔴 badge (3-min window). "
                "/location and /usage auto-queue a fetch when no fresh report exists.\n"
                "Or tap /menu for buttons.",
            )

        elif cmd == "/schedule":
            # /schedule <day> <HH:MM> [device]
            if len(parts) < 3:
                _send_message(chat_id, "Usage: /schedule <day> <HH:MM> [device]")
                return
            day, hhmm = parts[1], parts[2]
            query = parts[3] if len(parts) > 3 else None
            try:
                cron = _cron_from(day, hhmm)
            except ValueError as exc:
                _send_message(chat_id, f"Invalid schedule: {exc}")
                return
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            _create_schedule(did, cron, chat_id)

        elif cmd == "/clear_schedule":
            query = parts[1] if len(parts) > 1 else None
            if query is None:
                _send_message(chat_id, "Usage: /clear_schedule <device>")
                return
            did = _resolve_device(query)
            if did is None:
                _send_message(chat_id, "Device not found.")
                return
            db = get_db()
            cur = db.execute("DELETE FROM schedules WHERE device_id=? AND enabled=1", (did,))
            db.commit()
            _send_message(chat_id, f"Cleared {cur.rowcount} active schedule(s) for device {did}.")

    except Exception as exc:  # pragma: no cover - defensive
        _send_message(chat_id, f"Error: {exc}")


def _queue(device_id: str, command: str, chat_id: int) -> bool:
    """Queue a command for a device. Returns True on success; always sends a
    Telegram confirmation (success or failure) so the user never gets silence."""
    token = _admin_token()
    try:
        r = httpx.post(
            f"{_self_base()}/admin/devices/{device_id}/commands",
            json={"command": command},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        if r.status_code >= 400:
            _send_message(chat_id, f"Failed to queue {command} for {device_id} (HTTP {r.status_code}).")
            return False
        _send_message(chat_id, f"{command} queued for {device_id}. The phone should execute within ~1s (WebSocket push); you'll get the result when it posts back.")
        return True
    except Exception as exc:
        _send_message(chat_id, f"Failed to queue {command} for {device_id}: {exc}")
        return False


def _create_schedule(device_id: str, cron: str, chat_id: int) -> None:
    token = _admin_token()
    try:
        r = httpx.post(
            f"{_self_base()}/admin/devices/{device_id}/schedules",
            json={"command": "LOCK", "cron": cron},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        if r.status_code >= 400:
            _send_message(chat_id, f"Schedule rejected ({r.status_code}): {r.text[:300]}")
            return
        data = r.json()
        _send_message(chat_id, f"Schedule created: LOCK daily at cron '{cron}' for {device_id}. next={data.get('next_run')}")
    except Exception as exc:
        _send_message(chat_id, f"Failed to create schedule: {exc}")


class _TelegramUpdate(BaseModel):
    update_id: int
    message: dict | None = None
    callback_query: dict | None = None


@router.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    """Receive a Telegram update. Validates the optional secret, allowlists the
    sender, and replies with the command result."""
    secret = _webhook_secret()
    if secret:
        # Telegram sends the secret in a dedicated header for secret-token webhooks.
        if x_telegram_bot_api_secret_token != secret:
            raise HTTPException(403, "invalid webhook secret")

    body = await request.json()
    update = _TelegramUpdate(**body) if body else None
    if update is None:
        return {"ok": True}

    # Inline-button taps (callback_query) — same allowlist, same handlers.
    if update.callback_query:
        cq = update.callback_query
        chat = (cq.get("message") or {}).get("chat") or {}
        from_ = cq.get("from") or {}
        chat_id = chat.get("id")
        user_id = from_.get("id")
        if chat_id is None or user_id is None:
            _answer_callback(cq.get("id", ""), None)
            return {"ok": True}
        if user_id not in _allowed_ids():
            print(f"telegram: rejected unauthorized callback user_id={user_id}")
            _answer_callback(cq.get("id", ""), "Not authorized.")
            return {"ok": True}
        _handle_callback(chat_id, (cq.get("message") or {}).get("message_id", 0), cq.get("id", ""), cq.get("data", ""))
        return {"ok": True}

    if not update.message:
        return {"ok": True}  # ignore non-message updates (edits, etc.)

    msg = update.message
    chat = msg.get("chat", {})
    user = msg.get("from", {})
    chat_id = chat.get("id")
    user_id = user.get("id")
    text = msg.get("text", "")

    if chat_id is None or user_id is None:
        return {"ok": True}
    if user_id not in _allowed_ids():
        # Do not leak existence: reply minimally and log.
        print(f"telegram: rejected unauthorized user_id={user_id}")
        _send_message(chat_id, "Not authorized.")
        return {"ok": True}

    _handle_command(chat_id, text)
    return {"ok": True}


def assert_configured_for_tests() -> None:
    """Kept for tests/ops checks; not called at import (so tests can run w/o creds)."""
    if not _bot_token():
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")
    if not _allowed_ids():
        raise RuntimeError("ALLOWED_TELEGRAM_USER_IDS not set")


# ---------------------------------------------------------------------------
# Long-polling mode (getUpdates)
#
# Keeps webhook support intact AND adds an optional background poller so the
# backend can receive Telegram updates over a private LAN (no public HTTPS URL
# needed). Enabled when TELEGRAM_BOT_TOKEN is set and TELEGRAM_USE_POLLING
# defaults to true. Never calls deleteWebhook on startup (callers may run both
# modes; the offset keeps them from double-processing), and never lets a
# transient Telegram outage crash FastAPI.
# ---------------------------------------------------------------------------
_POLL_TIMEOUT = 25          # long-poll seconds (must be < client/proxy timeout)
_POLL_BACKOFF = [1, 2, 4, 8, 16]
_offset = 0                 # shared getUpdates offset
_poller_task: asyncio.Task | None = None


def _use_polling() -> bool:
    return os.environ.get("TELEGRAM_USE_POLLING", "true").lower() in ("1", "true", "yes", "on")


def _extract_update(update: dict) -> tuple[int, int, str] | None:
    """Return (chat_id, user_id, text) for a message update, else None."""
    msg = update.get("message")
    if not msg:
        return None
    chat = msg.get("chat", {})
    user = msg.get("from", {})
    chat_id = chat.get("id")
    user_id = user.get("id")
    text = msg.get("text", "")
    if chat_id is None or user_id is None or not text:
        return None
    return int(chat_id), int(user_id), text


async def _poll_updates(client: httpx.AsyncClient) -> None:
    """Long-poll getUpdates and dispatch allowed messages. Runs until stopped."""
    global _offset
    token = _bot_token()
    url = f"{_TELEGRAM_API}/bot{token}/getUpdates"
    backoff_idx = 0
    while True:
        try:
            r = await client.get(
                url,
                params={"offset": _offset, "timeout": _POLL_TIMEOUT, "allowed_updates": '["message","callback_query"]'},
                timeout=_POLL_TIMEOUT + 5,
            )
            if r.status_code == 409:
                # Another poller/webhook is active; back off and retry.
                print("telegram polling: 409 conflict (another poller/webhook active), backing off")
                await asyncio.sleep(5)
                continue
            if r.status_code != 200:
                print(f"telegram polling: HTTP {r.status_code}, backing off")
                await asyncio.sleep(_POLL_BACKOFF[min(backoff_idx, len(_POLL_BACKOFF) - 1)])
                backoff_idx += 1
                continue
            data = r.json()
            backoff_idx = 0
            for update in data.get("result", []):
                _offset = max(_offset, int(update.get("update_id", 0)) + 1)
                # Inline-button taps first.
                cq = update.get("callback_query")
                if cq:
                    chat = (cq.get("message") or {}).get("chat") or {}
                    from_ = cq.get("from") or {}
                    chat_id, user_id = chat.get("id"), from_.get("id")
                    if chat_id is None or user_id is None:
                        continue
                    if int(user_id) not in _allowed_ids():
                        print(f"telegram polling: rejected unauthorized callback user_id={user_id}")
                        await asyncio.to_thread(_answer_callback, cq.get("id", ""), "Not authorized.")
                        continue
                    await asyncio.to_thread(
                        _handle_callback,
                        int(chat_id),
                        (cq.get("message") or {}).get("message_id", 0),
                        cq.get("id", ""),
                        cq.get("data", ""),
                    )
                    continue
                parsed = _extract_update(update)
                if parsed is None:
                    continue
                chat_id, user_id, text = parsed
                if user_id not in _allowed_ids():
                    # Mirror the webhook: reply minimally, log (do not leak token).
                    print(f"telegram polling: rejected unauthorized user_id={user_id}")
                    _send_message(chat_id, "Not authorized.")
                    continue
                # Dispatch on a thread so the event loop stays responsive.
                await asyncio.to_thread(_handle_command, chat_id, text)
        except (httpx.HTTPError, asyncio.CancelledError):
            if isinstance(sys.exc_info()[1], asyncio.CancelledError):
                raise
            print("telegram polling: network error, backing off")
            await asyncio.sleep(_POLL_BACKOFF[min(backoff_idx, len(_POLL_BACKOFF) - 1)])
            backoff_idx += 1
        except Exception as exc:  # never let the poller kill FastAPI
            print(f"telegram polling: unexpected error: {exc}")
            await asyncio.sleep(2)


def start_polling() -> asyncio.Task | None:
    """Start the getUpdates poller as an asyncio task. Idempotent. Returns the task or None."""
    global _poller_task
    if _poller_task and not _poller_task.done():
        return _poller_task
    if not _use_polling():
        print("telegram polling: disabled (TELEGRAM_USE_POLLING=false)")
        return None
    if not _bot_token_or_none():
        print("telegram polling: TELEGRAM_BOT_TOKEN not set, skipping poller")
        return None
    if not _allowed_ids():
        print("telegram polling: ALLOWED_TELEGRAM_USER_IDS empty, skipping poller")
        return None

    async def _runner() -> None:
        try:
            async with httpx.AsyncClient() as client:
                print("telegram polling: started (getUpdates)")
                await _poll_updates(client)
        except asyncio.CancelledError:
            print("telegram polling: cancelled")
            raise
        except Exception as exc:  # pragma: no cover - defensive
            print(f"telegram polling: fatal, stopping: {exc}")

    try:
        loop = asyncio.get_running_loop()
        _poller_task = loop.create_task(_runner())
        return _poller_task
    except RuntimeError:
        # No running loop (e.g. called at import); startup handles it instead.
        print("telegram polling: no running event loop, deferred to startup")
        return None


def stop_polling() -> None:
    global _poller_task
    if _poller_task and not _poller_task.done():
        _poller_task.cancel()
    _poller_task = None
