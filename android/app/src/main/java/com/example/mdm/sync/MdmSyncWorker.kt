package com.example.mdm.sync

import android.content.Context
import android.content.Intent
import android.util.Log
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.example.mdm.admin.MdmAdminController

/**
 * Periodic sync worker: delegates to [SyncEngine] (pull -> execute -> report).
 * Retries on transient failures; no-ops when not registered.
 */
class MdmSyncWorker(context: Context, params: WorkerParameters) : Worker(context, params) {

    override fun doWork(): Result {
        // syncOnce is suspend; doWork runs on a background thread, so block here.
        val res = kotlinx.coroutines.runBlocking { SyncEngine.syncOnce(applicationContext) }
        return when (res) {
            is SyncEngine.Result.Success -> {
                // Broadcast a status update for any UI listening.
                broadcastStatus(applicationContext, res.summary)
                Log.i(TAG, "sync: ${res.summary}")
                Result.success()
            }
            is SyncEngine.Result.Failure -> {
                if (res.reason.contains("not registered", ignoreCase = true)) {
                    Log.i(TAG, "not registered; skipping sync")
                    Result.success()
                } else {
                    Log.w(TAG, "sync failed: ${res.reason}")
                    Result.retry()
                }
            }
        }
    }

    private fun broadcastStatus(context: Context, summary: String) {
        val intent = Intent("com.example.mdm.action.STATUS_UPDATED")
            .putExtra("summary", summary)
        context.sendBroadcast(intent)
    }

    companion object {
        private const val TAG = "MdmSyncWorker"

        /** Enqueue a one-off immediate sync (UI "Sync Now" / after registration). */
        fun enqueueNow(context: Context) {
            androidx.work.WorkManager.getInstance(context).enqueue(
                androidx.work.OneTimeWorkRequestBuilder<MdmSyncWorker>().build(),
            )
        }
    }
}
