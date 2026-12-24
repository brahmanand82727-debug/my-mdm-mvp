package com.example.mdm.schedule

import android.app.AlarmManager
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.os.Build
import android.util.Log
import com.example.mdm.MainActivity
import com.example.mdm.admin.CommandRunner
import java.util.Calendar

/**
 * Local scheduled lock / status notice.
 *
 * Two layers:
 *  - AlarmManager: fires an exact time (RECORDING the next fire) and wakes the
 *    app to run [ScheduledLockReceiver]. This is what gives the user a real
 *    "Sunday 00:00" schedule.
 *  - The alarm is re-asserted each time the user saves a schedule, and the
 *    receiver re-schedules itself if the schedule is recurring (stored cron-ish
 *    day-of-week + time).
 *
 * Android 14 compliance: every PendingIntent uses FLAG_IMMUTABLE (and
 * FLAG_UPDATE_CURRENT). No mutable pending intents are created anywhere.
 *
 * No hardcoded phone numbers, no SMS parsing.
 */
object ScheduledLock {

    private const val TAG = "ScheduledLock"
    private const val PREFS = "mdm_schedule"
    private const val CHANNEL_ID = "mdm_schedule_channel"
    private const val REQUEST_CODE_BASE = 0x5C01

    // Preference keys
    const val KEY_ENABLED = "enabled"
    const val KEY_DAY_OF_WEEK = "day_of_week"   // Calendar.SUNDAY..SATURDAY
    const val KEY_HOUR = "hour"
    const val KEY_MINUTE = "minute"
    const val KEY_NOTICE_ONLY = "notice_only"

    /** Days of week where 0=Sunday .. 6=Saturday (Android Calendar constants). */
    fun dayIndex(calendarDay: Int): Int = ((calendarDay % 7) + 7) % 7

    fun prefs(context: Context): SharedPreferences =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun isScheduled(context: Context): Boolean = prefs(context).getBoolean(KEY_ENABLED, false)

    fun getDayOfWeek(context: Context): Int = prefs(context).getInt(KEY_DAY_OF_WEEK, Calendar.SUNDAY)

    fun getHour(context: Context): Int = prefs(context).getInt(KEY_HOUR, 0)

    fun getMinute(context: Context): Int = prefs(context).getInt(KEY_MINUTE, 0)

    fun isNoticeOnly(context: Context): Boolean =
        prefs(context).getBoolean(KEY_NOTICE_ONLY, false)

