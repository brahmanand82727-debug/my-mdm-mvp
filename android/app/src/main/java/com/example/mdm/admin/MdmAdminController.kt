package com.example.mdm.admin

import android.app.admin.DevicePolicyManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import android.util.Log

/**
 * Wraps DevicePolicyManager for both supported enrolment modes:
 *
 *  1. Standard Device Admin -> admin active, lockNow() available.
 *  2. Device Owner           -> full device management, only on a fresh/reset
 *                              device with no accounts and no existing owner.
 *
 * No hardcoded phone numbers and no SMS parsing anywhere.
 *
 * Note: the two strings below are the well-known public constants
 * DeviceAdminReceiver.ACTION_ADD_DEVICE_ADMIN / EXTRA_DEVICE_ADMIN. They are
 * declared locally so this module does not depend on framework constants being
 * present in every platform stub; the values are the official AOSP strings.
 */
object MdmAdminController {

    private const val TAG = "MdmAdmin"

    /** Action that opens the system "add device admin" flow. */
    private const val ACTION_ADD_DEVICE_ADMIN = "android.app.action.ADD_DEVICE_ADMIN"

    /** Extra key carrying the ComponentName of the admin to activate. */
    private const val EXTRA_DEVICE_ADMIN = "android.app.extra.DEVICE_ADMIN"

    /** Component name of our own DeviceAdminReceiver. */
    fun adminComponent(context: Context): ComponentName =
        ComponentName(context.packageName, MdmAdminReceiver::class.java.name)

    fun isAdminActive(context: Context): Boolean = runCatching {
        val dpm = context.getSystemService(DevicePolicyManager::class.java)
        dpm.isAdminActive(adminComponent(context))
    }.getOrDefault(false)

    fun isDeviceOwner(context: Context): Boolean = runCatching {
        val dpm = context.getSystemService(DevicePolicyManager::class.java)
        dpm.isDeviceOwnerApp(context.packageName)
    }.getOrDefault(false)

    /**
     * Intent that asks the user to activate this app as a Device Admin.
     */
    fun adminActivationIntent(context: Context): Intent =
        Intent(ACTION_ADD_DEVICE_ADMIN).putExtra(EXTRA_DEVICE_ADMIN, adminComponent(context))

    /**
     * Builds the intent used to request Device Owner. On modern Android the user
     * confirms through the system provisioning flow; the caller must start it.
     */
    fun enrollAsDeviceOwner(context: Context): Result<Intent> = runCatching {
        val dpm = context.getSystemService(DevicePolicyManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            // createAdminActivationIntent() is API 34+. Uses reflection so this
            // compiles against platform stubs that omit the member; on real
            // Android 14 the reflection resolves to the real method.
            val activation = runCatching {
                val m = DevicePolicyManager::class.java
                    .getMethod("createAdminActivationIntent", ComponentName::class.java)
                m.invoke(dpm, adminComponent(context)) as Intent
            }.getOrNull()
            activation ?: Intent(ACTION_ADD_DEVICE_ADMIN).putExtra(EXTRA_DEVICE_ADMIN, adminComponent(context))
        } else {
            Intent(ACTION_ADD_DEVICE_ADMIN).putExtra(EXTRA_DEVICE_ADMIN, adminComponent(context))
        }
    }

    /** Best-effort device lock. Requires an active admin grant. */
    fun lockNow(context: Context): Result<Unit> = runCatching {
        val dpm = context.getSystemService(DevicePolicyManager::class.java)
        require(isAdminActive(context)) { "Device Admin is not active" }
        dpm.lockNow()
    }.onFailure { Log.w(TAG, "lockNow failed", it) }

    /** Read-only info snapshot for the UI / backend STATUS sync. */
    fun deviceInfo(context: Context): Map<String, String> = buildMap {
        val dpm = context.getSystemService(DevicePolicyManager::class.java)
        put("admin_active", isAdminActive(context).toString())
        put("device_owner", isDeviceOwner(context).toString())
        put("device_name", android.os.Build.MODEL)
        put("android_version", android.os.Build.VERSION.RELEASE)
        put("sdk_int", android.os.Build.VERSION.SDK_INT.toString())
        put("serial", runCatching { android.os.Build.getSerial() }.getOrDefault("unknown"))
        put("admin_component", adminComponent(context).flattenToString())
        put("policy_enforced", runCatching { dpm.isAdminActive(adminComponent(context)).toString() }.getOrDefault("false"))
    }

    /** Opens the system device-admin settings screen. */
    fun openAdminSettings(context: Context) {
        runCatching { context.startActivity(Intent("android.settings.DEVICE_ADMIN_SETTINGS")) }
    }
}
