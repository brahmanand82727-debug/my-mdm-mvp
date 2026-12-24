package com.example.mdm.admin

import android.app.admin.DeviceAdminReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import android.provider.Settings
import android.util.Log
import com.example.mdm.BuildConfig

/**
 * Wraps DevicePolicyManager for both supported enrolment modes:
 *
 *  1. Standard Device Admin  -> admin active, lockNow() available.
 *  2. Device Owner           -> full device management, available only on a
 *                              fresh/reset device (no accounts, no other DO).
 *
 * The app never ships a hardcoded phone number or SMS parsing. Commands arrive
 * only via FCM (see [com.example.mdm.fcm.MdmFcmService]) or via the UI.
 */
object MdmAdminController {

    private const val TAG = "MdmAdmin"

    /** Component name of our own DeviceAdminReceiver. */
    val adminComponent: ComponentName
        get() = ComponentName(BuildConfig.APPLICATION_ID, MdmAdminReceiver::class.java.name)

    fun isAdminActive(context: Context): Boolean =
        runCatching {
            val dpm = context.getSystemService(android.app.admin.DevicePolicyManager::class.java)
            dpm.isAdminActive(adminComponent)
        }.getOrDefault(false)

    fun isDeviceOwner(context: Context): Boolean =
        runCatching {
            val dpm = context.getSystemService(android.app.admin.DevicePolicyManager::class.java)
            dpm.isDeviceOwnerApp(BuildConfig.APPLICATION_ID)
        }.getOrDefault(false)

    /**
     * Request the user to activate device admin via the system consent dialog.
     * Returns the intent so the caller can launch it.
     */
    fun adminActivationIntent(context: Context): Intent? {
        if (!isAdminActive(context)) {
            val intent = Intent(DeviceAdminReceiver.addAdminIntent(adminComponent))
            return intent
        }
        return null
    }

    /**
     * Try to grant Device Owner. This ONLY succeeds when the device is eligible
     * (fresh/reset, no accounts, no existing owner). Otherwise it throws with a
     * human-readable reason so the UI can guide the user.
     */
    fun enrollAsDeviceOwner(context: Context): Result<Unit> = runCatching {
        val dpm = context.getSystemService(android.app.admin.DevicePolicyManager::class.java)
        val prepared = dpm.createAdminActivationIntent(adminComponent)
        // Android requires the user to confirm device-owner provisioning; the
        // system dialog is shown by the platform, not by this app.
        val launched = context.startActivity(intentForProvisioning(prepared))
        if (launched == null) error("Could not launch device-owner provisioning")
        // Verify asynchronously; the caller should poll [isDeviceOwner].
        if (!dpm.isDeviceOwnerApp(BuildConfig.APPLICATION_ID)) {
            error("Device Owner not granted yet — complete the provisioning prompt")
        }
    }.onFailure { Log.w(TAG, "Device Owner enrolment failed", it) }

    private fun intentForProvisioning(intent: Intent): Intent {
        val i = Intent(intent)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            i.putExtra(Intent.EXTRA_DEVICE_PROVISIONING, true)
        }
        return i
    }

    /** Best-effort device lock. Requires an active admin grant. */
    fun lockNow(context: Context): Result<Unit> = runCatching {
        val dpm = context.getSystemService(android.app.admin.DevicePolicyManager::class.java)
        require(isAdminActive(context)) { "Device Admin is not active" }
        dpm.lockNow()
    }.onFailure { Log.w(TAG, "lockNow failed", it) }

    /** Read-only info snapshot for the UI / backend STATUS sync. */
    fun deviceInfo(context: Context): Map<String, String> = buildMap {
        val dpm = context.getSystemService(android.app.admin.DevicePolicyManager::class.java)
        put("admin_active", isAdminActive(context).toString())
        put("device_owner", isDeviceOwner(context).toString())
        put("device_name", android.os.Build.MODEL)
        put("android_version", android.os.Build.VERSION.RELEASE)
        put("sdk_int", android.os.Build.VERSION.SDK_INT.toString())
        put("serial", runCatching { android.os.Build.getSerial() }.getOrDefault("unknown"))
        put("policy_enforced", runCatching { dpm.isAdminActive(adminComponent).toString() }.getOrDefault("false"))
    }

    fun isAdminApp(context: Context): Boolean =
        context.packageManager.isAdminActive(adminComponent)
}
