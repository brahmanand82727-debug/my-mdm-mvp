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

import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .db import init_db, get_db
from .security import create_access_token, decode_token, hash_password, verify_password

ALLOWED_COMMANDS = {"LOCK", "UNLOCK", "STATUS"}

app = FastAPI(title="MDM MVP API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)

init_db()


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


class CommandRequest(BaseModel):
    command: Literal["LOCK", "UNLOCK", "STATUS"]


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


@app.post("/auth/register", response_model=RegisterResponse)
def register(req: RegisterRequest):
    db = get_db()
    device_id = secrets.token_hex(8)
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO devices (device_id, device_name, android_version, model, first_seen, last_seen, status)"
        " VALUES (?, ?, ?, ?, ?, ?, 'registered')",
        (device_id, req.device_name, req.android_version, req.model, now, now),
    )
    db.commit()

    token = create_access_token(subject=device_id, scope="device", ttl_minutes=60 * 24 * 365)
    return RegisterResponse(device_id=device_id, token=token, expires_in=60 * 24 * 365 * 60)


@app.post("/admin/devices/{device_id}/commands", response_model=CommandResponse, status_code=202)
def queue_command(device_id: str, req: CommandRequest, _admin: dict = Depends(admin_dep)):
    db = get_db()
    row = db.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "device not found")

    command_id = secrets.token_hex(8)
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO commands (command_id, device_id, command, status, created_at)"
        " VALUES (?, ?, ?, 'queued', ?)",
        (command_id, device_id, req.command, now),
    )
    db.execute(
        "INSERT INTO audit (command_id, device_id, action, actor, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (command_id, device_id, req.command, "admin", now),
    )
    db.commit()
    return CommandResponse(command_id=command_id, device_id=device_id, command=req.command,
                          status="queued", created_at=now)


@app.get("/admin/devices", response_model=list[DeviceOut])
def list_devices(_admin: dict = Depends(admin_dep)):
    db = get_db()
    rows = db.execute(
        "SELECT device_id, device_name, android_version, model, last_seen, status FROM devices ORDER BY last_seen DESC"
    ).fetchall()
    return [DeviceOut(**dict(r)) for r in rows]
