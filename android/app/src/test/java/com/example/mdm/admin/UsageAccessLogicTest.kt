package com.example.mdm.admin

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * Pure decision-logic tests for the v1.2.3 permission fixes.
 * No Android framework needed (decideUsageAccess / decideBackgroundLocation are
 * Android-free), so these run on the JVM unit test source set in CI.
 */
class UsageAccessLogicTest {

    private fun allowed() = AppOpsRead.Allowed(0) // MODE_ALLOWED
    private fun notAllowed(mode: Int) = AppOpsRead.NotAllowed(mode)

    @Test
    fun allowed_with_data_is_granted() {
        assertEquals(PermState.GRANTED, decideUsageAccess(allowed(), QueryRead.Data(3)))
    }

    @Test
    fun allowed_with_empty_query_is_granted_no_data() {
        // Empty usage data with permission granted must NOT be DENIED.
        assertEquals(PermState.GRANTED_NO_DATA, decideUsageAccess(allowed(), QueryRead.Empty))
    }

    @Test
    fun allowed_with_query_error_is_granted() {
        // AppOps ALLOWED is the definitive positive; a query error is inconclusive about data only.
        assertEquals(PermState.GRANTED, decideUsageAccess(allowed(), QueryRead.Error(null)))
    }

    @Test
    fun notAllowed_ignored_with_data_is_denied() {
        assertEquals(PermState.DENIED, decideUsageAccess(notAllowed(2), QueryRead.Data(5))) // MODE_IGNORED
    }

    @Test
    fun notAllowed_errored_with_data_is_denied() {
        assertEquals(PermState.DENIED, decideUsageAccess(notAllowed(3), QueryRead.Data(5))) // MODE_ERRORED
    }

    @Test
    fun notAllowed_default_with_data_is_indeterminate() {
        // MODE_DEFAULT ambiguous + data present -> INDETERMINATE (no false green/red).
        assertEquals(PermState.INDETERMINATE, decideUsageAccess(notAllowed(1), QueryRead.Data(1))) // MODE_DEFAULT
    }

    @Test
    fun notAllowed_default_with_empty_is_denied() {
        assertEquals(PermState.DENIED, decideUsageAccess(notAllowed(1), QueryRead.Empty))
    }

    @Test
    fun appops_error_with_data_is_indeterminate() {
        // A thrown AppOps read is NOT proof of denial if data is accessible.
        assertEquals(PermState.INDETERMINATE, decideUsageAccess(AppOpsRead.Error(null), QueryRead.Data(2)))
    }

    @Test
    fun appops_error_with_empty_is_denied() {
        assertEquals(PermState.DENIED, decideUsageAccess(AppOpsRead.Error(null), QueryRead.Empty))
    }

    @Test
    fun appops_error_with_query_error_is_denied() {
        assertEquals(PermState.DENIED, decideUsageAccess(AppOpsRead.Error(null), QueryRead.Error(null)))
    }
}

class BackgroundDecisionTest {

    @Test
    fun q_fg_and_bg_granted_is_granted() {
        assertEquals(PermState.GRANTED, decideBackgroundLocation(true, false, true, 29))
    }

    @Test
    fun q_fg_only_not_granted_bg_is_denied() {
        // Foreground must never auto-grant background (Android 10+ "Allow all the time").
        assertEquals(PermState.DENIED, decideBackgroundLocation(true, false, false, 29))
    }

    @Test
    fun q_coarse_fg_bg_granted_is_granted() {
        assertEquals(PermState.GRANTED, decideBackgroundLocation(false, true, true, 29))
    }

    @Test
    fun q_no_fg_is_denied() {
        assertEquals(PermState.DENIED, decideBackgroundLocation(false, false, true, 29))
    }

    @Test
    fun pre29_fg_granted_is_granted() {
        // Pre-Q: foreground location covers background.
        assertEquals(PermState.GRANTED, decideBackgroundLocation(true, false, false, 28))
    }

    @Test
    fun pre29_no_fg_is_denied() {
        assertEquals(PermState.DENIED, decideBackgroundLocation(false, false, false, 28))
    }
}