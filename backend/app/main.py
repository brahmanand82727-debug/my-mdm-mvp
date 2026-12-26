"""FastAPI backend for the MDM MVP.

Endpoints
---------
POST /auth/register        -> device registration, returns JWT
GET  /health               -> health check
GET  /admin/devices        -> list devices (admin JWT)
POST /admin/devices/{id}/commands -> queue LOCK/UNLOCK/STATUS (admin JWT)

The backend is the single source of truth for commands. The Android client
executes them via FCM (signed JSON) or a polling sync. No SMS parsing.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import secrets
import sqlite3
import time
import asyncio
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from .telegram import router as telegram_router, start_polling, stop_polling
from .dashboard import router as dashboard_router, install_dashboard
from pydantic import BaseModel, Field

from .db import init_db, get_db, upsert_device_health, get_device_health, audit_page, audit_count
from .security import create_access_token, decode_token
from .scheduler import CronError, next_run
from .telegram import router as telegram_router
from .alerts import (alerts_enabled, evaluate_low_battery, run_offline_sweep,
                    SWEEP_INTERVAL_SEC)
from .backups import create_backup, list_backups, BackupDirMissingError

ALLOWED_COMMANDS = {"LOCK", "UNLOCK", "STATUS", "LOCATION", "START_LIVE_LOCATION", "STOP_LIVE_LOCATION", "REPORT_USAGE", "REPORT_HEALTH"}

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Device authorization (Phase 2B PR #3): revocation / approval / token_version
# ---------------------------------------------------------------------------
def _require_enrollment_approval() -> bool:
    return os.environ.get("MDM_REQUIRE_ENROLLMENT_APPROVAL", "false").strip().lower() in (
        "1", "true", "yes",
    )


def _enrollment_key() -> str | None:
    return os.environ.get("MDM_ENROLLMENT_KEY") or None


def _register_rate_limit_per_ip() -> int:
    try:
        return max(1, int(os.environ.get("MDM_REGISTER_RATE_LIMIT", "300")))
    except ValueError:
        return 10


# Lightweight single-process, per-IP throttle for /auth/register (best-effort,
# documented: not distributed/multi-worker safe).
_register_hits: dict[str, list[float]] = {}


def _register_rate_limited(ip: str) -> bool:
    global _register_hits
    now = time.time()
    window = 60.0
    hits = [t for t in _register_hits.get(ip, []) if now - t < window]
    if len(hits) >= _register_rate_limit_per_ip():
        _register_hits[ip] = hits
        return True
    hits.append(now)
    _register_hits[ip] = hits
    # Opportunistic cleanup to avoid unbounded growth (single-process).
    if len(_register_hits) > 1024:
        cutoff = now - window
        _register_hits = {k: [t for t in v if now - t < window] for k, v in _register_hits.items()}
        _register_hits = {k: v for k, v in _register_hits.items() if v}
    return False


def _device_auth_error(device_id: str, ver: int | None) -> HTTPException | None:
    """Return 403 if the device is revoked/pending-or-unapproved/stale-version.

    Operational status = status in ('registered','approved'). Pending blocks only
    when MDM_REQUIRE_ENROLLMENT_APPROVAL=true. Legacy tokens without 'ver' are
    allowed only when devices.token_version == 0.
    """
    db = get_db()
    try:
        row = db.execute(
            "SELECT status, revoked_at, token_version FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return HTTPException(status.HTTP_401_UNAUTHORIZED, "device not found")
    if row["revoked_at"] is not None or row["status"] == "revoked":
        return HTTPException(status.HTTP_403_FORBIDDEN, "device revoked")
    if _require_enrollment_approval() and row["status"] == "pending":
        return HTTPException(status.HTTP_403_FORBIDDEN, "enrollment pending approval")
    db_version = int(row["token_version"])
    if ver is None:
        # Legacy token: allowed only if the device has never been version-bumped.
        if db_version != 0:
            return HTTPException(status.HTTP_403_FORBIDDEN, "device token outdated; re-enroll")
    elif int(ver) != db_version:
        return HTTPException(status.HTTP_403_FORBIDDEN, "device token outdated; re-enroll")
    return None


def _device_sub_and_ver(payload: dict) -> tuple[str, int | None]:
    return payload.get("sub"), payload.get("ver")

@asynccontextmanager
async def _lifespan(_: FastAPI):
    # Start the optional getUpdates poller (no-op when disabled/unconfigured).
    # Never let polling failure prevent startup.
    try:
        start_polling()
    except Exception as exc:  # pragma: no cover - defensive
        print(f"telegram polling: failed to start: {exc}")
    # Phase 4 PR A: offline sweep only when ALERTS_ENABLED=true, off the event loop
    # (sync network calls in a thread), cancelled cleanly on shutdown.
    sweep_task = None
    if alerts_enabled():
        async def _sweep_loop():
            import asyncio as _a
            while True:
                try:
                    await _a.to_thread(run_offline_sweep)
                except Exception:  # pragma: no cover - defensive
                    pass
                await _a.sleep(SWEEP_INTERVAL_SEC)

        try:
            sweep_task = asyncio.create_task(_sweep_loop())
        except Exception:  # pragma: no cover
            sweep_task = None
    try:
        yield
    finally:
        if sweep_task is not None:
            sweep_task.cancel()
            try:
                await sweep_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            stop_polling()
        except Exception:  # pragma: no cover
            pass


app = FastAPI(title="MDM MVP API", version="1.0.0", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)

init_db()

app.include_router(telegram_router)
install_dashboard(app)
app.include_router(dashboard_router)


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #
class RegisterRequest(BaseModel):
    device_name: str = Field(min_length=1, max_length=120)
    android_version: str | None = None
    model: str | None = None
    sdk_int: int | None = None


class RegisterResponse(BaseModel):
    device_id: str
    token: str
    token_type: str = "bearer"
    expires_in: int
    status: str = "registered"


class CommandRequest(BaseModel):
    command: Literal["LOCK", "UNLOCK", "STATUS", "LOCATION", "START_LIVE_LOCATION", "STOP_LIVE_LOCATION", "REPORT_USAGE", "REPORT_HEALTH"]
    # Optional per-command parameters, e.g. START_LIVE_LOCATION: {"interval_sec": 10}
    params: dict | None = None


class CommandResponse(BaseModel):
    command_id: str
    device_id: str
    command: str
    status: str
    created_at: str


class DeviceOut(BaseModel):
    device_id: str
    device_name: str
    android_version: str | None
    model: str | None
    last_seen: str
    status: str
    live_location_active: bool = False


class DeviceHealthReport(BaseModel):
    battery_percent: int = Field(ge=0, le=100)
    charging_state: Literal["charging", "discharging", "full", "unknown"]
    network_type: Literal["wifi", "cellular", "offline", "other", "unknown"]
    android_version: str | None = None
    sdk_int: int | None = None
    observed_at: str  # client collection time (ISO-8601, UTC)


class DeviceHealthOut(BaseModel):
    device_id: str
    battery_percent: int
    charging_state: str
    network_type: str
    android_version: str | None
    sdk_int: int | None
    observed_at: str
    received_at: str
    freshness_seconds: int | None
    stale: bool


# --------------------------------------------------------------------------- #
# Dependencies
# --------------------------------------------------------------------------- #
def admin_dep(authorization: Annotated[str, Header()] = "") -> dict:
    """Dependency that requires an admin-scoped JWT from the Authorization header."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bearer token required")
    try:
        payload = decode_token(token)
    except ValueError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token")
    if payload.get("scope") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin scope required")
    return payload


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/health")
def health():
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}


