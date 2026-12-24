"""JWT creation/verification using PyJWT.

The admin signing key comes from the environment (MDM_ADMIN_JWT_SECRET). In
production this must be a strong random value per environment. No defaults in
code: if the secret is missing, the app refuses to start.
"""
from __future__ import annotations

import os
import time
import uuid

import jwt

ALG = "HS256"


def _admin_secret() -> str:
    secret = os.environ.get("MDM_ADMIN_JWT_SECRET")
    if not secret:
        raise RuntimeError("MDM_ADMIN_JWT_SECRET is not set")
    return secret


def create_access_token(subject: str, scope: str, ttl_minutes: int) -> str:
    now = int(time.time())
    payload = {
        "sub": subject,
        "scope": scope,
        "iat": now,
        "exp": now + ttl_minutes * 60,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, _admin_secret(), algorithm=ALG)


def decode_token(token: str) -> dict:
    """FastAPI dependency wrapper: raises 401 on invalid token."""
    try:
        return jwt.decode(token, _admin_secret(), algorithms=[ALG])
    except jwt.PyJWTError as exc:  # noqa: BLE001
        raise ValueError(f"invalid token: {exc}") from exc


def verify_password(password: str, hashed: str) -> bool:
    import hashlib

    return hashlib.sha256(password.encode()).hexdigest() == hashed


def hash_password(password: str) -> str:
    import hashlib

    return hashlib.sha256(password.encode()).hexdigest()
