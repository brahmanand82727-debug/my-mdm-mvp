"""Phase 3 PR A: read-only parent dashboard shell + admin login.

Security notes:
- /auth/admin fails closed when MDM_ADMIN_PASSWORD is unset/empty (503).
- Compares password with hmac.compare_digest; never reuses MDM_ADMIN_JWT_SECRET.
- Issues a short-lived admin JWT (scope=admin, 1h) via create_access_token.
- Rate limits /auth/admin per IP (in-memory, single-process best-effort).
- Security headers scoped to /dashboard and /static/dashboard.
No secrets/passwords/tokens are logged or embedded in static assets.
"""
from __future__ import annotations

import hmac
import os
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .security import create_access_token

STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "dashboard"

router = APIRouter()


class AdminLoginRequest(BaseModel):
    password: str


# --- in-memory per-IP rate limit for /auth/admin (best-effort, single-process) ---
_admin_login_hits: dict[str, list[float]] = {}


def _admin_login_rate_limit() -> int:
    try:
        return max(1, int(os.environ.get("MDM_ADMIN_LOGIN_RATE_LIMIT", "10")))
    except ValueError:
        return 10


def _admin_login_rate_limited(ip: str) -> bool:
    global _admin_login_hits
    now = time.time()
    window = 60.0
    hits = [t for t in _admin_login_hits.get(ip, []) if now - t < window]
    if len(hits) >= _admin_login_rate_limit():
        _admin_login_hits[ip] = hits
        return True
    hits.append(now)
    _admin_login_hits[ip] = hits
    if len(_admin_login_hits) > 1024:
        cutoff = now - window
        _admin_login_hits = {k: [t for t in v if now - t < window] for k, v in _admin_login_hits.items()}
        _admin_login_hits = {k: v for k, v in _admin_login_hits.items() if v}
    return False


def _reset_admin_login_hits() -> None:
    """Test-only helper: clear the in-memory login throttle (in place)."""
    _admin_login_hits.clear()


@router.post("/auth/admin")
async def admin_login(req: AdminLoginRequest, request: Request):
    # Fail closed when no admin password is configured.
    expected = os.environ.get("MDM_ADMIN_PASSWORD") or ""
    if not expected:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "admin login is not configured")

    ip = request.client.host if request.client else "unknown"
    if _admin_login_rate_limited(ip):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "rate limited")

    if not hmac.compare_digest(req.password, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid password")

    token = create_access_token(subject="admin", scope="admin", ttl_minutes=60)
    return JSONResponse(status_code=status.HTTP_200_OK, content={
        "token": token,
        "token_type": "bearer",
        "expires_in": 3600,
    })


@router.get("/dashboard")
async def dashboard():
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dashboard not found")
    return FileResponse(index, media_type="text/html")


def install_dashboard(app) -> None:
    """Mount static dashboard assets and add security headers for dashboard routes."""
    app.mount("/static/dashboard", StaticFiles(directory=str(STATIC_DIR)), name="dashboard-static")

    @app.middleware("http")
    async def _dashboard_security_headers(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/dashboard" or path.startswith("/static/dashboard"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
            )
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response


# Export the reset helper for tests.
__all__ = ["router", "install_dashboard", "_reset_admin_login_hits"]