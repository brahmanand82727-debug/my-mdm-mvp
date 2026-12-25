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
        override val isMissing: Boolean get() = !hasBackgroundLocation(act)

        override fun present(): Boolean {
            if (hasBackgroundLocation(act)) return false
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
        override val isMissing: Boolean get() = !UsageUploader.hasUsageAccess(act)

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

    /** Live ✅/❌ snapshot for UI. */
    fun status(): String = buildString {
        for (it in items) append(if (it.isMissing) "❌ ${it.title}\n" else "✅ ${it.title}\n")
    }

    fun missingCount(): Int = items.count { it.isMissing }

    var onStep: ((String) -> Unit)? = null
    var onDone: ((Boolean) -> Unit)? = null

    @Volatile private var active = false

    /** Start the guided flow: iterate missing items, present each, re-check. */
    fun setupAll() {
        if (active) return
        active = true
        stepLoop()
    }

    fun cancel() { active = false }

    private fun stepLoop() {
        if (!active) return
        val missing = items.filter { it.isMissing }
        if (missing.isEmpty()) {
            active = false
            onStep?.invoke("All permissions active ✅")
            onDone?.invoke(true)
            return
        }
        val item = missing.first()
        onStep?.invoke("Setting up: ${item.title}")
        item.present()
        // Give the system dialog/settings time, then re-evaluate.
        mainHandler.postDelayed({ if (active) stepLoop() }, STEP_DELAY_MS)
    }

    private val mainHandler by lazy { android.os.Handler(android.os.Looper.getMainLooper()) }

    companion object {
        private const val STEP_DELAY_MS = 4000L
        private const val REQUEST_FOREGROUND = 1001
    }
}

// --- File-private helpers so nested classes can call them directly ---
private fun hasGranted(activity: Activity, permission: String): Boolean =
    ContextCompat.checkSelfPermission(activity, permission) == PackageManager.PERMISSION_GRANTED

private fun needsNotificationPermission(activity: Activity): Boolean =
    android.os.Build.VERSION.SDK_INT >= 33 &&
        !hasGranted(activity, Manifest.permission.POST_NOTIFICATIONS)

private fun hasBackgroundLocation(activity: Activity): Boolean = runCatching {
    val ops = activity.getSystemService(android.app.AppOpsManager::class.java) ?: return false
    val m = ops.javaClass.getMethod(
        "checkOpNoThrow",
        Int::class.javaPrimitiveType,
        Int::class.javaPrimitiveType,
        String::class.java,
    )
    val mode = m.invoke(
        ops,
        "android:access_background_location",
        android.os.Process.myUid(),
        activity.packageName,
    ) as Int
    mode == android.app.AppOpsManager.MODE_ALLOWED
}.getOrDefault(false)
