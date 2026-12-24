package com.example.mdm.sync

import android.content.Context

/**
 * Minimal client config + token storage shared by the sync worker and UI.
 *
 * The backend base URL is configurable (see docs/USAGE.md). The device JWT
 * obtained from POST /auth/register is stored here after registration.
 */
object ApiConfig {

    private const val PREFS = "mdm_api"
    const val KEY_BASE_URL = "base_url"
    const val KEY_DEVICE_TOKEN = "device_token"
    const val KEY_DEVICE_ID = "device_id"

    /** Default backend URL (override via prefs / docs/USAGE.md; emulators use 10.0.2.2). */
    val DEFAULT_BASE_URL: String = "http://10.0.2.2:8000"

    private fun prefs(context: Context): android.content.SharedPreferences =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun baseUrl(context: Context): String =
        prefs(context).getString(KEY_BASE_URL, null) ?: DEFAULT_BASE_URL

    fun deviceToken(context: Context): String? =
        prefs(context).getString(KEY_DEVICE_TOKEN, null)

    fun deviceId(context: Context): String? =
        prefs(context).getString(KEY_DEVICE_ID, null)

    fun saveDevice(context: Context, deviceId: String, token: String) {
        prefs(context).edit().putString(KEY_DEVICE_ID, deviceId).putString(KEY_DEVICE_TOKEN, token).apply()
    }

    fun setBaseUrl(context: Context, baseUrl: String) {
        prefs(context).edit().putString(KEY_BASE_URL, normalizeBaseUrl(baseUrl)).apply()
    }

    fun clearDevice(context: Context) {
        prefs(context).edit().remove(KEY_DEVICE_TOKEN).remove(KEY_DEVICE_ID).apply()
    }

    /** Normalise a base URL, ensuring a trailing-slash-free http(s) origin. */
    fun normalizeBaseUrl(raw: String): String {
        var u = raw.trim().trimEnd('/')
        if (!u.startsWith("http://") && !u.startsWith("https://")) u = "http://$u"
        return u
    }
}
