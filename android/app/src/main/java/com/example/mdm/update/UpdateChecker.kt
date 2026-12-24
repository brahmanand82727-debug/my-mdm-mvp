package com.example.mdm.update

import android.content.Context
import android.os.Build
import android.content.Intent
import android.net.Uri
import android.util.Log
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.Base64

/**
 * In-app updater. Reads version.json from the LATEST GitHub Release (where
 * release.yml publishes it), compares versionCode, downloads the APK and
 * verifies its SHA-256 before prompting the user to install. No checksum match
 * -> no install prompt. Falls back to raw main/version.json if the release API
 * is unreachable (e.g. between releases).
 */
class UpdateChecker(private val context: Context) {

    companion object {
        private const val TAG = "UpdateChecker"
        private const val REPO = "brahmanand82727-debug/my-mdm-mvp"
        private const val LATEST_RELEASE_API =
            "https://api.github.com/repos/$REPO/releases/latest"
        private const val RAW_MAIN =
            "https://raw.githubusercontent.com/$REPO/main/version.json"
    }

    data class UpdateInfo(
        val latestVersion: String,
        val versionCode: Int,
        val apkUrl: String,
        val sha256: String,
    )

    /** Returns null when up to date or unreachable (never throws for UX). */
    suspend fun checkForUpdate(): UpdateInfo? = withContext(Dispatchers.IO) {
        runCatching {
            val localCode: Long = runCatching {
                val pi = context.packageManager.getPackageInfo(
                    context.packageName,
                    0, // GET_META_DATA etc. not needed; versionCode is on PackageInfo
                )
                @Suppress("DEPRECATION")
                pi.versionCode.toLong()
            }.getOrDefault(1L)
            // Prefer the latest release's version.json asset; fall back to raw main.
            val body = runCatching { fetchReleaseVersionJson() }
                .getOrNull() ?: httpGet(RAW_MAIN)
            val json = JSONObject(body)
            val remoteCode = json.getInt("version_code")
            if (remoteCode <= localCode) {
                Log.i(TAG, "up to date (remote=$remoteCode local=$localCode)")
                return@runCatching null
            }
            UpdateInfo(
                latestVersion = json.getString("latest_version"),
                versionCode = remoteCode,
                apkUrl = json.getString("apk_url"),
                sha256 = json.getString("sha256").lowercase(),
            )
        }.getOrNull()?.also { Log.i(TAG, "update available: $it") }
    }

    /**
     * Downloads, verifies SHA-256 and returns the APK path, or null on any
     * failure/mismatch. Installer launch is handled by the caller.
     */
    suspend fun downloadVerified(info: UpdateInfo): File? = withContext(Dispatchers.IO) {
        val apk = File(context.cacheDir, "update-${info.versionCode}.apk")
        runCatching {
            val conn = java.net.URL(info.apkUrl).openConnection() as java.net.HttpURLConnection
            conn.connectTimeout = 15_000
            conn.readTimeout = 30_000
            conn.requestMethod = "GET"
            conn.connect()
            check(conn.responseCode == 200) { "HTTP ${conn.responseCode}" }

            val digest = MessageDigest.getInstance("SHA-256")
            conn.inputStream.use { input ->
                apk.outputStream().use { out ->
                    val buf = ByteArray(8192)
                    while (true) {
                        val read = input.read(buf)
                        if (read < 0) break
                        digest.update(buf, 0, read)
                        out.write(buf, 0, read)
                    }
                }
            }
            val actual = digest.digest().joinToString("") { "%02x".format(it) }
            if (!actual.equals(info.sha256, ignoreCase = true)) {
                Log.w(TAG, "checksum mismatch: expected=${info.sha256} actual=$actual")
                apk.delete()
                return@withContext null
            }
            Log.i(TAG, "verified sha256=$actual")
            apk
        }.onFailure {
            Log.w(TAG, "download failed", it)
            apk.delete()
        }.getOrNull()
    }

    /** Opens the system installer. Requires REQUEST_INSTALL_PACKAGES + user permission. */
    fun launchInstaller(apk: File) {
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(Uri.fromFile(apk), "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        runCatching { context.startActivity(intent) }
            .onFailure { Log.w(TAG, "installer launch failed (unknown sources?)", it) }
    }

    /**
     * Fetches version.json from the latest GitHub release's assets. Returns null
     * if the API call or the asset download fails so callers can fall back.
     */
    private fun fetchReleaseVersionJson(): String? {
        val api = httpGet(LATEST_RELEASE_API, token = null)
        val release = JSONObject(api)
        val assets = release.optJSONArray("assets") ?: return null
        val url: String? = (0 until assets.length())
            .mapNotNull { assets.getJSONObject(it).optString("name") }
            .firstOrNull { it == "version.json" }
            ?.let { name ->
                (0 until assets.length())
                    .map { assets.getJSONObject(it) }
                    .first { it.optString("name") == name }
                    .optString("browser_download_url")
            }
        if (url.isNullOrBlank()) return null
        return httpGet(url)
    }

    private fun httpGet(url: String, token: String? = null): String {
        val conn = java.net.URL(url).openConnection() as java.net.HttpURLConnection
        conn.requestMethod = "GET"
        conn.connectTimeout = 10_000
        conn.readTimeout = 15_000
        // GitHub API requires a User-Agent and (optionally) an auth token.
        conn.setRequestProperty("User-Agent", "my-mdm-mvp-updater")
        token?.let { conn.setRequestProperty("Authorization", "Bearer $it") }
        val code = conn.responseCode
        if (code !in 200..299) {
            conn.disconnect()
            throw IllegalStateException("HTTP $code for $url")
        }
        return conn.inputStream.bufferedReader().use { it.readText() }
    }
}
