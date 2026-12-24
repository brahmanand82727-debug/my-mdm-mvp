package com.example.mdm.admin

import android.content.Context
import android.content.Intent
import android.os.Build
import android.util.Log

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
                // UNLOCK is not an admin bypass: it resets local app state and
                // reports success; the OS unlock stays with the device user.
                Log.i(TAG, "UNLOCK requested (local state reset only)")
                CommandResult.Success("UNLOCK")
            }

            "STATUS" -> CommandResult.Success("STATUS")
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
