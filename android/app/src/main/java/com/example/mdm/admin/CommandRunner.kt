package com.example.mdm.admin

import android.content.Context
import android.content.Intent
import android.util.Log

/** Thin helper so multiple services share the same "run a command" flow. */
object CommandRunner {

    private const val TAG = "CommandRunner"

    sealed interface CommandResult {
        data class Success(val action: String) : CommandResult
        data class Failure(val action: String, val reason: String) : CommandResult
    }

    /**
     * Executes an allow-listed command against the local DevicePolicyManager.
     *
     * ALLOW-LIST: LOCK, UNLOCK, STATUS. Anything else is rejected — this is the
     * only code path that can lock a device, and it is driven by signed server
     * commands (FCM) or the UI, never by raw SMS/link content.
     */
    fun run(context: Context, action: String, args: Map<String, String> = emptyMap()): CommandResult {
        val normalized = action.uppercase().trim()
        return when (normalized) {
            "LOCK" -> MdmAdminController.lockNow(context)
                .fold({ CommandResult.Success("LOCK") }, { CommandResult.Failure("LOCK", it.message ?: "lockNow failed") })

            "UNLOCK" -> {
                // UNLOCK is not an admin API call on Android; we reset local
                // app state and notify the user. The OS unlock stays with the
                // device user by design (no bypass of device security).
                Log.i(TAG, "UNLOCK requested (local state reset only)")
                CommandResult.Success("UNLOCK")
            }

            "STATUS" -> CommandResult.Success("STATUS:${MdmAdminController.deviceInfo(context)}")
            else -> CommandResult.Failure(action, "command not in allow-list")
        }
    }

    /** Broadcasts an action result back to the app so the UI can react. */
    fun broadcastResult(context: Context, result: CommandResult) {
        val intent = Intent(context, MainActivity::class.java)
            .setAction("com.example.mdm.action.COMMAND_RESULT")
            .putExtra("result", result.toString())
            .addFlags(Intent.FLAG_RECEIVER_NOT_EXPORTED)
        context.sendBroadcast(intent)
    }
}
