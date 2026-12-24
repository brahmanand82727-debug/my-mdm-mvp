#!/usr/bin/env bash
# Assert the built APK's versionCode/versionName are consistent with the
# release.yml version.json mapping: versionCode = MAJOR*10000 + MINOR*100 + PATCH
# derived from versionName.
#
# Usage: scripts/check_version.sh <path/to/app-debug.apk>
set -euo pipefail

APK="${1:-android/app/build/outputs/apk/debug/app-debug.apk}"
if [ ! -f "$APK" ]; then
  echo "::error::APK not found: $APK"
  exit 1
fi

# Extract versionCode and versionName via aapt2/aapt
# Locate aapt2/aapt and echo a FULL PATH. Prefer the SDK build-tools (matches
# the APK's build tools), then cmdline-tools, then PATH.
find_aapt() {
  local root bt ca
  for root in "${ANDROID_HOME:-}" "${ANDROID_SDK_ROOT:-}" "$HOME/Android/Sdk" "/usr/lib/android-sdk"; do
    [ -n "$root" ] || continue
    bt="$(ls -1 "$root"/build-tools/*/aapt2 2>/dev/null | sort -V | tail -1)"
    [ -n "$bt" ] && [ -x "$bt" ] && { echo "$bt"; return; }
    ca="$(ls -1 "$root"/cmdline-tools/*/bin/aapt2 2>/dev/null | sort -V | tail -1)"
    [ -n "$ca" ] && [ -x "$ca" ] && { echo "$ca"; return; }
    ca="$(ls -1 "$root"/cmdline-tools/latest/bin/aapt 2>/dev/null | head -1)"
    [ -n "$ca" ] && [ -x "$ca" ] && { echo "$ca"; return; }
  done
  # last resort: PATH
  if command -v aapt2 >/dev/null 2>&1 && [ -x "$(command -v aapt2)" ]; then command -v aapt2; return; fi
  if command -v aapt >/dev/null 2>&1 && [ -x "$(command -v aapt)" ]; then command -v aapt; return; fi
  return 1
}

AAPT_BIN="$(find_aapt || true)"
if [ -z "$AAPT_BIN" ]; then
  echo "::error::neither aapt nor aapt2 found (checked SDK and PATH)"
  exit 1
fi

if [ -x "$AAPT_BIN" ]; then
  BADGING="$("$AAPT_BIN" dump badging "$APK")"
else
  echo "::error::aapt binary not executable: $AAPT_BIN"
  exit 1
fi

VERSION_CODE="$(printf '%s\n' "$BADGING" | grep -oE "versionCode='[0-9]+'" | head -1 | grep -oE "[0-9]+")"
VERSION_NAME="$(printf '%s\n' "$BADGING" | grep -oE "versionName='[^']+'" | head -1 | sed -E "s/.*'([^']+)'.*/\1/")"

if [ -z "${VERSION_CODE:-}" ] || [ -z "${VERSION_NAME:-}" ]; then
  echo "::error::failed to parse version from $APK"
  printf '%s\n' "$BADGING" | head -5
  exit 1
fi

EXPECTED_CODE="$(python3 - "$VERSION_NAME" <<'PY'
import sys
parts = sys.argv[1].split(".")
while len(parts) < 3:
    parts.append("0")
major, minor, patch = (int(p) for p in parts[:3])
print(major*10000 + minor*100 + patch)
PY
)"

echo "APK: $APK"
echo "versionName=$VERSION_NAME versionCode=$VERSION_CODE expectedCode=$EXPECTED_CODE"

if [ "$VERSION_CODE" != "$EXPECTED_CODE" ]; then
  echo "::error::versionCode mismatch: APK=$VERSION_CODE expected(from $VERSION_NAME)=$EXPECTED_CODE"
  exit 1
fi

echo "OK: versionCode $VERSION_CODE matches versionName $VERSION_NAME"
