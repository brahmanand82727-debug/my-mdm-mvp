package com.example.mdm.sync

import android.content.Context
import android.util.Log
import com.example.mdm.admin.CommandRunner
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Shared sync logic: pull queued commands for a device, execute them via
 * CommandRunner, and report results back. Used by both [MdmSyncWorker]
 * (background, periodic) and a manual "Sync Now" action from the UI.
 *
 * Returns a human-readable summary string; throws on network/HTTP errors so
 * callers can surface them.
 */
object SyncEngine {

    sealed class Result {
        data class Success(val summary: String) : Result()
        data class Failure(val reason: String) : Result()
    }

    data class PendingCommand(val commandId: String, val command: String, val params: Map<String, String> = emptyMap())

    /**
     * Pull /device/commands, execute each, POST results. Returns a summary or
     * [Result.Failure]. No-ops (Success("no pending commands")) when the queue
     * is empty.
     */
    suspend fun syncOnce(context: Context): Result {
        val base = ApiConfig.baseUrl(context).trimEnd('/')
        val token = ApiConfig.deviceToken(context)
        if (token.isNullOrBlank()) {
            return Result.Failure("not registered (no device token). Set base URL and tap Register & Connect.")
        }
        return try {
            val pending = fetchPending(base, token)
            val sb = StringBuilder()

            if (pending.isNotEmpty()) {
                sb.append("Synced: ${pending.size} command(s)")
                for (cmd in pending) {
                    val res = CommandRunner.run(context, cmd.command, cmd.params)
                    val success = res is CommandRunner.CommandResult.Success
                    reportResult(base, token, cmd.commandId, if (success) "done" else "failed", res.toString())
                    sb.append("\n- ${cmd.command}: ${if (success) "done" else "failed"}")
                }
            } else {
                sb.append("Synced: no pending commands.")
            }

            // Opportunistic periodic health sync (dedup'd internally: skips
            // unchanged/recent uploads). Runs on every sync tick so the periodic
            // worker keeps telemetry fresh even with no commands. Non-fatal.
            try {
                val healthSummary = com.example.mdm.telemetry.DeviceHealthUploader.uploadOnce(context)
                sb.append("\n- health: $healthSummary")
            } catch (e: Exception) {
                Log.w(TAG, "opportunistic health upload skipped", e)
            }
            Result.Success(sb.toString())
        } catch (e: Exception) {
            Log.w(TAG, "syncOnce failed", e)
            Result.Failure(e.message ?: e::class.java.simpleName)
        }
    }

    private fun httpGet(base: String, path: String, token: String): Pair<Int, String> {
        val conn = URL("$base$path").openConnection() as HttpURLConnection
        conn.requestMethod = "GET"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        val code = conn.responseCode
        val text = conn.inputStream.bufferedReader().use { it.readText() }
        conn.disconnect()
        return code to text
    }

    private fun httpPostJson(base: String, path: String, token: String, body: JSONObject): Int {
        val conn = URL("$base$path").openConnection() as HttpURLConnection
        conn.requestMethod = "POST"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "application/json")
        conn.doOutput = true
        conn.outputStream.use { it.write(body.toString().toByteArray()) }
        val code = conn.responseCode
        conn.disconnect()
        return code
    }

    private fun fetchPending(base: String, token: String): List<PendingCommand> {
        val (code, text) = httpGet(base, "/device/commands", token)
        if (code !in 200..299) throw Exception("GET /device/commands HTTP $code: ${text.take(200)}")
        return parseCommands(text)
    }

    private fun parseCommands(text: String): List<PendingCommand> {
        val trimmed = text.trimStart()
        val arr: JSONArray = when {
            trimmed.startsWith("[") -> JSONArray(trimmed)
            else -> {
                val root = JSONObject(trimmed)
                if (root.has("commands")) root.getJSONArray("commands") else JSONArray()
            }
        }
        val out = ArrayList<PendingCommand>(arr.length())
        for (i in 0 until arr.length()) {
            val o = arr.getJSONObject(i)
            val id = o.optString("command_id")
            val cmd = o.optString("command")
            if (id.isNotEmpty() && cmd.isNotEmpty()) {
                val params = mutableMapOf<String, String>()
                val p = o.optJSONObject("params")
                if (p != null) {
                    val keys = p.keys()
                    while (keys.hasNext()) {
                        val k = keys.next()
                        params[k] = p.opt(k).toString()
                    }
                }
                out.add(PendingCommand(id, cmd, params))
            }
        }
        return out
    }

    private fun reportResult(base: String, token: String, commandId: String, status: String, detail: String) {
        val body = JSONObject().put("status", status).put("detail", detail.take(500))
        val code = httpPostJson(base, "/device/commands/$commandId/result", token, body)
        if (code !in 200..299) Log.w(TAG, "reportResult HTTP $code for $commandId")
    }

    private const val TAG = "SyncEngine"
}
