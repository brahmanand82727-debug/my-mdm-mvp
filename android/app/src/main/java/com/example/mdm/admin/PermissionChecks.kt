package com.example.mdm.admin

import android.os.Build

/**
 * Android adapters for the pure decision logic in [UsageAccessLogic].
 *
 * The v1.2.2 false negatives came from reflecting on hidden AppOps methods
 * (`checkOpNoThrow`) and from conflating "permission granted" with "has data".
 * Here:
 *  - AppOps is read through the PUBLIC overload set (2-arg then 3-arg) and the
 *    raw mode is logged; errors are surfaced, never coerced to "allowed".
 *  - UsageStatsManager is a SUPPLEMENTARY capability check; empty != denied.
 *  - Background location uses ContextCompat.checkSelfPermission (runtime
 *    permission), not AppOps reflection.
 * Decisions are made by the pure functions in UsageAccessLogic.kt.
 */

/** Reads the real GET_USAGE_STATS app-op for [packageName] with the supplied
 *  AppOpsManager. Tries the public 2-arg (op, package) self overload, then the
 *  public 3-arg (op, uid, package) overload. Never silently treats an error as
 *  allowed. */
object UsageAccessProbe {
    private const val TAG = "PermissionChecks"

    internal fun readWith(ops: android.app.AppOpsManager, packageName: String, uid: Int): AppOpsRead {
        val opStr = android.app.AppOpsManager.OPSTR_GET_USAGE_STATS
        // Preferred public 2-arg form: checkOpNoThrow(String op, String packageName)
        val mode2 = runCatching {
            ops.javaClass.getMethod(
                "checkOpNoThrow",
                String::class.java,
                String::class.java,
            ).invoke(ops, opStr, packageName) as Int
        }.getOrNull()

        if (mode2 != null) {
            android.util.Log.i(TAG, "usage appOps mode2=$mode2 pkg=$packageName (sdk=${Build.VERSION.SDK_INT})")
            return toAppOpsRead(mode2)
        }
        // Fallback public 3-arg form: checkOpNoThrow(String op, int uid, String package)
        val mode3 = runCatching {
            ops.javaClass.getMethod(
                "checkOpNoThrow",
                String::class.java,
                Int::class.javaPrimitiveType,
                String::class.java,
            ).invoke(ops, opStr, uid, packageName) as Int
        }.getOrNull()

        if (mode3 != null) {
            android.util.Log.i(TAG, "usage appOps mode3=$mode3 pkg=$packageName uid=$uid (sdk=${Build.VERSION.SDK_INT})")
            return toAppOpsRead(mode3)
        }
        android.util.Log.w(TAG, "usage appOps: no readable overload (sdk=${Build.VERSION.SDK_INT})")
        return AppOpsRead.Error(null)
    }

    private fun toAppOpsRead(mode: Int): AppOpsRead = when (mode) {
        android.app.AppOpsManager.MODE_ALLOWED -> AppOpsRead.Allowed(mode)
        else -> AppOpsRead.NotAllowed(mode) // DEFAULT / IGNORED / ERRORED / other
    }
}

/** Supplementary UsageStatsManager capability check for [startMillis]..[endMillis]. */
object UsageQueryProbe {
    private const val TAG = "PermissionChecks"

    /** Returns Data/Empty/Error; never throws. Empty is inconclusive about permission. */
    fun query(context: android.content.Context, startMillis: Long, endMillis: Long): QueryRead {
        val mgr = runCatching { context.getSystemService(android.app.usage.UsageStatsManager::class.java) }
            .getOrNull()
            ?: return QueryRead.Error(null)

        val result = runCatching {
            val events = mgr.queryEvents(startMillis, endMillis)
            val evt = android.app.usage.UsageEvents.Event()
            var count = 0
            while (events.hasNextEvent()) {
                events.getNextEvent(evt)
                when (evt.eventType) {
                    android.app.usage.UsageEvents.Event.ACTIVITY_RESUMED,
                    android.app.usage.UsageEvents.Event.ACTIVITY_PAUSED,
                    -> if (evt.packageName != null) count++
                }
            }
            count
        }

        return if (result.isSuccess) {
            val count = result.getOrNull() ?: 0
            if (count > 0) QueryRead.Data(count) else QueryRead.Empty
        } else {
            QueryRead.Error(result.exceptionOrNull())
        }
    }
}

/** Background location via the runtime permission (ContextCompat), NOT AppOps. */
object BackgroundLocationProbe {
    private const val TAG = "PermissionChecks"

    fun check(context: android.content.Context): PermState {
        val fine = androidx.core.content.ContextCompat.checkSelfPermission(
            context, android.Manifest.permission.ACCESS_FINE_LOCATION,
        ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        val coarse = androidx.core.content.ContextCompat.checkSelfPermission(
            context, android.Manifest.permission.ACCESS_COARSE_LOCATION,
        ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        val bg = androidx.core.content.ContextCompat.checkSelfPermission(
            context, android.Manifest.permission.ACCESS_BACKGROUND_LOCATION,
        ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        val state = decideBackgroundLocation(fine, coarse, bg, Build.VERSION.SDK_INT)
        android.util.Log.i(
            TAG,
            "backgroundLocation: sdk=${Build.VERSION.SDK_INT} fine=$fine coarse=$coarse bgPerm=$bg -> $state",
        )
        return state
    }
}

/** Convenience: probe usage access for a Context over a local-midnight->now interval. */
object UsageAccess {
    /** Today, local timezone, from local midnight to now. */
    fun todayStartMillis(now: Long = System.currentTimeMillis()): Long {
        val cal = java.util.Calendar.getInstance()
        cal.set(java.util.Calendar.HOUR_OF_DAY, 0)
        cal.set(java.util.Calendar.MINUTE, 0)
        cal.set(java.util.Calendar.SECOND, 0)
        cal.set(java.util.Calendar.MILLISECOND, 0)
        return cal.timeInMillis
    }

    fun check(context: android.content.Context, startMillis: Long, endMillis: Long): PermState {
        val pkg = context.packageName
        val uid = android.os.Process.myUid()
        val ops = context.getSystemService(android.app.AppOpsManager::class.java)
            ?: run {
                android.util.Log.w("PermissionChecks", "usageAccess: AppOpsManager unavailable")
                return PermState.DENIED
            }
        val appOps = UsageAccessProbe.readWith(ops, pkg, uid)
        val query = UsageQueryProbe.query(context, startMillis, endMillis)
        val state = decideUsageAccess(appOps, query)
        android.util.Log.i(
            "PermissionChecks",
            "usageAccess: sdk=${Build.VERSION.SDK_INT} pkg=$pkg appOps=$appOps query=$query -> $state",
        )
        return state
    }
}