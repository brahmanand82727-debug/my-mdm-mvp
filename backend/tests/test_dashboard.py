"""Tests for Phase 3 PR A: read-only dashboard shell + /auth/admin + security headers.

Temp SQLite DBs via tmp_path only; zero prod DB access.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "test-secret-not-for-production")

from app.main import app  # noqa: E402


def _make_client(tmp_path, monkeypatch):
    import app.db as db_mod
    import app.dashboard as dash_mod
    db_mod.DB_PATH = tmp_path / "test.db"
    monkeypatch.setenv("MDM_DB_PATH", str(tmp_path / "test.db"))
    db_mod.init_db()
    dash_mod._reset_admin_login_hits()
    return TestClient(app)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _make_client(tmp_path, monkeypatch) as c:
        yield c


def _login(client, pw="correct-horse-battery"):
    return client.post("/auth/admin", json={"password": pw})


def test_01_dashboard_and_static_serve(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "<html" in r.text.lower()

    js = client.get("/static/dashboard/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers.get("content-type", "")

    css = client.get("/static/dashboard/styles.css")
    assert css.status_code == 200
    assert "css" in css.headers.get("content-type", "")


def _check_headers(r):
    assert "content-security-policy" in r.headers
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


def test_02_security_headers_on_dashboard_and_static(client):
    _check_headers(client.get("/dashboard"))
    _check_headers(client.get("/static/dashboard/app.js"))
    _check_headers(client.get("/static/dashboard/styles.css"))


def test_03_auth_admin_fail_closed_and_codes(client, monkeypatch):
    # No password configured -> 503
    monkeypatch.delenv("MDM_ADMIN_PASSWORD", raising=False)
    assert _login(client, "anything").status_code == 503

    # Set password
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "correct-horse-battery")

    # Wrong password -> 401
    assert _login(client, "wrong-password").status_code == 401

    # Valid password -> 200 with admin JWT, expires_in 3600
    ok = _login(client, "correct-horse-battery")
    assert ok.status_code == 200
    body = ok.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 3600
    assert "token" in body

    # Token grants access to all read-only admin endpoints
    h = {"Authorization": f"Bearer {body['token']}"}
    assert client.get("/admin/overview", headers=h).status_code == 200
    assert client.get("/admin/devices", headers=h).status_code == 200
    assert client.get("/admin/audit", headers=h).status_code == 200
    assert client.get("/admin/system-health", headers=h).status_code == 200


def test_04_auth_admin_rate_limit_429(client, monkeypatch):
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("MDM_ADMIN_LOGIN_RATE_LIMIT", "3")
    import app.dashboard as dash_mod
    dash_mod._reset_admin_login_hits()
    for _ in range(3):
        assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429


def test_05_auth_gating_admin_endpoints(client):
    # No token -> 401 on admin data endpoints
    for path in ["/admin/overview", "/admin/devices", "/admin/audit", "/admin/system-health"]:
        assert client.get(path).status_code == 401

    # Device-scope token -> 403 on admin endpoints
    dev = client.post("/auth/register", json={"device_name": "gate-phone"}).json()
    h = {"Authorization": f"Bearer {dev['token']}"}
    assert client.get("/admin/overview", headers=h).status_code == 403


def test_06_xss_safety_and_static_no_html_sinks(client, monkeypatch):
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "pw")
    login = _login(client, "pw")
    assert login.status_code == 200
    h = {"Authorization": f"Bearer {login.json()['token']}"}

    # Device name with script is returned as plain JSON string (not executed/HTML)
    evil = '<script>alert(1)</script>'
    dev = client.post("/auth/register", json={"device_name": evil}).json()
    assert dev["token"]
    devices = client.get("/admin/devices", headers=h).json()
    assert isinstance(devices, list)
    assert any(evil in d["device_name"] for d in devices)  # plain string, intact

    # Static check: app.js contains zero HTML-injection sinks
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text()
    lowered = js.lower()
    for sink in ("innerhtml", "outerhtml", "document.write"):
        assert sink not in lowered, f"found sink: {sink}"


# ---------------------------------------------------------------------------
# PR B: quick controls (static audit + end-to-end API flow)
# ---------------------------------------------------------------------------

def test_07_static_audit_index_and_js_no_sinks_or_inline_handlers():
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text().lower()
    html = (ROOT / "backend" / "static" / "dashboard" / "index.html").read_text().lower()
    for sink in ("innerhtml", "outerhtml", "document.write"):
        assert sink not in js, f"app.js sink: {sink}"
        assert sink not in html, f"index.html sink: {sink}"
    # no inline event handler attributes (CSP script-src 'self' blocks them)
    assert "onclick=" not in js and "onclick=" not in html
    assert "onerror=" not in html


def test_08_e2e_quick_controls_flow(client, monkeypatch):
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "pw")
    login = _login(client, "pw")
    assert login.status_code == 200
    h = {"Authorization": f"Bearer {login.json()['token']}"}

    dev = client.post("/auth/register", json={"device_name": "ctrl-phone"}).json()
    did = dev["device_id"]

    # LOCK -> 202
    r = client.post(f"/admin/devices/{did}/commands", json={"command": "LOCK"}, headers=h)
    assert r.status_code == 202, r.text
    # UNLOCK -> 202
    r = client.post(f"/admin/devices/{did}/commands", json={"command": "UNLOCK"}, headers=h)
    assert r.status_code == 202, r.text

    # Revoke -> 200, status becomes revoked, audit entry appears
    r = client.post(f"/admin/devices/{did}/revoke", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") == "revoked" or body.get("device_id") == did

    devices = client.get("/admin/devices", headers=h).json()
    row = next(d for d in devices if d["device_id"] == did)
    assert row["status"] == "revoked"

    audit = client.get("/admin/audit?limit=50&offset=0", headers=h).json()
    actions = [a.get("action") for a in audit.get("items", [])]
    # revoke and approve should be recorded (we revoke next, then approve)
    assert "revoke" in actions or any("revoke" in str(a).lower() for a in actions)

    # Approve -> 200, status becomes approved, audit entry appears
    r = client.post(f"/admin/devices/{did}/approve", headers=h)
    assert r.status_code == 200, r.text

    devices = client.get("/admin/devices", headers=h).json()
    row = next(d for d in devices if d["device_id"] == did)
    assert row["status"] == "approved"

    audit = client.get("/admin/audit?limit=50&offset=0", headers=h).json()
    actions = [a.get("action") for a in audit.get("items", [])]
    assert any("approve" in str(a).lower() for a in actions)


def test_09_write_endpoints_auth_rejection(client, monkeypatch):
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "pw")
    # unauthenticated -> 401 on all three write endpoints
    dev = client.post("/auth/register", json={"device_name": "authz-phone"}).json()
    did = dev["device_id"]
    for path, body in [
        (f"/admin/devices/{did}/commands", {"command": "LOCK"}),
        (f"/admin/devices/{did}/revoke", None),
        (f"/admin/devices/{did}/approve", None),
    ]:
        r = client.post(path, json=body) if body is not None else client.post(path)
        assert r.status_code == 401, (path, r.status_code)

    # device-scope token -> 403 on all three write endpoints
    h = {"Authorization": f"Bearer {dev['token']}"}
    for path, body in [
        (f"/admin/devices/{did}/commands", {"command": "LOCK"}),
        (f"/admin/devices/{did}/revoke", None),
        (f"/admin/devices/{did}/approve", None),
    ]:
        r = client.post(path, json=body, headers=h) if body is not None else client.post(path, headers=h)
        assert r.status_code == 403, (path, r.status_code)


def test_10_system_health_schema_matches_appjs(client, monkeypatch):
    """Regression: app.js renderHealth must read keys that /admin/system-health returns.

    The backend telegram block exposes `stuck_processing_count` (telegram_runtime.health),
    NOT `stuck_processing`. app.js previously read the wrong key and rendered `undefined`.
    This pins the schema↔client contract so it cannot regress.
    """
    monkeypatch.setenv("MDM_ADMIN_PASSWORD", "pw")
    token = _login(client, "pw").json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    r = client.get("/admin/system-health", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    tg = body.get("telegram", {})
    # keys the backend actually returns (and app.js reads):
    assert "stuck_processing_count" in tg, tg.keys()
    assert "configured_mode" in tg and "runtime_state" in tg and "remote_webhook_status" in tg
    # app.js must reference the correct key, not the old misspelled one
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text()
    assert "stuck_processing_count" in js
    assert "telegram.stuck_processing," not in js  # the buggy read must be gone


def test_09_apple_bento_dashboard_static_tokens():
    """PR #16: Apple Clean Bento modular dashboard static structure."""
    js = (ROOT / "backend" / "static" / "dashboard" / "app.js").read_text()
    css = (ROOT / "backend" / "static" / "dashboard" / "styles.css").read_text()
    html = (ROOT / "backend" / "static" / "dashboard" / "index.html").read_text()
    # Bento/light theme + modular tabs + module slots + live track + usage bars.
    for token in ("kpi-strip", "device-card", "tab-bar", "module-placeholder",
                  "usage-row", "live-track", "pings-counter", "controls-bar"):
        assert token in js or token in css or token in html, token
    for token in ("tab-live", "tab-usage", "tab-audit", "camera", "audio", "video", "calls"):
        assert token in html, token
    # Apple clean canvas + card styling present.
    assert "#f5f5f7" in css and "#ffffff" in css
    assert "border-radius: var(--radius)" in css
    # No HTML sinks or inline handlers introduced.
    for sink in ("innerhtml", "outerhtml", "document.write"):
        assert sink not in js.lower() and sink not in html.lower(), sink
    assert "onclick=" not in js.lower() and "onclick=" not in html.lower()
