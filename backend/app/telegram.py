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
import concurrent.futures
import os
import re
import sys
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from .db import get_db
from .security import create_access_token
from . import telegram_transport as _tt
from . import update_dedup as _dedup

router = APIRouter(tags=["telegram"])

_rt = _tt.runtime()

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


_OUTBOUND_MAX_ATTEMPTS = 3
_OUTBOUND_TOTAL_CAP_SECONDS = 30.0  # hard cap per logical send across attempts
_OUTBOUND_RETRY_AFTER_CAP = 30      # cap for Telegram 429 retry_after honoring


def _sanitize_outbound_err(exc: BaseException) -> str:
    # Never include token/chat/payload; exception repr may contain URL with token
    # in httpx, so collapse to a stable category only.
    name = type(exc).__name__
    if name in ("ConnectError", "ConnectTimeout", "NewConnectionError"):
        return "connect_failure"
    if name in ("ReadTimeout", "WriteTimeout", "PoolTimeout"):
        return "read_timeout_ambiguous"
    if name == "TimeoutException":
        return "timeout_ambiguous"
    return "request_error"


def _is_permanent_status(status: int) -> bool:
    return status in (400, 401, 403, 404)


def _is_transient_status(status: int) -> bool:
    return 500 <= status < 600 or status == 429


def _sanitize_outbound_err(exc: BaseException) -> str:
    # Never include token/chat/payload; httpx exception repr may embed the URL
    # (with token). Collapse to a stable category only.
    name = type(exc).__name__
    if name in ("ConnectError", "ConnectTimeout", "NewConnectionError"):
        return "connect_failure"
    if name in ("ReadTimeout", "WriteTimeout", "PoolTimeout"):
        return "read_timeout_ambiguous"
    if name == "TimeoutException":
        return "timeout_ambiguous"
    return "request_error"


async def _post_with_retry(method: str, payload: dict) -> None:
    """Bounded retry for one outbound call.

    - Retry only: connection failures (delivery not known to have occurred),
      HTTP 5xx, and HTTP 429 (honoring retry_after, capped).
    - NO retry: permanent 400/401/403/404.
    - NO retry on ambiguous read timeout AFTER the request may have been sent
      (could duplicate parent notifications) -> counted as ambiguous.
    - Total duration capped; attempts max 3.

    The actual HTTP call is dispatched in a worker thread so the event loop and
    webhook response path never block; the sync httpx.post is mock-friendly for
    tests (they monkeypatch app.telegram.httpx.post).
    """
    url = f"{_TELEGRAM_API}/bot{_bot_token()}/{method}"
    deadline = time.monotonic() + _OUTBOUND_TOTAL_CAP_SECONDS
    attempt = 0
    last_err = None
    while attempt < _OUTBOUND_MAX_ATTEMPTS:
        attempt += 1
        try:
            r = await asyncio.to_thread(
                httpx.post, url, json=payload, timeout=10
            )
            status = getattr(r, "status_code", None)
            if status == 200:
                _rt.outbound_sent()
                return
            if _is_permanent_status(status):
                # Permanent: no retry. Count as failed (not ambiguous).
                _rt.outbound_failed(f"http_{status}")
                return
            if _is_transient_status(status):
                # 5xx/429: Telegram did not accept -> retryable.
                if time.monotonic() + 1 > deadline:
                    _rt.outbound_failed("total_cap_exceeded")
                    return
                retry_after = None
                if status == 429:
                    ra = r.headers.get("retry_after") if hasattr(r, "headers") else None
                    try:
                        retry_after = float(ra) if ra is not None else None
                    except (TypeError, ValueError):
                        retry_after = None
                if retry_after is not None:
                    if retry_after > _OUTBOUND_RETRY_AFTER_CAP:
                        # Defer rather than retry prematurely; report failure.
                        _rt.outbound_failed("retry_after_exceeds_cap")
                        return
                    wait = min(retry_after, max(0.0, deadline - time.monotonic()))
                else:
                    wait = _rt.backoff_delay(attempt, base=1.0, cap=8.0)
                await asyncio.sleep(wait)
                continue
            # Other non-200: treat as failed, no retry.
            _rt.outbound_failed(f"http_{status}")
            return
        except httpx.ConnectError as exc:
            # Connection failure: delivery known NOT to have occurred -> safe retry.
            last_err = _sanitize_outbound_err(exc)
            if time.monotonic() + 1 > deadline or attempt >= _OUTBOUND_MAX_ATTEMPTS:
                _rt.outbound_failed(last_err)
                return
            await asyncio.sleep(_rt.backoff_delay(attempt, base=1.0, cap=8.0))
            continue
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout,
                httpx.TimeoutException) as exc:
            # Ambiguous: the request MAY have reached Telegram. Do NOT blind retry.
            _rt.outbound_ambiguous(_sanitize_outbound_err(exc))
            return
        except httpx.HTTPError as exc:
            _rt.outbound_failed(_sanitize_outbound_err(exc))
            return
        except Exception as exc:  # pragma: no cover - defensive
            _rt.outbound_failed(type(exc).__name__)
            return
    _rt.outbound_failed("max_attempts")


