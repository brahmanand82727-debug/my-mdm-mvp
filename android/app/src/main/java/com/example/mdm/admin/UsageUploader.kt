package com.example.mdm.admin

import android.app.AppOpsManager
import android.content.Context
import android.os.Build
import android.os.Process
import android.util.Log
import com.example.mdm.sync.ApiConfig
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Collects today's top apps via UsageStatsManager and uploads to
 * POST /device/usage (device JWT). Requires PACKAGE_USAGE_STATS (Usage Access)
 * granted by the user; otherwise throws a clear message.
 */
object UsageUploader {
    private const val TAG = "UsageUploader"

    fun uploadOnce(context: Context): String {
        ensureUsageAccess(context)
        val manager = context.getSystemService(android.app.usage.UsageStatsManager::class.java)
            ?: throw IllegalStateException("UsageStatsManager unavailable")
        val now = System.currentTimeMillis()
        val startOfDay = runCatching {
            val cal = java.util.Calendar.getInstance()
            cal.set(java.util.Calendar.HOUR_OF_DAY, 0)
            cal.set(java.util.Calendar.MINUTE, 0)
            cal.set(java.util.Calendar.SECOND, 0)
            cal.set(java.util.Calendar.MILLISECOND, 0)
            cal.timeInMillis
        }.getOrDefault(now - 24 * 3600 * 1000)

        val events = manager.queryEvents(startOfDay, now)
        val totalByPkg = LinkedHashMap<String, Long>()
        val lastForeground = HashMap<String, Long>()

        val event = android.app.usage.UsageEvents.Event()
        while (events.hasNextEvent()) {
            events.getNextEvent(event)
            when (event.eventType) {
                android.app.usage.UsageEvents.Event.ACTIVITY_RESUMED -> {
                    val pkg = event.packageName ?: continue
                    lastForeground[pkg] = event.timeStamp
                    totalByPkg.merge(pkg, 0L) { a, _ -> a }
                }
                android.app.usage.UsageEvents.Event.ACTIVITY_PAUSED -> {
                    val pkg = event.packageName ?: continue
                    val resume = lastForeground[pkg]
                    if (resume != null) {
                        totalByPkg[pkg] = (totalByPkg[pkg] ?: 0L) + (event.timeStamp - resume)
                        lastForeground.remove(pkg)
                    }
                }
                else -> Unit
            }
        }
        // Close any still-open foreground session.
        for ((pkg, resume) in lastForeground) {
            totalByPkg.merge(pkg, now - resume) { a, _ -> a + (now - resume) }
        }

        val top = totalByPkg.entries
            .sortedByDescending { it.value }
            .take(5)
            .map { (pkg, ms) -> mapOf("package" to pkg, "foreground_ms" to ms) }

        val payload = JSONObject()
            .put("apps", JSONArray(top))
            .put("note", "today")
        postUsage(context, payload)
        return "usage sent: ${top.size} app(s)"
    }

    private fun ensureUsageAccess(context: Context) {
        val state = UsageAccess.check(
            context,
            UsageAccess.todayStartMillis(),
            System.currentTimeMillis(),
        )
        when (state) {
            com.example.mdm.admin.PermState.GRANTED -> Unit
            com.example.mdm.admin.PermState.GRANTED_NO_DATA ->
                Log.w(TAG, "usage allowed but no data for today's interval; uploading empty")
            com.example.mdm.admin.PermState.DENIED -> throw IllegalStateException(
                "Usage Access not granted. Enable 'Allowed' for ${context.packageName} in Settings > Apps > Special access > Usage access.",
            )
            com.example.mdm.admin.PermState.INDETERMINATE -> throw IllegalStateException(
                "Usage Access could not be verified (indeterminate). Check Special access > Usage access for ${context.packageName}.",
            )
        }
    }

    /**
     * Checks whether usage access is currently allowed (for the UI status line).
     * Uses the shared, non-reflective AppOps probe (Task 2). Returns true only for
     * GRANTED; DENIED/INDETERMINATE/GRANTED_NO_DATA surface via the state API.
     */
    fun hasUsageAccess(context: Context): Boolean =
        UsageAccess.check(
            context,
            UsageAccess.todayStartMillis(),
            System.currentTimeMillis(),
        ) == com.example.mdm.admin.PermState.GRANTED

    /** Full state for the UI / diagnostics (distinct from a boolean). */
    fun usageAccessState(context: Context): com.example.mdm.admin.PermState =
        UsageAccess.check(
            context,
            UsageAccess.todayStartMillis(),
            System.currentTimeMillis(),
        )

    private fun postUsage(context: Context, payload: JSONObject) {
        val token = ApiConfig.deviceToken(context)
            ?: throw IllegalStateException("Not registered (no device token)")
        val base = ApiConfig.baseUrl(context).trimEnd('/')
        val conn = URL("$base/device/usage").openConnection() as HttpURLConnection
        conn.requestMethod = "POST"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "application/json")
        conn.doOutput = true
        conn.outputStream.use { it.write(payload.toString().toByteArray()) }
        val code = conn.responseCode
        val body = conn.inputStream.bufferedReader().use { it.readText() }
        conn.disconnect()
        if (code !in 200..299) throw IllegalStateException("POST /device/usage HTTP $code: ${body.take(200)}")
        Log.i(TAG, "uploaded usage: $payload")
    }

    /** Opens the Usage Access settings screen (for the "Grant permissions" button). */
    fun openUsageAccessSettings(context: Context) {
        val intent = android.content.Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS)
        intent.data = android.net.Uri.parse("package:${context.packageName}")
        runCatching { context.startActivity(intent) }
    }
}
