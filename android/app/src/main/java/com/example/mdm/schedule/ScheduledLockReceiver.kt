package com.example.mdm.schedule

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * Receives the scheduled alarm and runs the configured action (lock or notice),
 * then re-arms the alarm for the next occurrence.
 */
class ScheduledLockReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val result = ScheduledLock.performAction(context)
        Log.i("ScheduledLockReceiver", "fired -> $result")

        // Let the UI (if open) refresh.
        val refresh = Intent(context, com.example.mdm.MainActivity::class.java)
            .setAction("com.example.mdm.action.SCHEDULE_FIRED")
            .putExtra("result", result)
        context.sendBroadcast(refresh)
    }
}
