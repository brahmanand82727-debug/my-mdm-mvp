package com.example.mdm.telemetry

import android.content.Context
import android.util.Log
import com.example.mdm.sync.ApiConfig
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.Locale

/**
 * Collects the current device health and POSTs it to POST /device/health with
 * the device JWT. Identity is taken from the stored token/device id — the
 * backend derives the device from the token, never a client-supplied id.
 *
 * One-shot (invoked by REPORT_HEALTH or an opportunistic sync). Throws on
 * network/HTTP failure so callers can report failure.
 */
object DeviceHealthUploader {

    private const val TAG = "DeviceHealthUploader"
    private const val PATH = "/device/health"
    private const val MIN_INTERVAL_MS = 5 * 60 * 1000L // 5 min between uploads
    private const val PREFS = "mdm_telemetry"
    private const val KEY_LAST_EPOCH = "last_health_upload_epoch"
    private const val KEY_LAST_SIG = "last_health_signature"

    fun uploadOnce(context: Context, force: Boolean = false): String {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val lastEpoch = prefs.getLong(KEY_LAST_EPOCH, 0L)
        if (!force && now - lastEpoch < MIN_INTERVAL_MS) {
            return "REPORT_HEALTH: skipped (recent upload)"
        }
        val health = DeviceHealthCollector.collect(context).health
            ?: throw IllegalStateException("health collection returned no snapshot")
        val observed = health.observedAt(now)
        val signature = buildString {
            append(health.batteryPercent).append('|')
            append(health.chargingState.name).append('|')
            append(health.networkType.name).append('|')
            append(health.androidVersion).append('|')
            append(health.sdkInt).append('|').append(observed)
        }
        val lastSig = prefs.getString(KEY_LAST_SIG, null)
        if (!force && lastSig == signature && now - lastEpoch < 15 * 60 * 1000L) {
            // Meaningful state unchanged and within freshness window: skip dup.
            return "REPORT_HEALTH: skipped (unchanged)"
        }

        val base = ApiConfig.baseUrl(context).trimEnd('/')
        val token = ApiConfig.deviceToken(context)
        if (token.isNullOrBlank()) throw IllegalStateException("not registered (no device token)")

        val body = JSONObject()
            .put("battery_percent", health.batteryPercent)
            .put("charging_state", health.chargingState.name.toLowerCase(Locale.ROOT))
            .put("network_type", health.networkType.name.toLowerCase(Locale.ROOT))
            .put("android_version", health.androidVersion)
            .put("sdk_int", health.sdkInt)
            .put("observed_at", observed)

        val code = postJson(base, PATH, token, body)
        if (code !in 200..299) {
            throw IllegalStateException("POST /device/health HTTP $code")
        }
        prefs.edit()
            .putLong(KEY_LAST_EPOCH, now)
            .putString(KEY_LAST_SIG, signature)
            .apply()
        return "REPORT_HEALTH: uploaded (${health.batteryPercent}%, ${health.chargingState}, ${health.networkType})"
    }

    private fun postJson(base: String, path: String, token: String, body: JSONObject): Int {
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
}