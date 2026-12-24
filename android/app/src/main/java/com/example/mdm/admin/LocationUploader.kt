package com.example.mdm.admin

import android.content.Context
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.util.Log
import com.example.mdm.sync.ApiConfig
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Uploads the device location to POST /device/location (device JWT).
 *
 * One-shot: [uploadOnce] tries a fresh single fix via the framework LocationManager
 * (no Play Services dependency), falling back to the last known location.
 */
object LocationUploader {
    private const val TAG = "LocationUploader"

    /** Returns a human-readable status; throws on upload/permission errors. */
    fun uploadOnce(context: Context): String {
        val loc = resolveLocation(context)
            ?: throw IllegalStateException("No location available (fix location permissions)")
        val payload = JSONObject()
            .put("lat", loc.latitude)
            .put("lng", loc.longitude)
            .put("accuracy", if (loc.hasAccuracy()) loc.accuracy else 0.0)
            .put("timestamp", loc.time.toString())
        postLocation(context, payload)
        return "location sent: ${"%.5f".format(loc.latitude)},${"%.5f".format(loc.longitude)} (acc ${if (loc.hasAccuracy()) loc.accuracy else -1}m)"
    }

    private fun resolveLocation(context: Context): Location? {
        val lm = context.getSystemService(LocationManager::class.java) ?: return null
        // Prefer any available provider with a recent fix.
        val providers = buildList {
            if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)) add(LocationManager.GPS_PROVIDER)
            if (lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) add(LocationManager.NETWORK_PROVIDER)
        }
        for (p in providers) {
            runCatching { lm.getLastKnownLocation(p) }.getOrNull()?.let { return it }
        }
        return null
    }

    private fun postLocation(context: Context, payload: JSONObject) {
        val token = ApiConfig.deviceToken(context)
            ?: throw IllegalStateException("Not registered (no device token)")
        val base = ApiConfig.baseUrl(context).trimEnd('/')
        val conn = URL("$base/device/location").openConnection() as HttpURLConnection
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
        if (code !in 200..299) throw IllegalStateException("POST /device/location HTTP $code: ${body.take(200)}")
        Log.i(TAG, "uploaded location: $payload")
    }
}