@app.post("/auth/register")
async def register(
    req: RegisterRequest,
    request: Request,
    x_enrollment_key: Annotated[str | None, Header(alias="X-Enrollment-Key")] = None,
):
    # Abuse guard 1: optional shared enrollment key (off by default).
    expected_key = _enrollment_key()
    if expected_key is not None:
        if not x_enrollment_key or not secrets.compare_digest(x_enrollment_key, expected_key):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "invalid enrollment key")

    # Abuse guard 2: per-IP rate limit (best-effort, single-process).
    client_ip = request.client.host if request.client else "unknown"
    if _register_rate_limited(client_ip):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "rate limited")

    db = get_db()
    device_id = secrets.token_hex(8)
    now = datetime.now(timezone.utc).isoformat()
    require_approval = _require_enrollment_approval()
    enroll_status = "pending" if require_approval else "registered"
    db.execute(
        "INSERT INTO devices (device_id, device_name, android_version, model, first_seen, last_seen, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (device_id, req.device_name, req.android_version, req.model, now, now, enroll_status),
    )
    db.commit()

    if require_approval:
        # Do NOT issue an operational token when approval is required.
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={
            "device_id": device_id, "status": "pending",
            "detail": "enrollment pending approval",
        })

    # Backward-compatible 200 contract + include ver=0 in the device token.
    token = create_access_token(subject=device_id, scope="device",
                               ttl_minutes=60 * 24 * 365, token_version=0)
    return RegisterResponse(device_id=device_id, token=token, expires_in=60 * 24 * 365 * 60,
                           status="registered")


# Allowed live-location intervals (seconds). Android clamps too; the backend
# validates here so a bad value is rejected before it ever reaches the device.
ALLOWED_LOCATION_INTERVALS = (5, 10, 20, 30, 60)
DEFAULT_LOCATION_INTERVAL_SEC = 10


def _normalize_location_interval(req: CommandRequest) -> dict | None:
    """Return params (with validated interval_sec) for START_LIVE_LOCATION, else None."""
    if req.command != "START_LIVE_LOCATION":
        return req.params
    raw = (req.params or {}).get("interval_sec", DEFAULT_LOCATION_INTERVAL_SEC)
    try:
        iv = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "interval_sec must be an integer")
    if iv not in ALLOWED_LOCATION_INTERVALS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"interval_sec must be one of {list(ALLOWED_LOCATION_INTERVALS)}")
    return {"interval_sec": iv}


@app.post("/admin/devices/{device_id}/commands", response_model=CommandResponse, status_code=202)
async def queue_command(device_id: str, req: CommandRequest, _admin: dict = Depends(admin_dep)):
    db = get_db()
    row = db.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")

    params = _normalize_location_interval(req)
    params_json = json.dumps(params) if params else None

    command_id = secrets.token_hex(8)
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO commands (command_id, device_id, command, status, created_at, params)"
        " VALUES (?, ?, ?, 'queued', ?, ?)",
        (command_id, device_id, req.command, now, params_json),
    )
    # Track per-device live-location state (enabled on START, disabled on STOP).
    if req.command == "START_LIVE_LOCATION":
        db.execute("UPDATE devices SET live_location_active = 1 WHERE device_id = ?", (device_id,))
    elif req.command == "STOP_LIVE_LOCATION":
        db.execute("UPDATE devices SET live_location_active = 0 WHERE device_id = ?", (device_id,))
    db.execute(
        "INSERT INTO audit (command_id, device_id, action, actor, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (command_id, device_id, req.command, "admin", now),
    )
    db.commit()

    # Instant push over any open device WebSocket (<1s). The DB row stays as the
    # polling fallback if no socket is connected. params are forwarded so the
    # Android device can read interval_sec (e.g. START_LIVE_LOCATION).
    await _push_to_device(device_id, {
        "type": "command",
        "command_id": command_id,
        "command": req.command,
        "params": params,
        "created_at": now,
    })
    return CommandResponse(command_id=command_id, device_id=device_id, command=req.command,
                          status="queued", created_at=now)