async def _send_message_async(chat_id: int, text: str) -> None:
    """Async send with bounded retries; awaited by the webhook/poller so the
    response path is not blocked by sleeps (uses asyncio.sleep, not thread sleep).
    """
    await _post_with_retry("sendMessage", {"chat_id": chat_id, "text": text})


def _send_message(chat_id: int, text: str) -> None:
    """Best-effort send with bounded retries (contract unchanged: sync, None).

    If called from a thread without a running loop, executes the bounded retry
    in that thread (bounded by total cap). Callers inside the event loop should
    use _send_message_async so the loop is not blocked; the webhook/poller await
    that path.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(_post_with_retry("sendMessage", {"chat_id": chat_id, "text": text}))
        return
    # Running loop but sync caller (e.g. thread): run in a dedicated loop thread
    # to avoid blocking this thread on the loop; bounded by the retry total cap.
    import concurrent.futures

    def _run() -> None:
        asyncio.run(_post_with_retry("sendMessage", {"chat_id": chat_id, "text": text}))

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(_run).result(timeout=_OUTBOUND_TOTAL_CAP_SECONDS + 5)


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


async def _send_menu_async(chat_id: int) -> None:
    await _post_with_retry(
        "sendMessage",
        {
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
    )


def _send_menu(chat_id: int) -> None:
    """Sync menu send; runs bounded retry (see _send_message)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(_send_menu_async(chat_id))
        return
    import concurrent.futures

    def _run() -> None:
        asyncio.run(_send_menu_async(chat_id))

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(_run).result(timeout=_OUTBOUND_TOTAL_CAP_SECONDS + 5)


async def _answer_callback_async(query_id: str, text: str | None = None) -> None:
    payload: dict = {"callback_query_id": query_id}
    if text:
        payload["text"] = text
    await _post_with_retry("answerCallbackQuery", payload)


