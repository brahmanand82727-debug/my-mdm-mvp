"""Telegram transport mode, mutual exclusion, worker lifecycle, dedup integration,
and observable health (Phase 2B PR #2).

Scope note: this module owns MODE DECISION and RUNTIME STATE. The actual update
dispatch lives in app.telegram.py; it calls into this runtime for dedup claiming
and counters. Remote Telegram configuration is NEVER modified here (no
setWebhook/deleteWebhook/getWebhookInfo). Remote webhook registration status is
reported as 'remote_unknown' by design (owner decision).

Honesty: counters are process-local and reset on restart. There is no claim of
exactly-once/at-least-once execution; crash after claim-before-enqueue can lose
a command (documented in update_dedup.py).
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Optional

VALID_MODES = ("polling", "webhook", "disabled")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def resolve_configured_mode() -> tuple[str, str]:
    """Return (mode, reason).

    Precedence (owner decision #1):
      1. Explicit TELEGRAM_TRANSPORT_MODE if valid -> use it.
         Invalid value -> disabled + reason (fail closed).
      2. If unset, legacy rules:
           TELEGRAM_USE_POLLING truthy OR unset -> polling
           TELEGRAM_USE_POLLING false and TELEGRAM_WEBHOOK_URL set -> webhook
           TELEGRAM_USE_POLLING false and no webhook URL -> disabled
      3. Missing bot token -> disabled (any mode).
    """
    explicit = os.environ.get("TELEGRAM_TRANSPORT_MODE")
    if explicit is not None and explicit.strip() != "":
        mode = explicit.strip().lower()
        if mode in VALID_MODES:
            return mode, "explicit"
        # Fail closed: invalid explicit mode -> disabled.
        return "disabled", f"invalid_explicit_mode:{mode}"

    # Legacy behavior.
    use_polling = _env_bool("TELEGRAM_USE_POLLING", True)
    webhook_url = (os.environ.get("TELEGRAM_WEBHOOK_URL") or "").strip()
    if use_polling:
        return "polling", "legacy_default"
    if webhook_url:
        return "webhook", "legacy_webhook_url"
    return "disabled", "legacy_disabled"


def _bot_token_present() -> bool:
    return bool((os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip())


class TransportRuntime:
    """Process-local runtime state + lifecycle for the polling worker.

    Not thread-safe by design across processes; guarded by a lock for in-process
    counter/state consistency. Counters reset on restart (documented).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mode = "disabled"
        self._mode_reason = "uninitialized"
        self._runtime_state = "disabled"  # running|idle|conflict_409|degraded|disabled
        self._polling_task: Optional[asyncio.Task] = None
        self._worker_active = False
        self._last_update_at: Optional[str] = None
        self._last_transport_error: Optional[str] = None
        self._last_409_at: Optional[str] = None
        self._outbound_sent = 0
        self._outbound_failed = 0
        self._outbound_ambiguous = 0
        self._last_outbound_error_at: Optional[str] = None
        self._dedup_conn = None  # sqlite3.Connection for dedup, set at start

    # ---- configuration ----
    def refresh_config(self) -> None:
        mode, reason = resolve_configured_mode()
        if not _bot_token_present() and mode != "disabled":
            # Missing token -> disabled (fail closed).
            mode, reason = "disabled", "missing_bot_token"
        with self._lock:
            self._mode = mode
            self._mode_reason = reason

    def configured_mode(self) -> str:
        # Refresh from env on each read so live config changes are respected and
        # a fresh singleton (no prior refresh) reports correctly.
        self.refresh_config()
        with self._lock:
            return self._mode

    def configured_mode_reason(self) -> str:
        self.refresh_config()
        with self._lock:
            return self._mode_reason

    # ---- runtime state ----
    def _set_runtime(self, state: str) -> None:
        with self._lock:
            self._runtime_state = state

    def runtime_state(self) -> str:
        with self._lock:
            return self._runtime_state

    def set_worker_active(self, active: bool) -> None:
        with self._lock:
            self._worker_active = active

    def polling_worker_active(self) -> bool:
        with self._lock:
            return self._worker_active

    def note_update(self) -> None:
        with self._lock:
            self._last_update_at = _utc_now_iso()

    def note_transport_error(self, err: str) -> None:
        # err must be non-sensitive (no token/chat/payload); callers sanitize.
        with self._lock:
            self._last_transport_error = (err or "")[:300]

    def note_409(self) -> None:
        with self._lock:
            self._last_409_at = _utc_now_iso()

    def last_409_at(self) -> str | None:
        with self._lock:
            return self._last_409_at

    # ---- outbound counters ----
    def outbound_sent(self) -> None:
        with self._lock:
            self._outbound_sent += 1

    def outbound_failed(self, err: Optional[str] = None) -> None:
        with self._lock:
            self._outbound_failed += 1
            if err:
                self._last_outbound_error_at = _utc_now_iso()

    def outbound_ambiguous(self, err: Optional[str] = None) -> None:
        with self._lock:
            self._outbound_ambiguous += 1
            if err:
                self._last_outbound_error_at = _utc_now_iso()

    def counters(self) -> dict:
        with self._lock:
            return {
                "outbound_sent_count": self._outbound_sent,
                "outbound_failed_count": self._outbound_failed,
                "outbound_ambiguous_count": self._outbound_ambiguous,
                "last_outbound_error_at": self._last_outbound_error_at,
            }

    # ---- lifecycle (polling worker) ----
    async def start_polling_worker(self, poll_coro) -> Optional[asyncio.Task]:
        """Start the polling worker if configured mode == 'polling' and none live.

        `poll_coro` is an awaitable that runs one long-poll loop (owned by the
        caller). Returns the task or None. Idempotent.
        """
        self.refresh_config()
        if self._mode != "polling":
            self._set_worker_active(False)
            self._set_runtime("disabled" if self._mode == "disabled" else "idle")
            return None
        # Already running?
        if self._polling_task and not self._polling_task.done():
            self._set_worker_active(True)
            self._set_runtime("running")
            return self._polling_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._set_worker_active(False)
            return None

        async def _runner():
            self.set_worker_active(True)
            self._set_runtime("running")
            try:
                await poll_coro()
            except asyncio.CancelledError:
                self.set_worker_active(False)
                self._set_runtime("idle")
                raise
            except Exception as exc:  # worker exits; surface non-sensitive reason
                self.note_transport_error("polling_worker_error")
                self.set_worker_active(False)
                self._set_runtime("degraded")
                # re-raise to mark task done
                raise

        self._polling_task = loop.create_task(_runner())
        self._set_worker_active(True)
        self._set_runtime("running")
        return self._polling_task

    def stop_polling_worker(self) -> None:
        task = self._polling_task
        if task and not task.done():
            task.cancel()
        self._polling_task = None
        self.set_worker_active(False)
        # Only downgrade from running if we were the owner; leave conflict/degrade
        # signals intact for observability unless fully stopped.
        with self._lock:
            if self._runtime_state in ("running", "idle"):
                self._runtime_state = "disabled"

    # ---- dedup hook wiring (set by telegram.py) ----
    def set_dedup_conn(self, conn) -> None:
        self._dedup_conn = conn

    def dedup_conn(self):
        return self._dedup_conn

    # ---- 409 backoff with jitter ----
    @staticmethod
    def backoff_delay(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
        # exponential + full jitter, bounded by cap
        raw = min(cap, base * (2 ** max(0, attempt - 1)))
        return random.uniform(0, raw)

    # ---- health snapshot ----
    def health(self, *, stuck_processing: int = 0) -> dict:
        with self._lock:
            return {
                "configured_mode": self._mode,
                "mode_reason": self._mode_reason,
                "runtime_state": self._runtime_state,
                "polling_worker_active": self._worker_active,
                "webhook_route_registered": True,  # set by telegram.py (route exists)
                "webhook_processing_enabled": self._mode == "webhook",
                "remote_webhook_status": "remote_unknown",
                "last_update_at": self._last_update_at,
                "last_transport_error": self._last_transport_error,
                "last_409_at": self._last_409_at,
                "outbound_sent_count": self._outbound_sent,
                "outbound_failed_count": self._outbound_failed,
                "outbound_ambiguous_count": self._outbound_ambiguous,
                "last_outbound_error_at": self._last_outbound_error_at,
                "stuck_processing_count": stuck_processing,
            }


# Process-wide singleton shared by telegram.py and main.py.
_runtime = TransportRuntime()


def runtime() -> TransportRuntime:
    return _runtime