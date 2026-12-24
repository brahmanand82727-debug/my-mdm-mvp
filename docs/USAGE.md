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

1. Tap **Check for update** → fetch `version.json` from the **latest GitHub Release**
   (API), falling back to the raw `main` copy if the API is unreachable.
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
2. Create and push a tag `v1.1.0` → `release.yml` builds a signed release APK, computes
   `apk-sha256.txt`, generates `version.json` (`version_code` = MAJOR*10000+MINOR*100+PATCH
   from the tag), and attaches all three to the Release.
3. Confirm the release page contains `app-release.apk`, `apk-sha256.txt`, `version.json`,
   and that `version.json.version_code` matches the APK's `versionCode` (CI enforces this).

## 9. Security notes

- No secrets in code; keystore passwords come from repo secrets/CI env.
- Release builds fail closed if signing secrets are missing (no debug fallback).
- Commands are allow-listed (`LOCK`/`UNLOCK`/`STATUS`); unknown commands are rejected.
- The backend never trusts the client for authorization; admin endpoints require an
  admin-scoped JWT.
- Telegram bot secrets/tokens come from environment variables only
  (`TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`, `TELEGRAM_WEBHOOK_SECRET`);
  none are hardcoded or shipped in the APK. Non-allow-listed users are rejected.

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


---

## 10. Telegram Bot Command Interface (zero-cost remote control)

A Telegram bot lets an allow-listed operator drive the MDM from their phone:
list devices, check status, queue LOCK (one or all), create a daily LOCK
schedule, and clear schedules. The bot runs on the **FastAPI backend**; the
Android side polls the backend for queued commands via `MdmSyncWorker` and
reports results back. No tokens or user IDs are ever stored in the APK or Git.

### 10.1 Bot setup with @BotFather

1. In Telegram, message **@BotFather** → send `/newbot`.
2. Give a display name and a username ending in `bot` (e.g. `my_mdm_bot`).
3. BotFather replies with a **bot token** like `123456789:AA...`. Treat it as a
   password. Do NOT commit it.
4. (Optional) `/setcommands` on the bot to publish the command menu.

### 10.2 Backend environment variables

Set these on the backend host (never in Git):

```
TELEGRAM_BOT_TOKEN=123456789:AA...          # from BotFather
ALLOWED_TELEGRAM_USER_IDS=111111111,222222222  # your Telegram numeric user IDs (comma-separated)
TELEGRAM_WEBHOOK_SECRET=<random-string>       # optional; sent by Telegram as a header
MDM_BASE_URL=http://localhost:8000            # where the bot reaches the MDM API (itself)
```

Get your numeric user ID by messaging **@userinfobot** (or any bot that echoes it).
Only IDs listed in `ALLOWED_TELEGRAM_USER_IDS` can issue commands; everyone else
gets "Not authorized." and is not leaked any data.

### 10.3 Registering the webhook

With the secret configured, register the webhook (Telegram requires HTTPS; use a
managed TLS endpoint, e.g. a reverse proxy or a hosted PaaS):

```
curl -X POST "https://<your-host>/telegram/set-webhook" \
  --data-urlencode "url=https://<your-host>/telegram/webhook"
```

> If your platform doesn't expose a `/set-webhook` helper, set it in the BotFather
> or via `https://api.telegram.org/bot<TOKEN>/setWebhook?url=...`. When
> `TELEGRAM_WEBHOOK_SECRET` is set, Telegram must send the matching
> `X-Telegram-Bot-Api-Secret-Token` header (set via `setWebhook`'s
> `secret_token` parameter).

Polling fallback: if you can't do webhooks, run a long-poll loop calling
`getUpdates` and feeding the same handler; the webhook endpoint is the primary
path implemented here.

### 10.4 Commands

| Command | What it does |
|---|---|
| `/devices` | List registered devices (name, id, status). |
| `/status [device]` | Status for the last/active device (or `?device=<id\|name>`), incl. queued counts and last command. |
| `/lock <device\|all>` | Queue `LOCK` for one device (id/name/substring) or all devices. |
| `/schedule <day> <HH:MM> [device]` | Create a daily `LOCK` schedule for a weekday/time (e.g. `/schedule MON 09:00`). |
| `/clear_schedule <device>` | Delete all active schedules for a device. |

All commands reply in the same chat (two-way). `/lock` and `/schedule` act on the
most recent device when no device is given.

### 10.5 Android side: polling sync worker

- `MdmSyncWorker` (WorkManager, ~15 min min interval) calls `GET /device/commands`
  with the device JWT, executes each command via `CommandRunner` (allow-list
  `LOCK`/`UNLOCK`/`STATUS`), and POSTs the result to
  `POST /device/commands/{id}/result`.
- The device JWT comes from `POST /auth/register` and is stored in
  `ApiConfig` (SharedPreferences). Configure the backend base URL in app settings
  (default emulator/localhost `http://10.0.2.2:8000` / `http://127.0.0.1:8000`).
- Commands the phone cannot execute are reported as `failed` and retried next cycle
  only if the worker returns `retry` (currently per-batch).

### 10.6 Reboot & battery-optimization tips (important for schedules/alarms)

Schedules and alarms are lost/weak across reboots and aggressive battery managers.

- **Reboot persistence:** `BootReceiver` (BOOT_COMPLETED, TIME_SET,
  TIMEZONE_CHANGED) re-arms the schedule from `SharedPreferences` via
  `BootSchedule`. The `RECEIVE_BOOT_COMPLETED` permission is declared and the
  receiver is non-exported. No action needed for normal reboots.
- **Battery optimization (Android 11+):** disable battery optimization for the app:
  Settings → Battery → App battery usage → **Unrestricted** (or "Don't optimize").
- **Oppo / ColorOS (realme, OnePlus):**
  1. Settings → Battery → **Battery optimization** → find the app → **Don't optimize**.
  2. Settings → App → **Auto-start** → enable the app (allow background activity).
  3. Settings → Battery → **App power management** → set the app to **Manage
     manually** / **Allow background activity** (ColorOS).
  4. In the app's notification permission, enable notifications (schedule
     reminders use a high-importance channel).
  5. Some ColorOS builds: "Protect app" / "Lock" the app in the recent-apps view
     to prevent cleanup.
- **Xiaomi/MIUI, Samsung, Huawei:** similar — disable auto-start/background
  restriction and set battery to unrestricted so alarms/receivers fire reliably.
- Exact alarms need the `SCHEDULE_EXACT_ALARM`/alarm access on Android 12+; if
  denied, the app falls back to inexact delivery (still fires, possibly delayed).

### 10.7 Tests

```
cd backend && pytest -q        # includes test_telegram.py (allowlist, secret,
                              # all commands, /clear_schedule DB effect)
cd android && ./gradlew testDebugUnitTest   # includes BootScheduleTest (boot
                                            # re-arm + manifest wiring),
                                            # ApiConfigTest
```
