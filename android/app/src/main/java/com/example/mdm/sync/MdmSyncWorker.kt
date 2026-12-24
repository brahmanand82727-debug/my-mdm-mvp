package com.example.mdm.sync

import android.content.Context
import android.content.Intent
import android.util.Log
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.example.mdm.admin.MdmAdminController

/**
 * Periodic sync worker. Reads device status and posts it to the backend using
 * the locally cached JWT (see API client). Placeholder: currently logs and
 * broadcasts a status refresh; the actual HTTP call is wired in API.kt when
 * the backend base URL is configured.
 */
class MdmSyncWorker(context: Context, params: WorkerParameters) : Worker(context, params) {

    override fun doWork(): Result {
        val context = applicationContext
        val info = MdmAdminController.deviceInfo(context)
        Log.i("MdmSyncWorker", "status=$info")
        context.sendBroadcast(
            Intent("com.example.mdm.action.STATUS_UPDATED")
                .putExtra("status", info.toString())
                .addFlags(Intent.FLAG_RECEIVER_NOT_EXPORTED),
        )
        return Result.success()
    }
}
