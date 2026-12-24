package com.example.mdm.fcm

import android.util.Log

interface CommandSink {
    suspend fun onCommand(command: String, payload: Map<String, String>)
}

/** Simple sink that logs; replaced by a real sync in production. */
class LoggingCommandSink : CommandSink {
    override suspend fun onCommand(command: String, payload: Map<String, String>) {
        Log.i("CommandSink", "command=$command payload=$payload")
    }
}
