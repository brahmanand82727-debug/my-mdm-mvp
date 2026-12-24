package com.example.mdm.schedule

import android.content.Context
import android.content.SharedPreferences
import android.util.Log

/**
 * Re-asserts the scheduled lock after a device reboot (BOOT_COMPLETED) and on
 * time-zone/time changes, so a recurring schedule survives reboots.
 *
 * The actual alarm re-arm lives in [ScheduledLock.armNext]; this object holds
 * the pure decision logic so it can be unit-tested without an Android device.
 *
 * No hardcoded phone numbers, no SMS parsing.
 */
object BootSchedule {

    private const val TAG = "BootSchedule"

    /** True when a schedule is enabled AND still needs re-arming after boot. */
    fun shouldReArm(context: Context): Boolean {
        val prefs = ScheduledLock.prefs(context)
        if (!prefs.getBoolean(ScheduledLock.KEY_ENABLED, false)) {
            Log.d(TAG, "no enabled schedule; nothing to re-arm")
            return false
        }
        return true
    }

    /** Pure decision, testable without a Context. */
    fun shouldReArmFromPrefs(enabled: Boolean): Boolean = enabled

    /**
     * Handle BOOT_COMPLETED (and TIME_SET/TIMEZONE_CHANGED): if a schedule is
     * enabled, re-arm the next alarm. Safe to call repeatedly (armNext is
     * idempotent via the same PendingIntent request code).
     */
    fun onBoot(context: Context) {
        if (!shouldReArm(context)) return
        ScheduledLock.armNext(context)
        Log.i(TAG, "re-armed schedule after boot")
    }
}
