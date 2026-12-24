package com.example.mdm.fcm

import android.content.Context
import android.content.Intent
import android.util.Log
import com.example.mdm.MainActivity
import com.example.mdm.admin.CommandRunner
import com.example.mdm.admin.MdmAdminController
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

/**
 * FCM placeholder service for signed JSON commands.
 *
 * Expected data-message payload (produced by the backend):
 *   { "command": "LOCK" | "UNLOCK" | "STATUS", "nonce": "..." }
 *
 * Safety model:
 *  - No SMS parsing anywhere in the app.
 *  - No hardcoded phone numbers.
 *  - Only allow-listed commands execute (see CommandRunner).
 *  - Unknown/rejected commands are logged and never executed.
 */
class MdmFcmService : FirebaseMessagingService() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val tag = "MdmFcm"

    override fun onNewToken(token: String) {
        Log.i(tag, "FCM token: $token")
        // TODO(production): POST token to backend /devices/{id}/tokens.
    }

    override fun onMessageReceived(message: RemoteMessage) {
        val data = message.data
        val command = data["command"].orEmpty()
        if (command.isBlank()) {
            Log.w(tag, "message without command; keys=${data.keys}")
            return
        }
        Log.i(tag, "command=$command args=${data.keys}")

        val context = applicationContext
        scope.launch {
            val result = CommandRunner.run(context, command, data)
            Log.i(tag, "result=$result")
            when (result) {
                is CommandRunner.CommandResult.Success -> {
                    CommandRunner.broadcastResult(context, result)
                    Log.d(tag, "status=${MdmAdminController.deviceInfo(context)}")
                }
                is CommandRunner.CommandResult.Failure ->
                    Log.w(tag, "rejected: ${result.reason}")
            }
        }
    }
}
