package com.example.mdm.sync

import android.content.Context
import android.content.Intent
import android.util.Log
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.example.mdm.admin.CommandRunner
import com.example.mdm.admin.MdmAdminController
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Periodic sync worker that actually talks to the backend:
 *
 *   1. GET  {base}/device/commands                (device JWT) -> queued commands
 *   2. execute each via CommandRunner (allow-list enforced)
 *   3. POST {base}/device/commands/{id}/result     (device JWT) -> done/failed
 *
 * Requires a device JWT stored by ApiConfig.saveDevice (from /auth/register).
 * If no token/device is configured the worker no-ops gracefully (not an error).
 */
class MdmSyncWorker(context: Context, params: WorkerParameters) : Worker(context, params) {

    override fun doWork(): Result {
        val context = applicationContext
        val token = ApiConfig.deviceToken(context)
        if (token.isNullOrBlank()) {
            Log.i(TAG, "no device token configured; skipping sync")
            return Result.success()
        }

        return try {
            val pending = fetchPending(token)
            var failures = 0
            for (cmd in pending) {
                val commandId = cmd["command_id"] as? String ?: continue
                val command = cmd["command"] as? String ?: continue
                val result = CommandRunner.run(context, command)
                val ok = result is CommandRunner.CommandResult.Success
                if (!ok) failures++
                reportResult(token, commandId, if (ok) "done" else "failed", result.toString())
            }
            broadcastStatus(context, pending.size, failures)
            if (failures > 0) Result.retry() else Result.success()
        } catch (e: Exception) {
            Log.w(TAG, "sync failed", e)
            Result.retry()
        }
    }

    private fun fetchPending(token: String): List<Map<String, Any?>> {
        val conn = URL(ApiConfig.baseUrl(applicationContext).trimEnd('/') + "/device/commands")
            .openConnection() as HttpURLConnection
        conn.requestMethod = "GET"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        val code = conn.responseCode
        val text = conn.inputStream.bufferedReader().use { it.readText() }
        conn.disconnect()
        if (code !in 200..299) {
            Log.w(TAG, "fetchPending HTTP $code: $text")
            return emptyList()
        }
        return parseCommands(text)
    }

    private fun parseCommands(text: String): List<Map<String, Any?>> {
        val trimmed = text.trimStart()
        // Backend returns either a bare JSON array or an object with a "commands" key.
        val arr: JSONArray = when {
            trimmed.startsWith("[") -> JSONArray(trimmed)
            else -> {
                val root = JSONObject(trimmed)
                if (root.has("commands")) root.getJSONArray("commands") else JSONArray()
            }
        }
        val out = ArrayList<Map<String, Any?>>(arr.length())
        for (i in 0 until arr.length()) {
            val obj = arr.getJSONObject(i)
            val map = LinkedHashMap<String, Any?>()
            val keys = obj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                map[k] = obj.get(k)
            }
            out.add(map)
        }
        return out
    }

    private fun reportResult(token: String, commandId: String, status: String, detail: String) {
        val body = JSONObject().put("status", status).put("detail", detail.take(500))
        val conn = URL(ApiConfig.baseUrl(applicationContext).trimEnd('/') + "/device/commands/$commandId/result")
            .openConnection() as HttpURLConnection
        conn.requestMethod = "POST"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "application/json")
        conn.doOutput = true
        conn.outputStream.use { it.write(body.toString().toByteArray()) }
        val code = conn.responseCode
        conn.disconnect()
        if (code !in 200..299) Log.w(TAG, "reportResult HTTP $code for $commandId")
    }

    private fun broadcastStatus(context: Context, pending: Int, failures: Int) {
        val info = MdmAdminController.deviceInfo(context)
        val intent = Intent("com.example.mdm.action.STATUS_UPDATED")
            .putExtra("status", info.toString())
            .putExtra("pending", pending)
            .putExtra("failures", failures)
        context.sendBroadcast(intent)
    }

    companion object {
        private const val TAG = "MdmSyncWorker"
    }
}
