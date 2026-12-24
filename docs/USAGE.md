# USAGE — MDM MVP

Step-by-step setup and operation guide.

## 1. Prerequisites

- Python 3.11+ (backend), JDK 17 (Android), Android SDK, `adb`.
- Target test device: `192.168.1.8:5555`.
- Do **not** touch `192.168.1.15:5555` or `192.168.1.4:5555` in this project.

## 2. Backend (local run)

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export MDM_ADMIN_JWT_SECRET="change-me-to-a-long-random-string"
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

- `GET /health` → `{"status":"ok", ...}`
- `POST /auth/register` → creates a device row and returns a device JWT.
- `GET /admin/devices` → list devices (admin JWT required).
- `POST /admin/devices/{device_id}/commands` → queue `LOCK`/`UNLOCK`/`STATUS` (202).

Mint an admin token (offline helper):

```bash
cd backend
python3 - <<'PY'
import os
os.environ.setdefault("MDM_ADMIN_JWT_SECRET", "change-me-to-a-long-random-string")
from app.security import create_access_token
print(create_access_token("admin", "admin", 60 * 60))
PY
```

Run the test suite:

```bash
cd backend && pytest -q
```

## 3. Android: build & install (debug)

```bash
cd android
./gradlew :app:assembleDebug
adb -s 192.168.1.8:5555 install -r app/build/outputs/apk/debug/app-debug.apk
```

## 4. Standard Device Admin testing on 192.168.1.8:5555

1. Confirm the device is online and clean:
   ```
   adb -s 192.168.1.8:5555 devices -l
   adb -s 192.168.1.8:5555 shell dumpsys device_policy | grep -iE "Device Owner|Enabled Device Admins"
   ```
2. Install the debug APK (step 3) and launch it.
3. Tap **Activate Device Admin** → system dialog → activate.
4. The status area should show `Device Admin: ACTIVE`.
5. Tap **Lock now** → the device locks via `DevicePolicyManager.lockNow()`.
6. Tap **Refresh status** to re-read `admin_active` / `device_owner` / device info.

> Device Owner requires a fresh/reset device with no accounts. On a device with existing
> accounts, `dpm set-device-owner` will fail — expected. Use standard Device Admin first.

## 5. Fresh-device Device Owner enrollment

```bash
# On a freshly factory-reset device (no accounts):
adb shell dpm set-device-owner com.example.mdm/.admin.MdmAdminReceiver
```

- Only succeeds when the device has **no accounts** and **no existing device owner**.
- The app's **Try Device Owner** button attempts the same via
  `DevicePolicyManager.createAdminActivationIntent`; it reports failure if the device is
  not eligible (expected on 192.168.1.8).
- Verify: `adb shell dpm list-owners` (or `dumpsys device_policy | grep -i "Device Owner"`).

## 6. Firebase Cloud Messaging (placeholder)

1. Create a Firebase project and add an Android app with package `com.example.mdm`.
2. Download `google-services.json` and place it at `android/app/google-services.json`.
3. Add the Firebase Messaging dependency (already in `libs.versions.toml`).
4. In the Firebase console, send a test data message with key `command` and value `LOCK`.
5. The app executes the allow-listed command and logs the result.

The backend should mint FCM messages with a server signature/nonce when wired end-to-end.
This MVP ships the FCM receive path as a verified placeholder; no SMS parsing is performed
anywhere.

## 7. How the in-app updater works

1. Tap **Check for update** → `GET` `version.json` from the `main` branch.
2. If `version_code` ≤ installed `versionCode` → "Up to date".
3. Otherwise download `apk_url` to cache and compute SHA-256.
4. Compare with `sha256`. On mismatch → delete APK, show error (no prompt).
5. On match → launch the system package installer (`ACTION_VIEW` with
   `application/vnd.android.package-archive`).
6. The user must allow "install unknown apps" for the app/provider once.