# Convenience admin aliases for the dashboard/Telegram: start/stop live location
# with an explicit interval (5/10/20/30/60s; default 10 when omitted).
class LiveLocationStartRequest(BaseModel):
    interval_sec: int = Field(DEFAULT_LOCATION_INTERVAL_SEC, ge=5, le=60)


@app.post("/admin/devices/{device_id}/start-live-location", response_model=CommandResponse, status_code=202)
async def start_live_location(device_id: str, req: LiveLocationStartRequest,
                            _admin: dict = Depends(admin_dep)):
    if req.interval_sec not in ALLOWED_LOCATION_INTERVALS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"interval_sec must be one of {list(ALLOWED_LOCATION_INTERVALS)}")
    return await queue_command(device_id, CommandRequest(
        command="START_LIVE_LOCATION", params={"interval_sec": req.interval_sec}), _admin)


@app.post("/admin/devices/{device_id}/stop-live-location", response_model=CommandResponse, status_code=202)
async def stop_live_location(device_id: str, _admin: dict = Depends(admin_dep)):
    return await queue_command(device_id, CommandRequest(command="STOP_LIVE_LOCATION"), _admin)


@app.get("/admin/devices/{device_id}/live-location")
def admin_live_location_status(device_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    row = db.execute("SELECT live_location_active FROM devices WHERE device_id = ?",
                    (device_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
    loc = None
    lrow = db.execute("SELECT payload, updated_at FROM device_data WHERE device_id=? AND kind='location'",
                    (device_id,)).fetchone()
    if lrow is not None:
        loc = {"updated_at": lrow["updated_at"], **json.loads(lrow["payload"])}
    return {"device_id": device_id, "live_location_active": bool(row[0]), "latest_location": loc}


@app.get("/admin/devices", response_model=list[DeviceOut])
def list_devices(_admin: dict = Depends(admin_dep)):
    db = get_db()
    rows = db.execute(
        "SELECT device_id, device_name, android_version, model, last_seen, status, live_location_active FROM devices ORDER BY last_seen DESC"
    ).fetchall()
    return [DeviceOut(**dict(r)) for r in rows]


@app.get("/admin/devices/{device_id}", response_model=DeviceOut)
def get_device(device_id: str, _admin: dict = Depends(admin_dep)):
    """Bugfix (PR #17): single-device detail endpoint. The dashboard header card
    and tooling previously had no direct GET for one device; this returns the
    same DeviceOut shape as the fleet list (or 404 if unknown)."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT device_id, device_name, android_version, model, last_seen, status, live_location_active FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
    return DeviceOut(**dict(row))


# --------------------------------------------------------------------------- #
# Device-scoped endpoints (device JWT from /auth/register)
# --------------------------------------------------------------------------- #
async def device_dep(authorization: Annotated[str, Header()] = "") -> dict:
    """Dependency requiring a device-scoped JWT that passes revocation/approval
    and token_version checks against SQLite on every request."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bearer token required")
    try:
        payload = decode_token(token)
    except ValueError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token")
    if payload.get("scope") != "device":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "device scope required")
    device_id, ver = _device_sub_and_ver(payload)
    err = _device_auth_error(device_id, ver)
    if err is not None:
        raise err
    return payload


# ---------------------------------------------------------------------------
# Phase 2A — device health telemetry store + parent/leader read APIs
# ---------------------------------------------------------------------------

ONLINE_WINDOW_SEC = 3 * 60  # same "online" rule the Telegram bot uses (3 min)

def _parse_utc(iso: str) -> datetime:
    """Parse an ISO-8601 timestamp; reject non-UTC-offset / non-ISO input."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid timestamp")
    if dt.tzinfo is None:
        # Assume UTC if the client omitted an offset (documented convention).
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _health_out(row, received_at: str) -> DeviceHealthOut:
    observed = _parse_utc(row["observed_at"])
    freshness = int((datetime.now(timezone.utc) - observed).total_seconds())
    return DeviceHealthOut(
        device_id=row["device_id"],
        battery_percent=row["battery_percent"],
        charging_state=row["charging_state"],
        network_type=row["network_type"],
        android_version=row["android_version"],
        sdk_int=row["sdk_int"],
        observed_at=row["observed_at"],
        received_at=received_at,
        freshness_seconds=max(0, freshness),
        stale=freshness > ONLINE_WINDOW_SEC,
    )


@app.post("/admin/devices/{device_id}/revoke", status_code=200)
async def revoke_device(device_id: str, _admin: dict = Depends(admin_dep)):
    """Revoke a device: set revoked, bump token_version (invalidating all its
    tokens), write audit, and immediately close any active /ws/device sockets."""
    db = get_db()
    try:
        row = db.execute("SELECT device_id, token_version FROM devices WHERE device_id = ?",
                         (device_id,)).fetchone()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
        new_version = int(row["token_version"]) + 1
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "UPDATE devices SET status='revoked', revoked_at=?, token_version=? WHERE device_id=?",
            (now, new_version, device_id),
        )
        db.execute(
            "INSERT INTO audit (command_id, device_id, action, actor, created_at) VALUES (NULL, ?, 'revoke', ?, ?)",
            (device_id, _admin["sub"], now),
        )
        db.commit()
    finally:
        db.close()

    # Immediately close active WS sockets for this device (code 4403).
    sockets = list(ACTIVE_WS.get(device_id, set()))
    for ws in sockets:
        try:
            await ws.close(code=4403)
        except Exception:  # noqa: BLE001
            pass
    ACTIVE_WS.pop(device_id, None)
    return {"device_id": device_id, "status": "revoked", "token_version": new_version}


@app.post("/admin/devices/{device_id}/approve", status_code=200)
async def approve_device(device_id: str, _admin: dict = Depends(admin_dep)):
    """Approve/enable a device: set approved (clear revoke), write audit.

    Bugfix (PR #17): do NOT bump token_version on the *initial* approval of a
    freshly registered device. The registration token is minted with
    token_version=0; bumping here to 1 invalidated that brand-new token and
    returned 403/4403 on the very next /device/commands poll. Only bump when
    re-approving a device that has already been revoked/re-versioned (so
    pre-revocation tokens stay permanently invalid).
    """
    db = get_db()
    try:
        row = db.execute("SELECT device_id, token_version, status, revoked_at FROM devices WHERE device_id = ?",
                         (device_id,)).fetchone()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
        was_revoked = row["status"] == "revoked" or row["revoked_at"] is not None
        tv = int(row["token_version"])
        # Initial approval of a never-revoked, version-0 device: keep token_version
        # at 0 so the freshly minted registration token (ver 0) remains valid.
        if not was_revoked and tv == 0:
            new_version = 0
        else:
            new_version = tv + 1
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "UPDATE devices SET status='approved', revoked_at=NULL, approved_at=?, token_version=? WHERE device_id=?",
            (now, new_version, device_id),
        )
        db.execute(
            "INSERT INTO audit (command_id, device_id, action, actor, created_at) VALUES (NULL, ?, 'approve', ?, ?)",
            (device_id, _admin["sub"], now),
        )
        db.commit()
    finally:
        db.close()
    return {"device_id": device_id, "status": "approved", "token_version": new_version}


@app.post("/device/health", response_model=DeviceHealthOut, status_code=200)
def report_device_health(req: DeviceHealthReport, device: dict = Depends(device_dep)):
    """Store a device's latest health snapshot. Device identity comes from the
    verified JWT (never a client-supplied device_id)."""
    device_id = device["sub"]
    # Validate the client timestamp up front (422 on malformed input).
    try:
        _parse_utc(req.observed_at)
    except Exception:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid observed_at")
    now = datetime.now(timezone.utc)
    received_at = now.isoformat()
    db = get_db()
    try:
        status_ = upsert_device_health(
            db, device_id,
            req.battery_percent, req.charging_state, req.network_type,
            req.android_version, req.sdk_int, req.observed_at, received_at,
        )
        db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status.HTTP_409_CONFLICT, "device not registered")
    row = get_device_health(db, device_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
    # If the report was stale, reflect the stored (newer) snapshot.
    if status_ == "stale":
        return _health_out(row, row["received_at"])
    # Phase 4 PR A: post-ingest low-battery alert (non-blocking; failures never
    # break the response). Device identity comes from the verified JWT.
    try:
        dev_row = db.execute(
            "SELECT status FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()
        if dev_row is not None and dev_row["status"] != "revoked":
            evaluate_low_battery(
                db, device_id,
                int(row["battery_percent"]), row["charging_state"],
            )
            db.commit()
    except Exception:  # pragma: no cover - alerting must never break ingest
        logger.warning("low-battery evaluation failed (ignored)", exc_info=True)
    return _health_out(row, received_at)


@app.get("/admin/reports/summary")
def admin_reports_summary(format: str = Query("json", pattern="^(json|csv)$"),
                          _admin: dict = Depends(admin_dep)):
    """Phase 4 PR A: on-demand summary report (admin-only). Reuses overview,
    device/health, command, and audit data. JSON default; optional in-memory CSV
    with formula-injection neutralization on untrusted string fields."""
    db = get_db()
    try:
        total = db.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(seconds=ONLINE_WINDOW_SEC)).isoformat()
        online = db.execute(
            "SELECT COUNT(*) FROM devices WHERE last_seen >= ?", (cutoff,)
        ).fetchone()[0]
        low_batt = db.execute(
            "SELECT COUNT(*) FROM device_health WHERE battery_percent < 20"
        ).fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM commands WHERE status = 'queued'"
        ).fetchone()[0]

        # Command counts by status
        cmd_rows = db.execute(
            "SELECT status, COUNT(*) AS n FROM commands GROUP BY status"
        ).fetchall()
        commands_by_status = {r["status"]: r["n"] for r in cmd_rows}

        # Recent audit count
        audit_total = db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]

        # Per-device health snapshot
        device_rows = db.execute(
            "SELECT d.device_id, d.device_name, d.model, d.android_version, "
            "       d.status, d.last_seen, "
            "       h.battery_percent, h.charging_state, h.network_type, "
            "       h.observed_at "
            "FROM devices d LEFT JOIN device_health h ON h.device_id = d.device_id "
            "ORDER BY d.last_seen DESC"
        ).fetchall()
        devices = [
            {
                "device_id": r["device_id"],
                "device_name": r["device_name"],
                "model": r["model"],
                "android_version": r["android_version"],
                "status": r["status"],
                "last_seen": r["last_seen"],
                "battery_percent": r["battery_percent"],
                "charging_state": r["charging_state"],
                "network_type": r["network_type"],
                "observed_at": r["observed_at"],
            }
            for r in device_rows
        ]

        if format == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow([
                "device_id", "device_name", "model", "android_version", "status",
                "last_seen", "battery_percent", "charging_state", "network_type",
                "observed_at",
            ])
            for d in devices:
                writer.writerow([
                    _csv_safe(d["device_id"]), _csv_safe(d["device_name"]),
                    _csv_safe(d["model"]), _csv_safe(d["android_version"]),
                    d["status"], d["last_seen"],
                    "" if d["battery_percent"] is None else d["battery_percent"],
                    d["charging_state"] or "", d["network_type"] or "",
                    d["observed_at"] or "",
                ])
            # Include totals as a trailing summary row set (kept simple).
            writer.writerow([])
            writer.writerow(["summary"])
            writer.writerow(["total_devices", total])
            writer.writerow(["online_devices", online])
            writer.writerow(["devices_below_20_battery", low_batt])
            writer.writerow(["pending_commands", pending])
            writer.writerow(["audit_total", audit_total])
            csv_text = buf.getvalue()
            return Response(
                content=csv_text,
                media_type="text/csv",
                headers={
                    "Content-Disposition": 'attachment; filename="mdm-summary.csv"',
                    "Cache-Control": "no-store",
                },
            )

        return {
            "generated_at": now.isoformat(),
            "totals": {
                "total_devices": total,
                "online_devices": online,
                "offline_devices": max(0, total - online),
                "devices_below_20_battery": low_batt,
                "pending_commands": pending,
                "audit_total": audit_total,
            },
            "commands_by_status": commands_by_status,
            "devices": devices,
        }
    finally:
        db.close()


@app.post("/admin/backups", status_code=201)
async def admin_create_backup(_admin: dict = Depends(admin_dep)):
    """Create + verify a consistent SQLite backup (thread-offloaded; never blocks loop)."""
    actor = _admin.get("sub", "admin")
    try:
        return await asyncio.to_thread(create_backup, actor)
    except BackupDirMissingError:
        # Fail closed: no arbitrary/writable location configured -> refuse, no 500.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Backup storage not configured (MDM_BACKUP_DIR)",
        )


@app.get("/admin/backups")
def admin_list_backups(
    limit: int = Query(default=20, ge=1, le=100),
    _admin: dict = Depends(admin_dep),
):
    """Recent backup history (newest-first, bounded). Metadata only — no paths."""
    db = get_db()
    try:
        rows = list_backups(db, limit)
        return {"backups": rows, "count": len(rows)}
    finally:
        db.close()


def _csv_safe(value) -> str:
    """Neutralize CSV/Excel formula injection on untrusted string fields."""
    if value is None:
        return ""
    s = str(value)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@app.get("/admin/overview")
def admin_overview(_admin: dict = Depends(admin_dep)):
    """Aggregate counts for the parent dashboard overview (single-admin boundary)."""
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=ONLINE_WINDOW_SEC)).isoformat()
    online = db.execute(
        "SELECT COUNT(*) FROM devices WHERE last_seen >= ?", (cutoff,)
    ).fetchone()[0]
    offline = max(0, total - online)
    low_batt = db.execute(
        "SELECT COUNT(*) FROM device_health WHERE battery_percent < 20"
    ).fetchone()[0]
    pending = db.execute(
        "SELECT COUNT(*) FROM commands WHERE status = 'queued'"
    ).fetchone()[0]
    latest = db.execute("SELECT MAX(received_at) FROM device_health").fetchone()[0]
    return {
        "total_devices": total,
        "online_devices": online,
        "offline_devices": offline,
        "devices_below_20_battery": low_batt,
        "pending_commands": pending,
        "latest_telemetry_update": latest,
    }


@app.get("/admin/devices/{device_id}/health", response_model=DeviceHealthOut)
def admin_device_health(device_id: str, _admin: dict = Depends(admin_dep)):
    """Latest stored health snapshot for one device (read-only)."""
    db = get_db()
    row = get_device_health(db, device_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no telemetry for device")
    return _health_out(row, row["received_at"])


@app.get("/admin/audit")
def admin_audit(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    device_id: str | None = Query(None),
    _admin: dict = Depends(admin_dep),
):
    """Read-only, newest-first, paginated audit log (no tokens/secrets selected)."""
    db = get_db()
    rows = audit_page(db, limit, offset, device_id)
    return {
        "limit": limit,
        "offset": offset,
        "total": audit_count(db),
        "items": [
            {
                "audit_id": r["audit_id"],
                "command_id": r["command_id"],
                "device_id": r["device_id"],
                "action": r["action"],
                "actor": r["actor"],
                "created_at": r["created_at"],
            }
            for r in rows
        ],
    }


def _dedup_stuck_count() -> int:
    """Count unresolved (received/processing) telegram_updates for operator
    reconciliation. Never triggers auto-retry. Returns -1 on DB error."""
    try:
        from . import update_dedup as _dedup
        conn = get_db()
        try:
            return _dedup.stuck_processing_count(conn)
        finally:
            conn.close()
    except Exception:
        return -1


@app.get("/admin/system-health")
def admin_system_health(_admin: dict = Depends(admin_dep)):
    """Operational health. Unavailable metrics are reported as unknown."""
    db = get_db()
    # Database connectivity: a trivial query.
    try:
        db.execute("SELECT 1").fetchone()
        db_ok = True
    except sqlite3.Error:
        db_ok = False

    # Active device WebSocket connections (in-memory registry).
    try:
        active_ws = sum(len(socks) for socks in ACTIVE_WS.values())
    except Exception:
        active_ws = "unknown"

    pending = db.execute(
        "SELECT COUNT(*) FROM commands WHERE status = 'queued'"
    ).fetchone()[0] if db_ok else "unknown"

    # Telegram: SEPARATE configured mode from actual runtime state.
    # Never infer "running" from env alone; worker state comes from the real task.
    telegram_mode = "unknown"
    telegram_block = None
    try:
        from . import telegram_transport as _tt

        rt = _tt.runtime()
        cfg_mode = rt.configured_mode()
        # Backward-compatible top-level key: reflect actual runtime, not just env.
        # If the polling worker is live, telegram_mode == "polling"; else configured
        # mode (webhook/disabled) or "unconfigured" when nothing is configured.
        worker_live = rt.polling_worker_active()
        if worker_live and rt.runtime_state() == "running":
            telegram_mode = "polling"
        elif cfg_mode == "webhook":
            telegram_mode = "webhook"
        elif cfg_mode == "polling":
            telegram_mode = "polling"  # configured but not live -> still polling config
        elif cfg_mode == "disabled":
            telegram_mode = "disabled"
        else:
            telegram_mode = "unconfigured"

        # stuck unresolved updates for operator reconciliation (never auto-retried).
        try:
            stuck = _dedup_stuck_count()
        except Exception:
            stuck = -1
        telegram_block = rt.health(stuck_processing=stuck)
        # Remove internal helper key from the public block.
        telegram_block.pop("mode_reason", None)
    except Exception:
        telegram_block = None

    return {
        "api": "ok" if db_ok else "degraded",
        "database": "ok" if db_ok else "unavailable",
        "active_websocket_connections": active_ws,
        "pending_command_queue": pending,
        "telegram_mode": telegram_mode,
        "telegram": telegram_block if telegram_block is not None else {
            "configured_mode": "unknown",
            "runtime_state": "unknown",
            "remote_webhook_status": "remote_unknown",
        },
    }




class CommandResultRequest(BaseModel):
    status: Literal["done", "failed"]
    detail: str | None = None


# In-memory registry of live device WebSocket connections (device_id -> set of sockets).
# Used to push commands instantly (<1s) instead of waiting for the poll interval.
# Single uvicorn worker assumed; if you scale workers, switch to Redis pub/sub.
ACTIVE_WS: dict[str, set[WebSocket]] = {}
WS_LOCK = asyncio.Lock()
WS_HEARTBEAT_SEC = 15


async def _push_to_device(device_id: str, payload: dict) -> int:
    """Send a JSON command to all open WS connections for a device. Returns sent count."""
    async with WS_LOCK:
        sockets = list(ACTIVE_WS.get(device_id, set()))
    if not sockets:
        return 0
    sent = 0
    for ws in sockets:
        try:
            await ws.send_json(payload)
            sent += 1
        except Exception:
            # stale socket; drop it
            async with WS_LOCK:
                ACTIVE_WS.get(device_id, set()).discard(ws)
    return sent


@app.websocket("/ws/device")
async def ws_device(ws: WebSocket, token: str | None = Query(default=None)):
    """Device WebSocket (instant command channel). Auth via Authorization: Bearer
    or ?token=. On connect/updates last_seen; heartbeats keep it alive. Commands
    are pushed here in real-time (with /device/commands polling as fallback)."""
    await ws.accept()
    device_id: str | None = None
    try:
        # Resolve token from header or query param.
        auth = ws.headers.get("authorization", "")
        scheme, _, bearer = auth.partition(" ")
        if scheme.lower() == "bearer" and bearer:
            jwt_token = bearer
        else:
            jwt_token = token or ""
        if not jwt_token:
            await ws.close(code=4401)
            return
        payload = decode_token(jwt_token)
        if payload.get("scope") != "device":
            await ws.close(code=4403)
            return
        device_id = payload["sub"]

        # Revocation/approval/token_version enforcement on WS connect (per request).
        err = _device_auth_error(device_id, payload.get("ver"))
        if err is not None:
            await ws.close(code=4403)
            return

        # Register connection + touch last_seen.
        async with WS_LOCK:
            ACTIVE_WS.setdefault(device_id, set()).add(ws)
        db = get_db()
        db.execute("UPDATE devices SET last_seen=? WHERE device_id=?",
                   (datetime.now(timezone.utc).isoformat(), device_id))
        db.commit()
        await ws.send_json({"type": "hello", "device_id": device_id, "transport": "websocket"})

        # Heartbeat: keep alive + refresh last_seen so /devices shows accurate Online.
        async def heartbeat():
            while True:
                await asyncio.sleep(WS_HEARTBEAT_SEC)
                try:
                    db = get_db()
                    db.execute("UPDATE devices SET last_seen=? WHERE device_id=?",
                               (datetime.now(timezone.utc).isoformat(), device_id))
                    db.commit()
                    await ws.send_json({"type": "ping"})
                except Exception:
                    return

        hb = asyncio.create_task(heartbeat())
        # Drain any client -> server messages (mostly pings/acks); ignore unknown.
        while True:
            msg = await ws.receive_json()
            # Client could ack; nothing required. Update last_seen on any activity.
            db = get_db()
            db.execute("UPDATE devices SET last_seen=? WHERE device_id=?",
                       (datetime.now(timezone.utc).isoformat(), device_id))
            db.commit()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if device_id:
            async with WS_LOCK:
                ACTIVE_WS.get(device_id, set()).discard(ws)
            try:
                db = get_db()
                db.execute("UPDATE devices SET last_seen=? WHERE device_id=?",
                           (datetime.now(timezone.utc).isoformat(), device_id))
                db.commit()
            except Exception:
                pass
        try:
            hb.cancel()
        except Exception:
            pass


@app.get("/device/commands")
def get_pending_commands(_device: dict = Depends(device_dep)):
    """Return queued commands for the calling device (polling fallback)."""
    device_id = _device["sub"]
    db = get_db()
    rows = db.execute(
        "SELECT command_id, command, created_at, params FROM commands"
        " WHERE device_id = ? AND status = 'queued' ORDER BY created_at ASC",
        (device_id,),
    ).fetchall()
    out = []
    for r in rows:
        item = {"command_id": r["command_id"], "command": r["command"], "created_at": r["created_at"]}
        if r["params"]:
            try:
                item["params"] = json.loads(r["params"])
            except (TypeError, ValueError):
                item["params"] = None
        out.append(item)
    return out


@app.post("/device/commands/{command_id}/result", status_code=200)
def report_command_result(
    command_id: str,
    req: CommandResultRequest,
    _device: dict = Depends(device_dep),
):
    """Report execution result for one of the device's own commands."""
    device_id = _device["sub"]
    db = get_db()
    row = db.execute(
        "SELECT command_id FROM commands WHERE command_id = ? AND device_id = ?",
        (command_id, device_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "command not found for device")
    db.execute(
        "UPDATE commands SET status = ?, executed_at = ? WHERE command_id = ?",
        (req.status, datetime.now(timezone.utc).isoformat(), command_id),
    )
    db.commit()
    return {"command_id": command_id, "status": req.status}


# ---------------------------------------------------------------------------
# Device data uploads (live location, usage stats) — authenticated by device JWT.
# Telegram reads the latest stored value via admin endpoints.
# ---------------------------------------------------------------------------
class LocationPayload(BaseModel):
    lat: float
    lng: float
    accuracy: float | None = None
    timestamp: str | None = None


class UsagePayload(BaseModel):
    # top apps: [{package, foreground_ms}]
    apps: list[dict]
    note: str | None = None


def _upsert_device_data(device_id: str, kind: str, payload: dict) -> None:
    db = get_db()
    db.execute(
        "INSERT INTO device_data (device_id, kind, payload, updated_at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(device_id, kind) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
        (device_id, kind, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
    )
    db.commit()


@app.post("/device/location", status_code=200)
def upload_location(req: LocationPayload, _device: dict = Depends(device_dep)):
    _upsert_device_data(_device["sub"], "location", req.model_dump())
    # Append to the durable per-device location history (for the dashboard's
    # /locations endpoint and track record).
    _record_location_history(_device["sub"], req.model_dump())
    # While live-location is active for this device, forward each new report to
    # the configured Telegram admin chat (Google Maps link + timestamp).
    _maybe_push_live_location_to_telegram(_device["sub"], req.model_dump())
    return {"ok": True}


def _record_location_history(device_id: str, loc: dict) -> None:
    """Insert one location report into the per-device history table."""
    try:
        db = get_db()
        ts = loc.get("timestamp") or datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO locations (device_id, latitude, longitude, accuracy, timestamp, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, float(loc["lat"]), float(loc["lng"]),
             loc.get("accuracy"), ts, datetime.now(timezone.utc).isoformat()),
        )
        db.commit()
    except Exception as exc:  # never break the upload
        logging.getLogger("mdm").warning("location history insert failed: %s", exc)


def _maybe_push_live_location_to_telegram(device_id: str, loc: dict) -> None:
    """Send the latest location to Telegram when the device's live-location is on.

    Best-effort and non-blocking for the upload path: never fail the location
    upload if Telegram push fails.
    """
    try:
        db = get_db()
        row = db.execute("SELECT live_location_active FROM devices WHERE device_id = ?",
                        (device_id,)).fetchone()
        if row is None or not row[0]:
            return
        from .telegram import _send_message  # lazy: avoid heavy import cost
        from .alerts import _chat_id
        chat_id = _chat_id()
        if chat_id is None:
            return
        lat, lng = loc.get("lat"), loc.get("lng")
        ts = loc.get("timestamp") or ""
        _send_message(chat_id,
            f"📍 Live location {device_id} (updated {ts}):\nhttps://maps.google.com/?q={lat},{lng}")
    except Exception as exc:  # never break the upload
        logging.getLogger("mdm").warning("live-location telegram push failed: %s", exc)


@app.get("/device/location")
def my_location(_device: dict = Depends(device_dep)):
    db = get_db()
    row = db.execute(
        "SELECT payload, updated_at FROM device_data WHERE device_id=? AND kind='location'",
        (_device["sub"],),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no location reported yet")
    return {"device_id": _device["sub"], "updated_at": row["updated_at"], **json.loads(row["payload"])}


@app.post("/device/usage", status_code=200)
def upload_usage(req: UsagePayload, _device: dict = Depends(device_dep)):
    _upsert_device_data(_device["sub"], "usage", {"apps": req.apps, "note": req.note})
    return {"ok": True}


@app.get("/device/usage")
def my_usage(_device: dict = Depends(device_dep)):
    db = get_db()
    row = db.execute(
        "SELECT payload, updated_at FROM device_data WHERE device_id=? AND kind='usage'",
        (_device["sub"],),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no usage reported yet")
    return {"device_id": _device["sub"], "updated_at": row["updated_at"], **json.loads(row["payload"])}


# ---------------------------------------------------------------------------
# Admin reads of device data (for Telegram /location, /usage)
# ---------------------------------------------------------------------------
@app.get("/admin/devices/{device_id}/location")
def admin_location(device_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    row = db.execute(
        "SELECT payload, updated_at FROM device_data WHERE device_id=? AND kind='location'",
        (device_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no location reported yet")
    return {"device_id": device_id, "updated_at": row["updated_at"], **json.loads(row["payload"])}


@app.get("/admin/devices/{device_id}/locations")
def admin_device_locations(device_id: str,
                           limit: int = Query(default=50, ge=1, le=500),
                           _admin: dict = Depends(admin_dep)):
    """Per-device location history: live flag, pings in the last hour,
    and the newest-first list of recorded pings (with maps_url)."""
    db = get_db()
    dev = db.execute("SELECT live_location_active FROM devices WHERE device_id=?",
                     (device_id,)).fetchone()
    if dev is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    pings_last_hour = db.execute(
        "SELECT COUNT(*) FROM locations WHERE device_id=? AND created_at >= ?",
        (device_id, cutoff),
    ).fetchone()[0]
    rows = db.execute(
        "SELECT id, latitude, longitude, accuracy, timestamp, created_at"
        " FROM locations WHERE device_id=? ORDER BY timestamp DESC, id DESC LIMIT ?",
        (device_id, limit),
    ).fetchall()
    def _iso_ist(value):
        if value is None or value == "":
            return value
        try:
            if isinstance(value, (int, float)):
                dt = datetime.fromtimestamp(int(value) / 1000, timezone.utc)
            else:
                txt = str(value)
                if txt.isdigit():
                    dt = datetime.fromtimestamp(int(txt) / 1000, timezone.utc)
                else:
                    dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(IST).isoformat()
        except Exception:
            return value

    locations = [
        {
            "id": r["id"],
            "latitude": r["latitude"],
            "longitude": r["longitude"],
            "accuracy": r["accuracy"],
            "timestamp": _iso_ist(r["timestamp"]),
            "timestamp_ms": r["timestamp"],
            "maps_url": f"https://maps.google.com/?q={r['latitude']},{r['longitude']}",
        }
        for r in rows
    ]
    return {
        "device_id": device_id,
        "live_location_active": bool(dev[0]),
        "pings_last_hour": int(pings_last_hour),
        "locations": locations,
    }


@app.get("/admin/devices/{device_id}/usage")
def admin_usage(device_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    try:
        row = db.execute(
            "SELECT payload, updated_at FROM device_data WHERE device_id=? AND kind='usage'",
            (device_id,),
        ).fetchone()
        # Bugfix (PR #17): a freshly enrolled device has no usage report yet.
        # Return 200 with an empty apps list instead of 404 so the dashboard
        # header/tab renders cleanly with zero 404 toasts.
        if row is None:
            return {"device_id": device_id, "updated_at": None, "apps": []}
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            payload = {"apps": []}
        payload.setdefault("apps", [])
        return {"device_id": device_id, "updated_at": row["updated_at"], **payload}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Scheduled commands (day/time based LOCK / UNLOCK / STATUS)
# ---------------------------------------------------------------------------
class ScheduleRequest(BaseModel):
    command: Literal["LOCK", "UNLOCK", "STATUS", "LOCATION", "START_LIVE_LOCATION", "STOP_LIVE_LOCATION", "REPORT_USAGE", "REPORT_HEALTH"]
    cron: str = Field(min_length=9, max_length=100,
                      description="5-field cron: minute hour dom month dow (UTC)")


class ScheduleOut(BaseModel):
    schedule_id: str
    device_id: str
    command: str
    cron: str
    enabled: bool
    next_run: str | None
    created_at: str


def _queue_scheduled_command(db: sqlite3.Connection, device_id: str, command: str,
                            actor: str) -> str:
    """Queue a command and audit it; shared by manual + scheduled triggers."""
    now = datetime.now(timezone.utc).isoformat()
    command_id = secrets.token_hex(8)
    db.execute(
        "INSERT INTO commands (command_id, device_id, command, status, created_at)"
        " VALUES (?, ?, ?, 'queued', ?)",
        (command_id, device_id, command, now),
    )
    db.execute(
        "INSERT INTO audit (command_id, device_id, action, actor, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (command_id, device_id, command, actor, now),
    )
    return command_id


@app.post("/admin/devices/{device_id}/schedules", response_model=ScheduleOut, status_code=201)
def create_schedule(device_id: str, req: ScheduleRequest, _admin: dict = Depends(admin_dep)):
    db = get_db()
    row = db.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")
    try:
        nxt = next_run(req.cron)
    except CronError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    schedule_id = secrets.token_hex(8)
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO schedules (schedule_id, device_id, command, cron, enabled, created_at)"
        " VALUES (?, ?, ?, ?, 1, ?)",
        (schedule_id, device_id, req.command, req.cron, now),
    )
    db.commit()
    return ScheduleOut(schedule_id=schedule_id, device_id=device_id, command=req.command,
                      cron=req.cron, enabled=True,
                      next_run=nxt.isoformat(), created_at=now)


@app.get("/admin/devices/{device_id}/schedules", response_model=list[ScheduleOut])
def list_schedules(device_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    rows = db.execute(
        "SELECT schedule_id, device_id, command, cron, enabled, created_at"
        " FROM schedules WHERE device_id = ? ORDER BY created_at DESC",
        (device_id,),
    ).fetchall()
    out = []
    for r in rows:
        try:
            nxt = next_run(r["cron"]).isoformat()
        except CronError:
            nxt = None
        out.append(ScheduleOut(schedule_id=r["schedule_id"], device_id=r["device_id"],
                             command=r["command"], cron=r["cron"], enabled=bool(r["enabled"]),
                             next_run=nxt, created_at=r["created_at"]))
    return out


@app.delete("/admin/devices/{device_id}/schedules/{schedule_id}", status_code=204)
def delete_schedule(device_id: str, schedule_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    cur = db.execute(
        "DELETE FROM schedules WHERE schedule_id = ? AND device_id = ?",
        (schedule_id, device_id),
    )
    db.commit()
    if cur.rowcount == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")


@app.post("/admin/devices/{device_id}/schedules/{schedule_id}/disable", response_model=ScheduleOut)
def disable_schedule(device_id: str, schedule_id: str, _admin: dict = Depends(admin_dep)):
    db = get_db()
    cur = db.execute(
        "UPDATE schedules SET enabled = 0 WHERE schedule_id = ? AND device_id = ?",
        (schedule_id, device_id),
    )
    db.commit()
    if cur.rowcount == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")
    row = db.execute("SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)).fetchone()
    return ScheduleOut(schedule_id=row["schedule_id"], device_id=row["device_id"],
                     command=row["command"], cron=row["cron"], enabled=False,
                     next_run=None, created_at=row["created_at"])
