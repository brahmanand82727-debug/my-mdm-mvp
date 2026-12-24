# MDM MVP

A clean-slate, legitimate Android Device Management MVP:

- **Android client** (Kotlin, `minSdk 26`, `targetSdk 34`) using `DeviceAdminReceiver` +
  `DevicePolicyManager`. Supports **standard Device Admin** (immediate testing) and
  **Device Owner** (fresh/reset devices only).
- **FastAPI backend** with SQLite, device registration + JWT, admin endpoints to queue
  `LOCK` / `UNLOCK` / `STATUS` commands, and a `/health` endpoint.
- **FCM placeholder** service that receives signed JSON commands and executes them via an
  allow-list (`CommandRunner`). No SMS parsing, no hardcoded phone numbers.
- **In-app updater** that reads `version.json` from GitHub Releases, compares `versionCode`,
  downloads the APK, verifies its **SHA-256**, and only then prompts the installer.
- **GitHub Actions CI** (build + tests on cloud runners) and **tag-triggered release**
  workflow with env-backed keystore signing (no secrets in code, no debug fallback).

> This project is a management/asset-tracking tool. Always deploy only on devices you own
> or have explicit written authorization to manage.

## Repository layout

```
my-mdm-mvp/
├── android/                 # Kotlin Android app
│   └── app/src/main/java/com/example/mdm/
│       ├── admin/           # DeviceAdminReceiver, MdmAdminController, CommandRunner
│       ├── fcm/             # MdmFcmService (signed JSON commands)
│       ├── sync/            # MdmSyncWorker (periodic status sync)
│       └── update/          # UpdateChecker (version.json + SHA-256)
├── backend/                 # FastAPI + SQLite + pytest
│   ├── app/{main,db,security}.py
│   └── tests/test_api.py
├── docs/USAGE.md
└── .github/workflows/{ci.yml,release.yml}
```

## Quick start

### 1. Backend (local)

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export MDM_ADMIN_JWT_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000/docs for the interactive API.

Smoke test:

```bash
curl http://localhost:8000/health
```

Register a device (returns a JWT) and queue a command:

```bash
curl -s -X POST localhost:8000/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"device_name":"CPH2665","android_version":"14","sdk_int":34}'

ADMIN_TOKEN=<admin-token-from-your-secret>
curl -s -X POST localhost:8000/admin/devices/<DEVICE_ID>/commands \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"command":"LOCK"}'
```

> Admin tokens are minted out-of-band from `MDM_ADMIN_JWT_SECRET` (see
> `backend/app/security.py::create_access_token` with `scope="admin"`). The MVP ships
> with a CLI helper script; for a production deployment replace with a real admin login.

### 2. Android app (debug build, standard Device Admin)

```bash
cd android
./gradlew :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

Open the app, then:

1. Tap **Activate Device Admin** → confirm in the system dialog.
2. Verify status shows `Device Admin: ACTIVE`.
3. Tap **Lock now** to test `lockNow()`.

Device Owner (optional, fresh/reset device only):

```
adb shell dpm set-device-owner com.example.mdm/.admin.MdmAdminReceiver
```

This fails on a device with existing accounts or an existing device owner — that is
expected. For a device-owner run, use a freshly wiped emulator or a dedicated test device.

### 3. Tests

```bash
cd backend && pytest -q
```

## Continuous integration & releases

- **`.github/workflows/ci.yml`** — on push/PR: runs backend pytest and builds the Android
  debug APK on GitHub-hosted runners (no local Gradle needed).
- **`.github/workflows/release.yml`** — on tag `v*`: runs tests, builds a signed release
  APK (requires repository secrets `KEYSTORE_BASE64`, `KEYSTORE_PASSWORD`, `KEY_ALIAS`,
  `KEY_PASSWORD`), computes `apk-sha256.txt`, generates `version.json`, and uploads
  `app-release.apk`, `apk-sha256.txt`, `version.json` to the GitHub Release.

Required repo secrets for releases (set in **Settings → Secrets and variables → Actions**):

```
KEYSTORE_BASE64     # base64 of the release keystore (.jks)
KEYSTORE_PASSWORD   # keystore password
KEY_ALIAS           # key alias
KEY_PASSWORD        # key password
```

Signing secrets are never committed; if missing, the release workflow fails loudly rather
than producing an unsigned/debug APK.

## In-app updater

The app fetches `https://raw.githubusercontent.com/brahmanand82727-debug/my-mdm-mvp/main/version.json`:

```json
{
  "latest_version": "v1.0.1",
  "version_code": 10001,
  "apk_url": "https://github.com/.../app-release.apk",
  "sha256": "<hex sha256 of app-release.apk>"
}
```

If `version_code` > installed `versionCode`, the APK is downloaded to cache, its SHA-256
is recomputed and compared, and only a match opens the system installer. A mismatch
deletes the file and shows an error — no unverified install is ever prompted.
