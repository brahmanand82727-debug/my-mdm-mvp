package com.example.mdm

import android.os.Build
import android.os.Bundle
import android.util.Log
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.example.mdm.admin.CommandRunner
import com.example.mdm.admin.MdmAdminController
import com.example.mdm.update.UpdateChecker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

class MainActivity : AppCompatActivity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var statusText: TextView
    private lateinit var infoText: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        statusText = findViewById(R.id.statusText)
        infoText = findViewById(R.id.infoText)

        // Android 14+ runtime notification permission.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(this, android.Manifest.permission.POST_NOTIFICATIONS)
        }

        findViewById<Button>(R.id.btnActivateAdmin).setOnClickListener { activateAdmin() }
        findViewById<Button>(R.id.btnDeviceOwner).setOnClickListener { tryDeviceOwner() }
        findViewById<Button>(R.id.btnLock).setOnClickListener { runCommand("LOCK") }
        findViewById<Button>(R.id.btnRefresh).setOnClickListener { refresh() }
        findViewById<Button>(R.id.btnUpdate).setOnClickListener { checkUpdate() }

        refresh()
    }

    private fun activateAdmin() {
        val intent = MdmAdminController.adminActivationIntent(this)
        if (intent == null) {
            toast("Device Admin already active")
        } else {
            startActivity(intent)
        }
    }

    private fun tryDeviceOwner() {
        // Device Owner can only be granted on a fresh/reset device with no
        // accounts. On 192.168.1.8 we intentionally stay in Device Admin mode.
        val result = MdmAdminController.enrollAsDeviceOwner(this)
        result.fold(
            onSuccess = { toast("Device Owner granted") },
            onFailure = { toast("Device Owner failed (expected if not fresh): ${it.message}") },
        )
        refresh()
    }

    private fun runCommand(action: String) {
        val result = CommandRunner.run(this, action)
        toast(result.toString())
        refresh()
    }

    private fun checkUpdate() {
        val checker = UpdateChecker(this)
        scope.launch {
            val info = checker.checkForUpdate()
            if (info == null) {
                toast(R.string.no_update)
                return@launch
            }
            val apk = checker.downloadVerified(info)
            if (apk == null) {
                toast("Update download/checksum verification failed")
                return@launch
            }
            toast("Verified update ${info.latestVersion} — opening installer")
            checker.launchInstaller(apk)
        }
    }

    private fun refresh() {
        val info = MdmAdminController.deviceInfo(this)
        val admin = MdmAdminController.isAdminActive(this)
        val owner = MdmAdminController.isDeviceOwner(this)
        statusText.text = buildString {
            append(if (admin) "Device Admin: ACTIVE" else "Device Admin: inactive")
            append("\nDevice Owner: ")
            append(if (owner) "YES" else "NO")
            append("\n\n")
            append("admin_component: ")
            append(MdmAdminController.adminComponent.flattenToString())
        }
        infoText.text = info.entries.joinToString("\n") { "${it.key} = ${it.value}" }
        Log.d("MainActivity", "status=$statusText")
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
    private fun toast(resId: Int) = toast(getString(resId))
}
