package com.example.mdm.admin

/**
 * Pure, Android-free decision logic for Usage Access and Background Location.
 * No Android/framework imports -> unit-testable on the JVM with plain fakes.
 * The Android adapters (PermissionChecks.kt) feed these functions real OS state.
 */

/** Outcome of a permission check. Kept separate from "is there data to show". */
enum class PermState {
    GRANTED,            // permission/access definitely allowed
    DENIED,             // definitely not allowed
    INDETERMINATE,      // AppOps and supplementary check disagree, or check errored
    GRANTED_NO_DATA,    // access allowed but no usage data for the requested interval
}

// AppOps mode constants (mirrored from AppOpsManager; kept here for purity).
internal const val APP_OPS_MODE_ALLOWED = 0
internal const val APP_OPS_MODE_DEFAULT = 1
internal const val APP_OPS_MODE_IGNORED = 2
internal const val APP_OPS_MODE_ERRORED = 3

/** Raw outcome of reading the GET_USAGE_STATS app-op for this app. */
sealed interface AppOpsRead {
    data class Allowed(val mode: Int) : AppOpsRead
    data class NotAllowed(val mode: Int) : AppOpsRead
    data class Error(val cause: Throwable?) : AppOpsRead
}

/** Raw outcome of the supplementary UsageStatsManager query for the interval. */
sealed interface QueryRead {
    /** At least one package had usage/foreground events in the interval. */
    data class Data(val packageCount: Int) : QueryRead
    /** Query succeeded but returned nothing usable for the interval. */
    data object Empty : QueryRead
    /** Query threw / was unavailable — inconclusive. */
    data class Error(val cause: Throwable?) : QueryRead
}

/**
 * Pure decision combining AppOps result + supplementary query result into a
 * [PermState], per the v1.2.3 rules:
 *  - MODE_ALLOWED is the definitive positive -> GRANTED, or GRANTED_NO_DATA when
 *    the supplementary query is empty (empty is inconclusive about DATA, not about
 *    permission).
 *  - MODE_DEFAULT / MODE_IGNORED / MODE_ERRORED are NOT granted. If the supplementary
 *    query returned real data while AppOps is MODE_DEFAULT (ambiguous), report
 *    INDETERMINATE rather than a false green/red.
 *  - An AppOps ERROR/throw is not proof of denial on its own: data present ->
 *    INDETERMINATE, else DENIED.
 *  - Never treat a non-exception, non-ALLOWED mode as granted.
 */
fun decideUsageAccess(appOps: AppOpsRead, query: QueryRead): PermState = when (appOps) {
    is AppOpsRead.Error -> when (query) {
        is QueryRead.Data -> PermState.INDETERMINATE
        else -> PermState.DENIED
    }
    is AppOpsRead.NotAllowed -> when (appOps.mode) {
        APP_OPS_MODE_DEFAULT -> when (query) {
            is QueryRead.Data -> PermState.INDETERMINATE
            else -> PermState.DENIED
        }
        else -> PermState.DENIED // IGNORED / ERRORED / unknown mode
    }
    is AppOpsRead.Allowed -> when (query) {
        is QueryRead.Data -> PermState.GRANTED
        is QueryRead.Empty -> PermState.GRANTED_NO_DATA
        is QueryRead.Error -> PermState.GRANTED // permission granted; data query inconclusive
    }
}

/**
 * Pure background-location decision. Background requires a foreground location
 * permission AND the ACCESS_BACKGROUND_LOCATION runtime permission; foreground
 * alone never implies background (Android 10+ "Allow all the time" is separate).
 * Pre-Q (<29): foreground location covers background.
 */
fun decideBackgroundLocation(
    fineGranted: Boolean,
    coarseGranted: Boolean,
    backgroundPermissionGranted: Boolean,
    sdkInt: Int,
): PermState {
    val fgGranted = fineGranted || coarseGranted
    if (sdkInt < 29) {
        return if (fgGranted) PermState.GRANTED else PermState.DENIED
    }
    return when {
        !fgGranted -> PermState.DENIED
        backgroundPermissionGranted -> PermState.GRANTED
        else -> PermState.DENIED
    }
}