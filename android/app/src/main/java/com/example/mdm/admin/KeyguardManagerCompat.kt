package com.example.mdm.admin

import android.app.KeyguardManager
import android.content.Context

/** Thin wrapper so CommandRunner doesn't need SDK-level keyguard checks everywhere. */
object KeyguardManagerCompat {
    fun isKeyguardLocked(context: Context): Boolean {
        val km = context.getSystemService(KeyguardManager::class.java)
        return km?.isKeyguardLocked ?: false
    }
}