def _answer_callback(query_id: str, text: str | None = None) -> None:
    """Sync callback ack; runs bounded retry (see _answer_callback_async)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(_answer_callback_async(query_id, text))
        return
    import concurrent.futures

    def _run() -> None:
        asyncio.run(_answer_callback_async(query_id, text))

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(_run).result(timeout=_OUTBOUND_TOTAL_CAP_SECONDS + 5)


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


def _operational_devices(include_pending: bool = False) -> list[dict]:
    """All devices eligible for commands: never revoked; pending only when
    enrollment approval is NOT required (otherwise pending are unresolved)."""
    db = get_db()
    rows = [dict(r) for r in db.execute(
        "SELECT device_id, device_name, status, last_seen FROM devices ORDER BY last_seen DESC"
    )]
    approval_required = os.environ.get("MDM_REQUIRE_ENROLLMENT_APPROVAL", "false").strip().lower() in (
        "1", "true", "yes",
    )
    out = []
    for r in rows:
        if r["status"] == "revoked":
            continue
        if r["status"] == "pending" and approval_required:
            continue
        out.append(r)
    return out


def _resolve_device(device_query: str | None) -> str | None:
    """Resolve a device by id or name substring. Returns device_id or None.

    With no query, prefer the newest ONLINE operational device (last_seen within
    3 min) so a command never silently targets a stale/retired id; fall back to
    the newest operational device if none are currently online. Revoked devices
    (and pending when approval is required) are never resolved.
    """
    rows = _operational_devices()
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
    return _operational_devices()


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

    # Mutual exclusion: only one local transport processes updates.
    mode = _transport_mode()
    if mode == "polling":
        # Polling owns updates; reject webhook cleanly without processing.
        _rt.note_transport_error("webhook_rejected_polling_mode")
        raise HTTPException(409, "updates are handled via polling; webhook disabled")
    if mode == "disabled":
        # No transport processes updates. Fail closed.
        _rt.note_transport_error("webhook_rejected_disabled_mode")
        raise HTTPException(503, "telegram transport disabled")

    body = await request.json()
    update = _TelegramUpdate(**body) if body else None
    if update is None:
        return {"ok": True}

    # Durable dedup claim BEFORE any side effect. Duplicate processed updates
    # must never re-execute; concurrent duplicates must not run simultaneously.
    # Unresolved failures are not silently re-executed (mark_failed, no retry).
    conn = None
    claimed_update_id = None
    if update.update_id is not None:
        verdict, conn = _dedup_claim(int(update.update_id))
        if verdict == "processed":
            return {"ok": True}  # already completed; ack and skip
        if verdict in ("processing", "failed", "duplicate", "error"):
            # In-progress/duplicate/failed: do not execute concurrently or again.
            if verdict == "failed":
                _rt.note_transport_error("duplicate_failed_update_skipped")
            return {"ok": True}
        if verdict == "claimed":
            claimed_update_id = int(update.update_id)
            _rt.note_update()

    # Inline-button taps (callback_query) — same allowlist, same handlers.
    async def _dispatch() -> dict:
        if update.callback_query:
            cq = update.callback_query
            chat = (cq.get("message") or {}).get("chat") or {}
            from_ = cq.get("from") or {}
            chat_id = chat.get("id")
            user_id = from_.get("id")
            if chat_id is None or user_id is None:
                # Best-effort ack (bounded); response path is not blocked long.
                await _answer_callback_async(cq.get("id", ""), None)
                return {"ok": True}
            if user_id not in _allowed_ids():
                print(f"telegram: rejected unauthorized callback user_id={user_id}")
                await _answer_callback_async(cq.get("id", ""), "Not authorized.")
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
            # Await async send (bounded retry; asyncio.sleep, not thread sleep).
            await _send_message_async(chat_id, "Not authorized.")
            return {"ok": True}

        _handle_command(chat_id, text)
        return {"ok": True}

    try:
        result = await _dispatch()
    except Exception as exc:
        # Only a sanitized, non-sensitive error is persisted to the ledger.
        if claimed_update_id is not None and conn is not None:
            _mark_failed(claimed_update_id, conn, type(exc).__name__)
        _rt.note_transport_error("webhook_handler_error")
        raise
    finally:
        # If we claimed this update and it completed without exception, mark it
        # processed so duplicates are suppressed. (On exception we mark failed.)
        if claimed_update_id is not None and conn is not None:
            try:
                # Determine state: if a failure path already set 'failed', leave it.
                row = conn.execute(
                    "SELECT state FROM telegram_updates WHERE update_id=?",
                    (claimed_update_id,),
                ).fetchone()
                if row and row[0] in ("processing", "received"):
                    _dedup.mark_processed(conn, claimed_update_id)
                    conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
    return result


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


def _transport_mode() -> str:
    """Configured transport mode from the authoritative resolver (fail-closed)."""
    _rt.refresh_config()
    return _rt.configured_mode()


def _webhook_processing_enabled() -> bool:
    # Webhook only processes updates when configured mode is 'webhook'.
    return _transport_mode() == "webhook"


def _use_polling() -> bool:
    # Compatibility shim: true only when the resolved configured mode is polling.
    # Existing tests/ops may call this; the authoritative decision is _transport_mode().
    return _transport_mode() == "polling"


def _dedup_claim(update_id: int) -> tuple[str, object | None]:
    """Atomically claim update_id in the durable ledger.

    Returns (verdict, conn) where verdict is one of claimed/processed/processing/
    failed/duplicate. Returns (verdict, None) when the DB is unavailable.
    Caller must commit after any state transition.
    """
    try:
        conn = get_db()
        verdict = _dedup.claim_update(conn, update_id)
        return verdict, conn
    except Exception:
        # Fail closed: if we cannot durably dedup, do not process (avoid dupes).
        return "error", None


def _mark_processed(update_id: int, conn) -> None:
    try:
        _dedup.mark_processed(conn, update_id)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _mark_failed(update_id: int, conn, err: str) -> None:
    try:
        _dedup.mark_failed(conn, update_id, err)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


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
    """Long-poll getUpdates and dispatch allowed messages with durable dedup.

    Runs until stopped. Only runs in 'polling' mode (authoritative resolver).
    On 409 (remote conflict) uses bounded exponential backoff with jitter and
    records last_409_at / conflict_409 runtime state. Never calls
    setWebhook/deleteWebhook and never clears pending updates.
    """
    global _offset
    mode = _transport_mode()
    if mode != "polling":
        _rt.set_worker_active(False)
        _rt._set_runtime("disabled")
        print("telegram polling: not started (configured mode != polling)")
        return

    token = _bot_token()
    url = f"{_TELEGRAM_API}/bot{token}/getUpdates"
    backoff_idx = 0
    _rt.set_worker_active(True)
    _rt._set_runtime("running")
    while True:
        try:
            r = await client.get(
                url,
                params={"offset": _offset, "timeout": _POLL_TIMEOUT, "allowed_updates": '["message","callback_query"]'},
                timeout=_POLL_TIMEOUT + 5,
            )
            if r.status_code == 409:
                # Remote conflict (another poller/webhook holds the token).
                # Report degraded/conflict_409; back off with jitter; do NOT
                # alter Telegram remote config.
                _rt.note_409()
                _rt._set_runtime("conflict_409")
                delay = _rt.backoff_delay(backoff_idx + 1)
                print("telegram polling: 409 conflict, backing off (jitter)")
                await asyncio.sleep(delay)
                backoff_idx += 1
                continue
            if r.status_code != 200:
                _rt.note_transport_error(f"poll_http_{r.status_code}")
                await asyncio.sleep(_rt.backoff_delay(backoff_idx + 1, base=1.0, cap=16.0))
                backoff_idx += 1
                continue
            data = r.json()
            backoff_idx = 0
            for update in data.get("result", []):
                uid = int(update.get("update_id", 0))
                # Claim durably BEFORE any side effect.
                try:
                    conn = get_db()
                    verdict = _dedup.claim_update(conn, uid)
                except Exception:
                    conn = None
                    verdict = "error"
                if verdict in ("processed", "processing", "failed", "duplicate", "error"):
                    # Duplicate/in-progress/failed: ack via offset advance, skip.
                    if conn is not None:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        conn.close()
                    _offset = max(_offset, uid + 1)
                    continue
                # claimed (state='received') -> processing
                try:
                    _dedup.begin_processing(conn, uid)
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                # Inline-button taps first.
                cq = update.get("callback_query")
                ok = True
                if cq:
                    chat = (cq.get("message") or {}).get("chat") or {}
                    from_ = cq.get("from") or {}
                    chat_id, user_id = chat.get("id"), from_.get("id")
                    if chat_id is None or user_id is None:
                        ok = False
                    elif int(user_id) not in _allowed_ids():
                        print(f"telegram polling: rejected unauthorized callback user_id={user_id}")
                        await asyncio.to_thread(_answer_callback, cq.get("id", ""), "Not authorized.")
                    else:
                        await asyncio.to_thread(
                            _handle_callback,
                            int(chat_id),
                            (cq.get("message") or {}).get("message_id", 0),
                            cq.get("id", ""),
                            cq.get("data", ""),
                        )
                else:
                    parsed = _extract_update(update)
                    if parsed is None:
                        ok = False
                    else:
                        chat_id, user_id, text = parsed
                        if user_id not in _allowed_ids():
                            print(f"telegram polling: rejected unauthorized user_id={user_id}")
                            _send_message(chat_id, "Not authorized.")
                        else:
                            await asyncio.to_thread(_handle_command, chat_id, text)
                if ok:
                    try:
                        _dedup.mark_processed(conn, uid)
                        conn.commit()
                        _rt.note_update()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                else:
                    # Ignored/invalid/unauthorized still count as handled: do not
                    # leave it stuck in 'processing' (would show as stuck). Mark
                    # failed (non-retryable) or skip; for unauthorized we mark
                    # failed to avoid re-processing loops.
                    try:
                        _dedup.mark_failed(conn, uid, "ignored_or_unauthorized")
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                _offset = max(_offset, uid + 1)
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError,):
            _rt.note_transport_error("poll_network_error")
            await asyncio.sleep(_rt.backoff_delay(backoff_idx + 1, base=1.0, cap=16.0))
            backoff_idx += 1
        except Exception as exc:  # never let the poller kill FastAPI
            _rt.note_transport_error("poll_unexpected_error")
            await asyncio.sleep(2)


def start_polling() -> asyncio.Task | None:
    """Start the getUpdates poller via the transport runtime (mode-aware).

    Only starts when the authoritative configured mode is 'polling'. Idempotent.
    Returns the task or None (disabled/webhook/no token/empty allowlist).
    """
    global _poller_task
    if _poller_task and not _poller_task.done():
        return _poller_task
    mode = _transport_mode()
    if mode != "polling":
        print(f"telegram polling: not started (configured mode={mode})")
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
                print("telegram polling: started (getUpdates, dedup enabled)")
                await _poll_updates(client)
        except asyncio.CancelledError:
            print("telegram polling: cancelled")
            raise
        except Exception as exc:  # pragma: no cover - defensive
            print(f"telegram polling: fatal, stopping: {exc}")

    try:
        loop = asyncio.get_running_loop()
        _poller_task = loop.create_task(_runner())
        _rt.set_worker_active(True)
        _rt._set_runtime("running")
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
    _rt.set_worker_active(False)
    with _rt._lock:
        if _rt._runtime_state in ("running", "idle"):
            _rt._runtime_state = "disabled"
