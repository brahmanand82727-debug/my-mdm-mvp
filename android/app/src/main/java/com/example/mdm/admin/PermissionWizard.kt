package com.example.mdm.admin

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

/**
 * Guided, modular one-button permission setup wizard.
 *
 * Tracks LIVE OS state for the four things MDM needs and drives the user
 * through each missing item sequentially from a single "Setup All Permissions"
 * entry:
 *
 *  1. Foreground location + notifications (runtime permission dialog)
 *  2. Background location ("Allow all the time" -> app settings screen)
 *  3. Usage access (ACTION_USAGE_ACCESS_SETTINGS)
 *  4. Device Admin activation (ADD_DEVICE_ADMIN intent, if inactive)
 *
 * Every check reads the OS live (no cached booleans), so ✅/❌ is current.
 * [setupAll] walks missing items in order, presents each, then re-evaluates
 * until all are satisfied or the flow ends.
 *
 * Usage in an Activity:
 *   val wizard = PermissionWizard(this)
 *   wizard.onStep = { step -> /* show */ }
 *   wizard.onDone = { allOk -> /* refresh */ }
 *   wizard.setupAll()
 */
class PermissionWizard(private val activity: Activity) {

    sealed interface Item {
        val title: String
        val isMissing: Boolean
        /** Launch the UI needed for this item; true if a UI was shown. */
        fun present(): Boolean
    }

    /** 1. Runtime: fine/coarse location + POST_NOTIFICATIONS (Android 13+). */
    class ForegroundRuntime(private val act: Activity) : Item {
        override val title: String get() = "Location (foreground) + notifications"
        override val isMissing: Boolean
            get() = (!hasGranted(act, Manifest.permission.ACCESS_FINE_LOCATION) &&
                    !hasGranted(act, Manifest.permission.ACCESS_COARSE_LOCATION)) ||
                needsNotificationPermission(act)

        override fun present(): Boolean {
            val perms = mutableListOf<String>()
            if (!hasGranted(act, Manifest.permission.ACCESS_FINE_LOCATION) &&
                !hasGranted(act, Manifest.permission.ACCESS_COARSE_LOCATION)
            ) {
                perms += Manifest.permission.ACCESS_FINE_LOCATION
                perms += Manifest.permission.ACCESS_COARSE_LOCATION
            }
            if (needsNotificationPermission(act)) perms += Manifest.permission.POST_NOTIFICATIONS
            if (perms.isEmpty()) return false
            ActivityCompat.requestPermissions(act, perms.toTypedArray(), REQUEST_FOREGROUND)
            return true
        }
    }

    /** 2. Background location: grantable only via the app's settings screen. */
    class BackgroundLocation(private val act: Activity) : Item {
        override val title: String get() = "Background location (Allow all the time)"
        // Uses the CORRECT runtime-permission check (ContextCompat), not AppOps reflection.
        override val isMissing: Boolean
            get() = BackgroundLocationProbe.check(act) != com.example.mdm.admin.PermState.GRANTED

        override fun present(): Boolean {
            if (!isMissing) return false
            act.startActivity(
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:${act.packageName}"))
            )
            return true
        }
    }

    /** 3. Usage access (app-op GET_USAGE_STATS). */
    class UsageAccess(private val act: Activity) : Item {
        override val title: String get() = "Usage access (Usage access settings)"
        // Distinguish "granted but no data" from "granted" so the UI can show
        // GRANTED_NO_DATA instead of a misleading ❌/✅. Treated as "ok to proceed"
        // (access is allowed) but surfaced in status().
        override val isMissing: Boolean
            get() = when (val s = UsageUploader.usageAccessState(act)) {
                com.example.mdm.admin.PermState.DENIED,
                com.example.mdm.admin.PermState.INDETERMINATE -> true
                // GRANTED / GRANTED_NO_DATA: access exists, so not "missing" a grant.
                com.example.mdm.admin.PermState.GRANTED,
                com.example.mdm.admin.PermState.GRANTED_NO_DATA -> false
            }

