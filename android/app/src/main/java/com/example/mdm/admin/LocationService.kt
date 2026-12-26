package com.example.mdm.admin

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.IBinder
import android.os.Looper
import android.util.Log
import com.example.mdm.sync.ApiConfig
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Foreground location service (foregroundServiceType="location").
 *
 * START: posts the device location to POST /device/location every ~30s while
 *        the service runs. STOP: stops posting and shuts the service down.
 *
 * Uses the framework LocationManager (no Play Services dependency). Posts only
 * while running; stops cleanly on STOP_LIVE_LOCATION or service stop.
 */
class LocationService : Service() {

    companion object {
        private const val TAG = "LocationService"
        const val ACTION_START = "com.example.mdm.action.LOCATION_START"
        const val ACTION_STOP = "com.example.mdm.action.LOCATION_STOP"
        private const val CHANNEL_ID = "mdm_location"
        private const val NOTIF_ID = 1001
        private const val PERIOD_MS_DEFAULT = 30_000L

        /** Effective posting period from the persisted interval (clamped 5..60s). */
        private fun periodMs(context: Context): Long {
            val sec = LiveLocationPrefs.interval(context).coerceIn(5, 60)
            return (sec * 1000L).coerceAtMost(PERIOD_MS_DEFAULT * 2) // sanity cap
        }

        fun start(context: Context) {
            val i = Intent(context, LocationService::class.java).setAction(ACTION_START)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(i)
            else context.startService(i)
        }

        fun stop(context: Context) {
            val i = Intent(context, LocationService::class.java).setAction(ACTION_STOP)
            context.startService(i)
        }
    }

    private val executor = Executors.newSingleThreadExecutor()
    private val handler = android.os.Handler(Looper.getMainLooper())
    @Volatile private var running = false
    private var loopRunnable: Runnable? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                running = false
                stopForeground(true)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_START, null -> {
                startForegroundCompat()
                running = true
                postOnce()
                handler.removeCallbacksAndMessages(null)
                val period = periodMs(this)
                loopRunnable = Runnable {
                    if (!running) return@Runnable
                    postOnce()
                    handler.postDelayed(loopRunnable ?: return@Runnable, period)
                }
                handler.postDelayed(loopRunnable!!, period)
            }
        }
        return START_STICKY
    }

    private fun postOnce() {
        if (!running) return
        // Hand the network POST to a BACKGROUND executor: doing a blocking
        // HttpURLConnection on the main thread (as before) stalled the main
        // looper, so on a slow/unreachable socket the request threw with a
        // null message ("post failed: null") and never reached the server.
        val loc = currentLocation()
        if (loc == null) {
            Log.w(TAG, "no location available; skipping this tick")
            return
        }
        val payload = JSONObject()
            .put("lat", loc.latitude)
            .put("lng", loc.longitude)
            .put("accuracy", if (loc.hasAccuracy()) loc.accuracy else 0.0)
            .put("timestamp", loc.time.toString())
        executor.execute {
            runCatching { postLocation(payload) }
                .onFailure { e ->
                    Log.e(TAG, "post failed", e)
                }
        }
    }

    private fun currentLocation(): Location? {
        val lm = getSystemService(LocationManager::class.java) ?: return null
        val providers = buildList {
            if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)) add(LocationManager.GPS_PROVIDER)
            if (lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) add(LocationManager.NETWORK_PROVIDER)
        }
        // Prefer a fresh fix via the last-known of any enabled provider (best-effort
        // without a location request callback loop). If none, skip.
        for (p in providers) {
            runCatching { lm.getLastKnownLocation(p) }.getOrNull()?.let { return it }
        }
        return null
    }

    private fun postLocation(payload: JSONObject) {
        val token = ApiConfig.deviceToken(this) ?: return
        val base = ApiConfig.baseUrl(this).trimEnd('/')
        val conn = URL("$base/device/location").openConnection() as HttpURLConnection
        conn.requestMethod = "POST"
        conn.connectTimeout = 8_000
        conn.readTimeout = 15_000
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "application/json")
        conn.doOutput = true
        conn.outputStream.use { it.write(payload.toString().toByteArray()) }
        val code = conn.responseCode
        conn.disconnect()
        if (code !in 200..299) Log.w(TAG, "location upload HTTP $code")
    }

    private fun startForegroundCompat() {
        createChannel()
        val notification = Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("Live location active")
            .setContentText("Sharing location with the MDM server")
            .setSmallIcon(android.R.drawable.ic_menu_mylocation)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notification, android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION)
        } else {
            startForeground(NOTIF_ID, notification)
        }
    }

    private fun createChannel() {
        val nm = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(CHANNEL_ID, "Live location", NotificationManager.IMPORTANCE_LOW)
        nm.createNotificationChannel(channel)
    }

    override fun onDestroy() {
        running = false
        handler.removeCallbacksAndMessages(null)
        loopRunnable = null
        executor.shutdown()
        super.onDestroy()
    }
}
