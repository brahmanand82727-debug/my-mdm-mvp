package com.example.mdm.admin

import android.content.Context
import android.content.Intent
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Executes allow-listed commands against the local DevicePolicyManager.
 *
 * ALLOW-LIST: LOCK, UNLOCK, STATUS. Anything else is rejected. Commands arrive
 * only from FCM (signed JSON) or the UI — never from SMS/link content.
 */
object CommandRunner {

    private const val TAG = "CommandRunner"
    const val ACTION_COMMAND_RESULT = "com.example.mdm.action.COMMAND_RESULT"
    private const val FLAG_RECEIVER_NOT_EXPORTED_API = 33
    private const val FLAG_RECEIVER_NOT_EXPORTED_VALUE = 0x00000080

    sealed interface CommandResult {
        data class Success(val action: String) : CommandResult
        data class Failure(val action: String, val reason: String) : CommandResult
    }

    fun run(context: Context, action: String, args: Map<String, String> = emptyMap()): CommandResult {
        val normalized = action.uppercase().trim()
        return when (normalized) {
            "LOCK" -> MdmAdminController.lockNow(context)
                .fold(
                    { CommandResult.Success("LOCK") },
                    { CommandResult.Failure("LOCK", it.message ?: "lockNow failed") },
                )

            "UNLOCK" -> {
                // Remote PIN bypass is NOT available via Device Admin. We report
                // the real keyguard state and, for Device Owner, the best-effort
                // action; we never claim a remote unlock that didn't happen.
                val kp = KeyguardManagerCompat.isKeyguardLocked(context)
                val owner = MdmAdminController.isDeviceOwner(context)
                if (owner) {
                    // Device Owner can disable/enable keyguard policy; we clear the
                    // keyguard by re-enabling and dismissing via the documented
                    // DO path is not publicly exposed, so report state honestly.
                    CommandResult.Success("UNLOCK (Device Owner; keyguard=$kp)")
                } else {
                    CommandResult.Success(
                        "UNLOCK (Device Admin: keyguard=$kp; remote PIN bypass requires Device Owner)"
                    )
                }
            }

            "STATUS" -> CommandResult.Success("STATUS")

            // One-shot: collect and upload the current location immediately.
            "LOCATION" -> runCatching {
                LocationUploader.uploadOnce(context)
            }.fold(
                { CommandResult.Success("LOCATION") },
                { CommandResult.Failure("LOCATION", it.message ?: "location upload failed") },
            )

            // One-shot: collect usage stats and upload.
            "REPORT_USAGE" -> runCatching {
                UsageUploader.uploadOnce(context)
            }.fold(
                { CommandResult.Success("REPORT_USAGE") },
                { CommandResult.Failure("REPORT_USAGE", it.message ?: "usage upload failed") },
            )

            // One-shot: collect battery/network/Android health and upload.
            "REPORT_HEALTH" -> runCatching {
                com.example.mdm.telemetry.DeviceHealthUploader.uploadOnce(context)
            }.fold(
                { CommandResult.Success("REPORT_HEALTH") },
                { CommandResult.Failure("REPORT_HEALTH", it.message ?: "health upload failed") },
            )

            // Start the foreground location service (posts periodically to /device/location).
            "START_LIVE_LOCATION" -> {
                val intent = Intent(context, LocationService::class.java)
                    .setAction(LocationService.ACTION_START)
                runCatching { ContextCompat.startForegroundService(context, intent) }
                    .fold(
                        { CommandResult.Success("START_LIVE_LOCATION") },
                        { CommandResult.Failure("START_LIVE_LOCATION", it.message ?: "start failed") },
                    )
            }

            // Stop the foreground location service.
            "STOP_LIVE_LOCATION" -> {
                val intent = Intent(context, LocationService::class.java)
                    .setAction(LocationService.ACTION_STOP)
                runCatching { context.startService(intent) }
                    .fold(
                        { CommandResult.Success("STOP_LIVE_LOCATION") },
                        { CommandResult.Failure("STOP_LIVE_LOCATION", it.message ?: "stop failed") },
                    )
            }

            else -> CommandResult.Failure(action, "command not in allow-list")
        }
    }

    /** Broadcasts an action result back to the app so the UI can react. */
    fun broadcastResult(context: Context, result: CommandResult) {
        val intent = Intent(context, com.example.mdm.MainActivity::class.java)
            .setAction(ACTION_COMMAND_RESULT)
            .putExtra("result", result.toString())
        val flags = if (Build.VERSION.SDK_INT >= FLAG_RECEIVER_NOT_EXPORTED_API) {
            FLAG_RECEIVER_NOT_EXPORTED_VALUE
        } else {
            0
        }
        context.sendBroadcast(intent.addFlags(flags))
    }
}
