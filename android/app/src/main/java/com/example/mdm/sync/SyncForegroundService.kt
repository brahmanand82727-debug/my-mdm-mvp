package com.example.mdm.sync

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import com.example.mdm.admin.CommandRunner
import com.example.mdm.sync.SyncEngine
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.io.IOException

/**
 * Foreground sync service that holds a persistent OkHttp WebSocket to the backend
 * (/ws/device) so commands are pushed INSTANTLY (no polling). Also refreshes
 * last_seen via the backend heartbeat.
 *
 * - Auto-reconnect with exponential backoff on network drops.
 * - On a pushed command: executes via [CommandRunner], reports the result to
 *   /device/commands/{id}/result, and broadcasts to the UI.
 * - MdmSyncWorker (WorkManager) remains the fallback safety net (periodic pull).
 *
 * Started after registration / on app start when already registered; stopped by
 * ACTION_STOP or onDestroy.
 */
class SyncForegroundService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val tag = "SyncWS"
    private val client = OkHttpClient.Builder()
        .pingInterval(20, java.util.concurrent.TimeUnit.SECONDS)
        .build()

    private var ws: WebSocket? = null
    private var isConnected = false
    private var shouldRun = false
    private var attempt = 0

    /**
     * Short-interval polling fallback (independent of the WebSocket): every
     * [POLL_FALLBACK_SEC] seconds, pull and execute any queued commands via
     * [SyncEngine] so commands are NOT left stuck in 'queued' when the WS is
     * down/disconnected. Runs always (WS is only the instant path).
     */
    private var pollJob: kotlinx.coroutines.Job? = null
    private suspend fun pollLoop() {
        while (shouldRun) {
            try {
                val summary = SyncEngine.syncOnce(applicationContext)
                Log.d(tag, "poll fallback: $summary")
            } catch (e: Exception) {
                Log.w(tag, "poll fallback error: ${e.message}")
            }
            kotlinx.coroutines.delay(POLL_FALLBACK_SEC * 1000L)
        }
    }

    private fun startPollLoop() {
        pollJob?.cancel()
        pollJob = scope.launch { pollLoop() }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                closeSocket()
                stopForegroundCompat()
                stopSelf()
                return START_NOT_STICKY
            }
            else -> {
                ensureForeground()
                shouldRun = true
                attempt = 0
                // Bugfix (PR #17): re-register/rebind must tear down any existing
                // socket so the freshly saved device token (SharedPreferences) is
                // used instead of keeping a stale WS open with the old token.
                closeSocket()
                startPollLoop()
                // Pull once immediately so queued commands from before the WS
                // (or during a drop) are picked up right away.
                scope.launch {
                    runCatching { SyncEngine.syncOnce(applicationContext) }
                        .onFailure { Log.w(tag, "immediate sync failed: ${it.message}") }
                }
                connect()
            }
        }
        return START_STICKY
    }

    private fun ensureForeground() {
        val mgr = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(CHANNEL, "MDM sync", NotificationManager.IMPORTANCE_LOW)
            mgr.createNotificationChannel(ch)
        }
        val notif = Notification.Builder(this, CHANNEL)
            .setContentTitle("MDM sync (WebSocket)")
            .setContentText("Connected/pending — live command channel")
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun stopForegroundCompat() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(Service.STOP_FOREGROUND_REMOVE)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(true)
        }
    }

    private val baseUrl: String
        get() = ApiConfig.baseUrl(this).trimEnd('/')

    private fun connect() {
        val token = ApiConfig.deviceToken(this) ?: run {
            Log.w(tag, "no device token; not connected")
            scheduleReconnect()
            return
        }
        val url = "$baseUrl/ws/device"
        val req = Request.Builder()
            .url(url)
            .header("Authorization", "Bearer $token")
            .build()

        val current = ws
        if (current != null && isConnected) return

        val newWs = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                attempt = 0
                isConnected = true
                Log.i(tag, "WS open: $url")
                broadcastStatus("WS connected")
                // Catch up on anything queued while the socket was down.
                scope.launch {
                    runCatching { SyncEngine.syncOnce(applicationContext) }
                        .onFailure { Log.w(tag, "sync-on-open failed: ${it.message}") }
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                handleIncoming(text)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                Log.i(tag, "WS closing $code $reason")
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                // Server-initiated close (e.g. 1012 service restart) or normal close:
                // the previous code did not reconnect here, leaving the WS dead.
                isConnected = false
                Log.i(tag, "WS closed $code $reason -> scheduling reconnect")
                if (shouldRun) scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                isConnected = false
                Log.w(tag, "WS failure: ${t.message}", t)
                broadcastStatus("WS disconnected: ${t.message}")
                closeSocket()
                if (shouldRun) scheduleReconnect()
            }
        })
        ws = newWs
    }

    private fun handleIncoming(text: String) {
        val val_ = runCatching { JSONObject(text) }.getOrNull() ?: return
        when (val_.optString("type")) {
            "hello", "ping" -> { /* keepalive; ignore */ }
            "command" -> {
                val commandId = val_.optString("command_id")
                val command = val_.optString("command")
                if (commandId.isBlank() || command.isBlank()) return
                val args = mutableMapOf<String, String>()
                val p = val_.optJSONObject("params")
                if (p != null) {
                    val keys = p.keys()
                    while (keys.hasNext()) {
                        val k = keys.next()
                        args[k] = p.opt(k).toString()
                    }
                }
                scope.launch {
                    val result = withContext(Dispatchers.IO) {
                        runCatching { CommandRunner.run(this@SyncForegroundService, command, args) }
                    }.getOrElse { CommandRunner.CommandResult.Failure(command, it.message ?: "exec error") }
                    // Report result back to the backend (poll fallback / audit).
                    reportResult(commandId, result)
                    CommandRunner.broadcastResult(this@SyncForegroundService, result)
                    Log.i(tag, "executed $command -> $result")
                }
            }
            else -> Log.d(tag, "unsupported WS message: $text")
        }
    }

    private suspend fun reportResult(commandId: String, result: CommandRunner.CommandResult) {
        try {
            val base = baseUrl
            val token = ApiConfig.deviceToken(this) ?: return
            val body = org.json.JSONObject()
                .put("status", if (result is CommandRunner.CommandResult.Success) "done" else "failed")
                .put("detail", result.toString().take(500))
            val conn = java.net.URL("$base/device/commands/$commandId/result").openConnection()
                as java.net.HttpURLConnection
            conn.requestMethod = "POST"
            conn.connectTimeout = 8_000
            conn.readTimeout = 8_000
            conn.setRequestProperty("Authorization", "Bearer $token")
            conn.setRequestProperty("Content-Type", "application/json")
            conn.doOutput = true
            conn.outputStream.use { it.write(body.toString().toByteArray()) }
            val code = conn.responseCode
            if (code !in 200..299) Log.w(tag, "reportResult HTTP $code for $commandId")
            conn.disconnect()
        } catch (e: Exception) {
            Log.w(tag, "reportResult failed", e)
        }
    }

    private fun scheduleReconnect() {
        scope.launch {
            if (!shouldRun) return@launch
            val delayMs = (1_000L shl minOf(attempt, 5)).coerceAtMost(30_000L) // 1,2,4,8,16,30s
            attempt++
            Log.d(tag, "reconnecting in ${delayMs}ms (attempt $attempt)")
            kotlinx.coroutines.delay(delayMs)
            if (shouldRun) connect()
        }
    }

    private fun closeSocket() {
        runBlocking { ws?.close(1000, null) }
        ws = null
    }

    private fun broadcastStatus(summary: String) {
        val intent = Intent("com.example.mdm.action.STATUS_UPDATED")
            .putExtra("summary", summary)
        sendBroadcast(intent)
    }

    override fun onDestroy() {
        shouldRun = false
        pollJob?.cancel()
        closeSocket()
        stopForegroundCompat()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "SyncForegroundService"
        private const val CHANNEL = "mdm_sync_ws"
        private const val NOTIF_ID = 1002
        /** Short-interval polling fallback so queued commands are never stuck. */
        private const val POLL_FALLBACK_SEC = 5L

        const val ACTION_START = "com.example.mdm.action.WS_SYNC_START"
        const val ACTION_STOP = "com.example.mdm.action.WS_SYNC_STOP"

        fun start(context: Context) {
            val i = Intent(context, SyncForegroundService::class.java).setAction(ACTION_START)
            try {
                context.startForegroundService(i)
            } catch (e: Exception) {
                runCatching { context.startService(i) } // fallback if foreground start not allowed
            }
        }

        fun stop(context: Context) {
            val i = Intent(context, SyncForegroundService::class.java).setAction(ACTION_STOP)
            context.startService(i)
        }
    }
}