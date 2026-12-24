package com.example.mdm.admin

import android.app.admin.DeviceAdminReceiver
import android.content.Context
import android.content.Intent
import android.widget.Toast

/**
 * Standard Device Admin receiver.
 *
 * This component is what makes [MdmAdminController] able to call
 * DevicePolicyManager.lockNow(). Device Owner is a privilege layered on top
 * of an active admin grant — see [MdmAdminController.enrollAsDeviceOwner].
 */
class MdmAdminReceiver : DeviceAdminReceiver() {

    override fun onEnabled(context: Context, intent: Intent) {
        toast(context, "Device Admin enabled")
    }

    override fun onDisabled(context: Context, intent: Intent) {
        toast(context, "Device Admin disabled")
    }

    private fun toast(context: Context, msg: String) {
        Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
    }
}