        override fun present(): Boolean {
            if (!isMissing) return false
            act.startActivity(Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS))
            return true
        }
    }

    /** 4. Device Admin (and a nudge if Device Owner is possible). */
    class DeviceAdmin(private val act: Activity) : Item {
        override val title: String get() = "Device Admin"
        override val isMissing: Boolean get() = !MdmAdminController.isAdminActive(act)

        override fun present(): Boolean {
            if (!isMissing) return false
            act.startActivity(MdmAdminController.adminActivationIntent(act))
            return true
        }
    }

    private val items: List<Item> = listOf(
        ForegroundRuntime(activity),
        BackgroundLocation(activity),
        UsageAccess(activity),
        DeviceAdmin(activity),
    )

    /** Live snapshot for UI. Permission states (not just ❌/✅) are surfaced. */
    fun status(): String = buildString {
        for (it in items) append(if (it.isMissing) "❌ ${it.title}\n" else "✅ ${it.title}\n")
        appendLine()
        appendLine("Usage: ${describeUsage(activity)}")
        appendLine("Background: ${describeBackground(activity)}")
    }

    /** Distinct usage status incl. GRANTED_NO_DATA / INDETERMINATE. */
    private fun describeUsage(activity: Activity): String = when (val s = UsageUploader.usageAccessState(activity)) {
        com.example.mdm.admin.PermState.GRANTED -> "GRANTED"
        com.example.mdm.admin.PermState.GRANTED_NO_DATA -> "GRANTED_NO_DATA (allowed, no usage for today)"
        com.example.mdm.admin.PermState.DENIED -> "DENIED"
        com.example.mdm.admin.PermState.INDETERMINATE -> "INDETERMINATE (could not verify)"
    }

    /** Distinct background status via the runtime-permission check. */
    private fun describeBackground(activity: Activity): String =
        when (BackgroundLocationProbe.check(activity)) {
            com.example.mdm.admin.PermState.GRANTED -> "GRANTED"
            com.example.mdm.admin.PermState.DENIED -> "DENIED"
            com.example.mdm.admin.PermState.INDETERMINATE -> "INDETERMINATE"
            com.example.mdm.admin.PermState.GRANTED_NO_DATA -> "GRANTED_NO_DATA"
        }

    fun missingCount(): Int = items.count { it.isMissing }

    /**
     * Re-reads every item's LIVE state (call from onResume after returning from
     * Settings). Does not open anything; just refreshes the report.
     */
    fun refresh() {
        // Items are lazy-backed; nothing cached, so nothing to invalidate.
        // Provided as an explicit hook for callers that need to re-render.
    }

    var onStep: ((String) -> Unit)? = null
    var onDone: ((Boolean) -> Unit)? = null

    @Volatile private var active = false

    /**
     * Start the guided flow. NON-looping by design: presents the FIRST missing
     * item and returns. It does NOT auto-re-open settings on a timer. The caller
     * (MainActivity) calls [setupAll] again after the user returns from Settings
     * (onResume / button tap), so settings are never re-launched without user
     * interaction and there is no redirect loop.
     */
    fun setupAll() {
        if (active) return
        val missing = items.filter { it.isMissing }
        if (missing.isEmpty()) {
            onStep?.invoke("All permissions active ✅")
            onDone?.invoke(true)
            return
        }
        active = true
        val item = missing.first()
        onStep?.invoke("Setting up: ${item.title}")
        item.present()
        // Do NOT loop here. Wait for the caller to re-invoke after user return.
    }

    /** Call when the user has returned from a settings/dialog screen. */
    fun onReturnedFromSettings() {
        active = false
        // Let the next setupAll() re-evaluate from scratch (fresh live state).
    }

    fun cancel() { active = false }
}

// --- File-private helpers (kept; the class does not own them) ---
private fun hasGranted(activity: Activity, permission: String): Boolean =
    ContextCompat.checkSelfPermission(activity, permission) == PackageManager.PERMISSION_GRANTED

private fun needsNotificationPermission(activity: Activity): Boolean =
    android.os.Build.VERSION.SDK_INT >= 33 &&
        !hasGranted(activity, Manifest.permission.POST_NOTIFICATIONS)

const val REQUEST_FOREGROUND = 1001
