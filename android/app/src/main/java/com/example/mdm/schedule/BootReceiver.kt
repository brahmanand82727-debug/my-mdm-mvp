package com.example.mdm.schedule

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * Re-registers the scheduled lock alarm after a device reboot.
 *
 * Manifest:
 *   <receiver android:name=".schedule.BootReceiver" android:exported="false">
 *       <intent-filter>
 *           <action android:name="android.intent.action.BOOT_COMPLETED" />
 *           <action android:name="android.intent.action.TIME_SET" />
 *           <action android:name="android.intent.action.TIMEZONE_CHANGED" />
 *       </intent-filter>
 *   </receiver>
 *
 * Requires the RECEIVE_BOOT_COMPLETED permission (declared in the manifest).
 *
 * Android 14 note: the alarm itself is re-armed via PendingIntent.FLAG_IMMUTABLE
 * inside ScheduledLock.armNext (see there). This receiver does not create any
 * mutable PendingIntent.
 */
class BootReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action
        Log.i("BootReceiver", "received $action")
        BootSchedule.onBoot(context)
    }
}
