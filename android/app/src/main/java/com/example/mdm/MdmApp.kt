package com.example.mdm

import android.app.Application
import androidx.work.WorkManager
import com.example.mdm.sync.MdmSyncWorker

class MdmApp : Application() {
    override fun onCreate() {
        super.onCreate()
        // Lightweight periodic sync (15 min minimum per WorkManager policy).
        WorkManager.getInstance(this).enqueueUniquePeriodicWork(
            "mdm-sync",
            androidx.work.ExistingPeriodicWorkPolicy.KEEP,
            androidx.work.PeriodicWorkRequestBuilder<MdmSyncWorker>(15, java.util.concurrent.TimeUnit.MINUTES)
                .build(),
        )
    }
}