The release workflow writes `version.json` alongside the APK and uploads all three to the
GitHub Release, so the checksum always matches the published artifact.

## 8. CI / release checklist

1. Push to `main` → `ci.yml` runs backend pytest + Android debug build on GitHub runners.
2. Create and push a tag `v1.0.0` → `release.yml` builds a signed release APK, computes
   `apk-sha256.txt`, generates `version.json`, and attaches all three to the Release.
3. Confirm the release page contains `app-release.apk`, `apk-sha256.txt`, `version.json`.

## 9. Security notes

- No secrets in code; keystore passwords come from repo secrets/CI env.
- Release builds fail closed if signing secrets are missing (no debug fallback).
- Commands are allow-listed (`LOCK`/`UNLOCK`/`STATUS`); unknown commands are rejected.
- The backend never trusts the client for authorization; admin endpoints require an
  admin-scoped JWT.

---

## 7. Timed / Scheduled Lock (new)

You can lock (or just remind) a device on a recurring schedule from two sides:
the app itself (local schedule) and the backend (cron-driven LOCK command).

### 7.1 Local schedule on the Android app

1. Open the app and reach the **Scheduled lock** section.
2. Pick the day (e.g. **Sunday**) and the time (e.g. **00:00**).
3. Tap **Set scheduled lock** (saves the day/time and arms the next occurrence).
   - The alarm fires via `AlarmManager` (exact when permitted, otherwise inexact).
   - Every `PendingIntent` uses `FLAG_IMMUTABLE` (Android 14 compliance).
4. To cancel: tap **Clear schedule**. This un-arms the alarm and disables the
   schedule. There is also a manual **unlock** command (see §6) to immediately
   release a lock from the admin console.
5. The current schedule is shown under "Scheduled lock" until you clear it.

Notes:
- The receiver re-arms itself each time it fires, so a daily/weekly recurrence
  keeps running.
- If the phone's battery optimization suppresses exact alarms, Android falls
  back to inexact delivery; the schedule still fires at the next allowed window.
- A "reminder only" mode is supported in code but the UI defaults to a real
  device lock (`LOCK`) for safety.

### 7.2 Backend scheduled command (cron / APScheduler compatible)

Optional server-side trigger that queues a `LOCK` (or `UNLOCK`/`STATUS`) for a
device at a specific day/time. Cron syntax is 5 fields:
`minute hour day-of-month month day-of-week`, using UTC. Day names
(`MON`, `TUE`, …) and steps (`*/15`) are accepted.

Create a schedule:

```
curl -X POST "https://<host>/admin/devices/<device_id>/schedules" \
  -H "Authorization: Bearer <ADMIN_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"command":"LOCK","cron":"0 0 * * 0"}'
```

- `0 0 * * 0` = every Sunday 00:00 UTC.
- Response is `201` with the schedule and its `next_run` (UTC ISO-8601).
- Invalid cron or a command outside `LOCK`/`UNLOCK`/`STATUS` returns `422`.

List schedules:

```
GET /admin/devices/<device_id>/schedules
```

Disable a schedule (stops firing, keeps the row):

```
POST /admin/devices/<device_id>/schedules/<schedule_id>/disable
```

Delete it entirely:

```
DELETE /admin/devices/<device_id>/schedules/<schedule_id>
```

The scheduler uses a stdlib 5-field matcher (`backend/app/scheduler.py`); the
stored cron string is portable to APScheduler's `CronTrigger` if you prefer
APScheduler for the actual firing loop. This MVP queues the command on the next
matching boundary via the API surface; for continuous background firing, run a
small worker that polls due schedules and calls the existing
`POST /admin/devices/{id}/commands` (LOCK) endpoint.

### 7.3 Backend tests for schedules

```
cd backend
pytest -q
```

Includes coverage for: create/list/disable/delete schedules, validation of
cron and command allow-list, admin auth, and `next_run` calculations.