    // ------------------------------------------------------------------ #
    // Channels
    // ------------------------------------------------------------------ #
    fun ensureChannel(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(NotificationManager::class.java)
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Scheduled lock",
                NotificationManager.IMPORTANCE_HIGH,
            ).apply {
                description = "Local reminder triggered by the scheduled lock."
            }
            nm.createNotificationChannel(channel)
        }
    }

    // ------------------------------------------------------------------ #
    // Scheduling
    // ------------------------------------------------------------------ #
    /**
     * Persist and arm a schedule.
     *
     * @param dayOfWeek Calendar.SUNDAY..SATURDAY
     * @param hour 0-23
     * @param minute 0-59
     * @param noticeOnly if true, show a notification/notice instead of locking
     */
    fun schedule(
        context: Context,
        dayOfWeek: Int,
        hour: Int,
        minute: Int,
        noticeOnly: Boolean,
    ): Boolean {
        if (dayOfWeek !in Calendar.SUNDAY..Calendar.SATURDAY) return false
        if (hour !in 0..23 || minute !in 0..59) return false
        ensureChannel(context)
        prefs(context).edit()
            .putBoolean(KEY_ENABLED, true)
            .putInt(KEY_DAY_OF_WEEK, dayOfWeek)
            .putInt(KEY_HOUR, hour)
            .putInt(KEY_MINUTE, minute)
            .putBoolean(KEY_NOTICE_ONLY, noticeOnly)
            .apply()
        armNext(context)
        Log.i(TAG, "Scheduled lock: day=$dayOfWeek $hour:$minute noticeOnly=$noticeOnly")
        return true
    }

    /** Cancel and disarm. */
    fun cancel(context: Context) {
        prefs(context).edit().putBoolean(KEY_ENABLED, false).apply()
        cancelAlarm(context)
        Log.i(TAG, "Scheduled lock cancelled")
    }

    /** Arm the next occurrence of the configured day/time (re-arm after firing). */
    fun armNext(context: Context) {
        val am = context.getSystemService(AlarmManager::class.java)
        val calendar = Calendar.getInstance()
        calendar.set(Calendar.DAY_OF_WEEK, getDayOfWeek(context))
        calendar.set(Calendar.HOUR_OF_DAY, getHour(context))
        calendar.set(Calendar.MINUTE, getMinute(context))
        calendar.set(Calendar.SECOND, 0)
        calendar.set(Calendar.MILLISECOND, 0)

        val now = System.currentTimeMillis()
        if (calendar.timeInMillis <= now) {
            // Next week
            calendar.add(Calendar.WEEK_OF_YEAR, 1)
        }

        val intent = Intent(context, ScheduledLockReceiver::class.java)
        val pending = PendingIntent.getBroadcast(
            context,
            REQUEST_CODE_BASE,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && !am.canScheduleExactAlarms()) {
            // Fall back to inexact (still works; user may need to grant the
            // SCHEDULE_EXACT_ALARM permission via the system settings).
            Log.w(TAG, "Exact alarms not permitted; scheduling inexact")
            am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, calendar.timeInMillis, pending)
        } else {
            am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, calendar.timeInMillis, pending)
        }
        Log.i(TAG, "Armed next fire at ${calendar.time}")
    }

    fun cancelAlarm(context: Context) {
        val intent = Intent(context, ScheduledLockReceiver::class.java)
        val pending = PendingIntent.getBroadcast(
            context,
            REQUEST_CODE_BASE,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        context.getSystemService(AlarmManager::class.java).cancel(pending)
    }

    // ------------------------------------------------------------------ #
    // What to do when the alarm fires (delegated to the receiver)
    // ------------------------------------------------------------------ #
    fun performAction(context: Context): String {
        val noticeOnly = isNoticeOnly(context)
        val result = if (noticeOnly) {
            // Notice-only: show a local notification; do not change device state.
            showNotice(context)
            "NOTICE"
        } else {
            when (val r = CommandRunner.run(context, "LOCK")) {
                is CommandRunner.CommandResult.Success -> {
                    showLockedNotice(context)
                    "LOCKED"
                }
                is CommandRunner.CommandResult.Failure -> {
                    showErrorNotice(context, r.reason)
                    "LOCK_FAILED:${r.reason}"
                }
            }
        }
        // Re-arm for the next week so a recurring schedule survives the fire.
        armNext(context)
        return result
    }

    private fun showNotice(context: Context) = notify(
        context,
        "Scheduled reminder",
        "Your scheduled lock time is approaching/time is now.",
    )

    private fun showLockedNotice(context: Context) = notify(
        context,
        "Device locked",
        "Your device was locked on schedule.",
    )

    private fun showErrorNotice(context: Context, reason: String) = notify(
        context,
        "Scheduled lock failed",
        reason,
    )

    private fun notify(context: Context, title: String, text: String) {
        val nm = context.getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            nm.areNotificationsEnabled()
        ) {
            val intent = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            val pi = PendingIntent.getActivity(
                context,
                REQUEST_CODE_BASE + 1,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                android.app.Notification.Builder(context, CHANNEL_ID)
            } else {
                @Suppress("DEPRECATION")
                android.app.Notification.Builder(context)
            }
            builder
                .setSmallIcon(android.R.drawable.ic_lock_lock)
                .setContentTitle(title)
                .setContentText(text)
                .setContentIntent(pi)
                .setAutoCancel(true)
            try {
                nm.notify(REQUEST_CODE_BASE + 2, builder.build())
            } catch (e: SecurityException) {
                Log.w(TAG, "Notification permission missing: $e")
            }
        }
    }
}
