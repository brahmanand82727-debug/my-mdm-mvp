package com.example.mdm

import android.os.Build
import android.os.Bundle
import android.util.Log
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.example.mdm.admin.CommandRunner
import com.example.mdm.admin.MdmAdminController
import com.example.mdm.admin.PermissionWizard
import com.example.mdm.schedule.ScheduledLock
import com.example.mdm.sync.ApiConfig
import com.example.mdm.sync.MdmSyncWorker
import com.example.mdm.sync.SyncForegroundService
import com.example.mdm.sync.SyncEngine
import com.example.mdm.update.UpdateChecker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var statusText: TextView
    private lateinit var infoText: TextView
    private lateinit var scheduleStatus: TextView
    private lateinit var onboardingStatus: TextView
    private lateinit var locationUsageStatus: TextView
    private lateinit var permissionsHint: TextView
    private lateinit var setupAllStatus: TextView
    private lateinit var etBaseUrl: android.widget.EditText
    private lateinit var spinnerDay: Spinner
    private lateinit var spinnerTime: Spinner

    private val dayNames = arrayOf(
        "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
    )

    private val timeOptions = (0..23).flatMap { h ->
        (0..59 step 5).map { m ->
            "%02d:%02d".format(h, m)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        statusText = findViewById(R.id.statusText)
        infoText = findViewById(R.id.infoText)

        // Backend onboarding: load saved base URL, wire register/sync buttons.
        etBaseUrl = findViewById(R.id.etBaseUrl)
        onboardingStatus = findViewById(R.id.onboardingStatus)
        etBaseUrl.setText(ApiConfig.baseUrl(this))
        findViewById<Button>(R.id.btnRegister).setOnClickListener { registerAndConnect() }
        findViewById<Button>(R.id.btnSyncNow).setOnClickListener { syncNow() }
        updateOnboardingStatus()

        findViewById<Button>(R.id.btnActivateAdmin).setOnClickListener { activateAdmin() }
        findViewById<Button>(R.id.btnDeviceOwner).setOnClickListener { tryDeviceOwner() }
        findViewById<Button>(R.id.btnLock).setOnClickListener { runCommand("LOCK") }
        findViewById<Button>(R.id.btnRefresh).setOnClickListener { refresh() }
        findViewById<Button>(R.id.btnUpdate).setOnClickListener { checkUpdate() }
        setupAllStatus = findViewById(R.id.setupAllStatus)
        findViewById<Button>(R.id.btnSetupAll).setOnClickListener { startSetupAll() }

        setupScheduleUi()
        updateScheduleStatus()

        // v1.2.0: location / usage section.
        locationUsageStatus = findViewById(R.id.locationUsageStatus)
        permissionsHint = findViewById(R.id.permissionsHint)
        findViewById<Button>(R.id.btnFixLocation).setOnClickListener {
            runCommand("LOCATION")
        }
        findViewById<Button>(R.id.btnUsageNow).setOnClickListener {
            runCommand("REPORT_USAGE")
        }
        findViewById<Button>(R.id.btnStartLive).setOnClickListener {
            runCommand("START_LIVE_LOCATION")
        }
        findViewById<Button>(R.id.btnStopLive).setOnClickListener {
            runCommand("STOP_LIVE_LOCATION")
        }
        findViewById<Button>(R.id.btnGrantPermissions).setOnClickListener { grantPermissions() }
        updateLocationUsageStatus()

        // If already registered, (re)start the WebSocket foreground service so
        // commands arrive instantly even when this app is in the background.
        if (ApiConfig.deviceToken(this).isNullOrBlank().not()) {
            SyncForegroundService.start(this)
        }

        refresh()
    }

    override fun onResume() {
        super.onResume()
        renderSetupStatus()
    }


    private fun setupScheduleUi() {
        spinnerDay = findViewById(R.id.spinnerDay)
        spinnerTime = findViewById(R.id.spinnerTime)
        scheduleStatus = findViewById(R.id.scheduleStatus)

        spinnerDay.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            dayNames,
        )
        spinnerTime.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            timeOptions,
        )

        // Restore the currently configured selections.
        val dow = ScheduledLock.getDayOfWeek(this)
        if (dow in 0..6) spinnerDay.setSelection(dow)
        val hhmm = "%02d:%02d".format(ScheduledLock.getHour(this), ScheduledLock.getMinute(this))
        val idx = timeOptions.indexOf(hhmm)
        if (idx >= 0) spinnerTime.setSelection(idx)

        findViewById<Button>(R.id.btnScheduleSet).setOnClickListener { setSchedule() }
        findViewById<Button>(R.id.btnScheduleClear).setOnClickListener { clearSchedule() }
    }

    private fun setSchedule() {
        val sel = spinnerTime.selectedItem as String
        val hour = sel.substringBefore(':').toInt()
        val minute = sel.substringAfter(':').toInt()
        val ok = ScheduledLock.schedule(
            context = this,
            dayOfWeek = spinnerDay.selectedItemPosition,
            hour = hour,
            minute = minute,
            noticeOnly = false,
        )
        if (ok) {
            toast("Schedule saved (next occurrence armed)")
        } else {
            toast("Invalid schedule")
        }
        updateScheduleStatus()
    }

    private fun clearSchedule() {
        ScheduledLock.cancel(this)
        toast("Schedule cancelled")
        updateScheduleStatus()
    }

    private fun updateScheduleStatus() {
        if (!ScheduledLock.isScheduled(this)) {
            scheduleStatus.text = "No schedule set"
            return
        }
        val day = dayNames[ScheduledLock.getDayOfWeek(this)]
        val hhmm = "%02d:%02d".format(ScheduledLock.getHour(this), ScheduledLock.getMinute(this))
        val kind = if (ScheduledLock.isNoticeOnly(this)) "reminder only" else "lock"
        scheduleStatus.text = "Set: $day at $hhmm ($kind)"
    }

    private fun activateAdmin() {
        val intent = MdmAdminController.adminActivationIntent(this)
        startActivity(intent)
    }

    private fun tryDeviceOwner() {
        // Device Owner requires a fresh/reset device with no accounts.
        val result = MdmAdminController.enrollAsDeviceOwner(this)
        result.fold(
            onSuccess = { intent ->
                toast("Device Owner activation shown. If the device is not fresh, the system will reject it.")
                startActivity(intent)
            },
            onFailure = { toast("Device Owner failed (expected if not fresh): ${it.message}") },
        )
        refresh()
    }

    /** One-button guided permission setup (modular PermissionWizard). */
    private fun startSetupAll() {
        val wizard = PermissionWizard(this)
        setupAllStatus.text = "Opening setup… tap each prompt as it appears."
        wizard.onStep = { step -> setupAllStatus.text = step }
        wizard.onDone = { allOk ->
            setupAllStatus.text =
                if (allOk) "✅ All permissions active\n" + wizard.status()
                else "Still needing attention:\n" + wizard.status()
            refresh()
        }
        wizard.setupAll()
    }

    /** Live ✅/❌ snapshot, refreshed on every resume. */
    private fun renderSetupStatus() {
        val wizard = PermissionWizard(this)
        setupAllStatus.text =
            if (wizard.missingCount() == 0) "✅ All permissions active\n" + wizard.status()
            else "⚠ ${wizard.missingCount()} missing\n" + wizard.status()
        updateLocationUsageStatus()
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
                toast("Up to date")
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
        statusText.text = buildString {
            append("Device Admin: ")
            append(if (MdmAdminController.isAdminActive(this@MainActivity)) "ACTIVE" else "inactive")
            append("\nDevice Owner: ")
            append(if (MdmAdminController.isDeviceOwner(this@MainActivity)) "YES" else "NO")
            append("\n")
        }
        infoText.text = info.entries.joinToString("\n") { "${it.key} = ${it.value}" }
        Log.d("MainActivity", "status=$statusText")
        updateLocationUsageStatus()
    }

    private fun hasLocationPermission(): Boolean {
        val fine = android.Manifest.permission.ACCESS_FINE_LOCATION
        val coarse = android.Manifest.permission.ACCESS_COARSE_LOCATION
        return checkSelfPermission(fine) == android.content.pm.PackageManager.PERMISSION_GRANTED ||
            checkSelfPermission(coarse) == android.content.pm.PackageManager.PERMISSION_GRANTED
    }

    private fun hasBackgroundLocation(): Boolean =
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.Q) {
            runCatching {
                val appOps = getSystemService(android.app.AppOpsManager::class.java) ?: return false
                val m = appOps.javaClass.methods.firstOrNull {
                    it.name == "checkOpNoThrow" && it.parameterTypes.size == 3 &&
                        it.parameterTypes[0].name == "int" && it.parameterTypes[1].name == "int" &&
                        it.parameterTypes[2].name == "java.lang.String"
                } ?: return false
                val mode = m.invoke(appOps, "android:access_background_location",
                    android.os.Process.myUid(), packageName) as Int
                mode == android.app.AppOpsManager.MODE_ALLOWED
            }.getOrDefault(false)
        } else true

    /** Opens the system settings that grant the permissions we need. */
    private fun grantPermissions() {
        val intents = mutableListOf<android.content.Intent>()
        if (!hasLocationPermission()) {
            intents += android.content.Intent(
                android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                android.net.Uri.parse("package:$packageName"),
            )
        }
        // Usage access is a special permission list; its own settings entry:
        intents += android.content.Intent(
            android.provider.Settings.ACTION_USAGE_ACCESS_SETTINGS
        )
        if (intents.isNotEmpty()) {
            runCatching { startActivity(intents.first()) }
        }
    }

    private fun updateLocationUsageStatus() {
        val loc = if (hasLocationPermission()) "granted" else "MISSING"
        val bg = if (hasBackgroundLocation()) "on" else "off"
        val usage = if (com.example.mdm.admin.UsageUploader.hasUsageAccess(this)) "granted" else "MISSING"
        locationUsageStatus.text = buildString {
            append("Location: ")
            append(loc)
            append(" (background ")
            append(bg)
            append(")\nUsage Access: ")
            append(usage)
        }
        permissionsHint.text =
            if (loc == "MISSING" || usage == "MISSING") {
                "One-time setup: tap \"Grant permissions / open settings\" to enable Location (Allow all the time if you need live location) and Usage Access."
            } else ""
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_LONG).show()

    private fun updateOnboardingStatus() {
        val token = ApiConfig.deviceToken(this)
        val base = ApiConfig.baseUrl(this)
        onboardingStatus.text = if (!token.isNullOrBlank()) {
            "Registered ✓\n$base"
        } else {
            "Not registered — set the URL and tap Register & Connect"
        }
    }

    /** POST /auth/register, save base URL + device id + JWT, then enqueue a sync. */
    private fun registerAndConnect() {
        val raw = etBaseUrl.text?.toString()?.trim().orEmpty()
        if (raw.isBlank()) {
            toast("Enter a backend URL first")
            return
        }
        val base = ApiConfig.normalizeBaseUrl(raw)
        etBaseUrl.setText(base)
        scope.launch {
            onboardingStatus.text = "Connecting to $base …"
            val reg: Pair<Boolean, String> = withContext(Dispatchers.IO) {
                try {
                    val body = JSONObject().put("device_name", deviceName())
                    val conn = java.net.URL("$base/auth/register").openConnection() as java.net.HttpURLConnection
                    conn.requestMethod = "POST"
                    conn.connectTimeout = 10_000
                    conn.readTimeout = 20_000
                    conn.setRequestProperty("Content-Type", "application/json")
                    conn.doOutput = true
                    conn.outputStream.use { it.write(body.toString().toByteArray()) }
                    val code = conn.responseCode
                    val text = conn.inputStream.bufferedReader().use { it.readText() }
                    conn.disconnect()
                    if (code !in 200..299) {
                        false to "HTTP $code: ${text.take(200)}"
                    } else {
                        val json = JSONObject(text)
                        val deviceId = json.getString("device_id")
                        val token = json.getString("token")
                        ApiConfig.saveDevice(this@MainActivity, deviceId, token)
                        ApiConfig.setBaseUrl(this@MainActivity, base)
                        true to deviceId
                    }
                } catch (e: Exception) {
                    false to (e.message ?: e::class.java.simpleName)
                }
            }
            if (reg.first) {
                updateOnboardingStatus()
                toast("Registered & connected: ${reg.second}")
                MdmSyncWorker.enqueueNow(this@MainActivity)
                SyncForegroundService.start(this@MainActivity) // instant WS channel
                refresh()
                syncNow()
            } else {
                onboardingStatus.text = "Register failed: ${reg.second}"
                toast("Registration failed: ${reg.second}")
            }
        }
    }

    private fun syncNow() {
        if (ApiConfig.deviceToken(this).isNullOrBlank()) {
            onboardingStatus.text = "Not registered — tap Register & Connect first"
            toast("Not registered yet")
            return
        }
        onboardingStatus.text = "Syncing …"
        scope.launch {
            val res = withContext(Dispatchers.IO) { SyncEngine.syncOnce(this@MainActivity) }
            when (res) {
                is SyncEngine.Result.Success -> {
                    onboardingStatus.text = "Synced ✓\n${res.summary}"
                    toast("Sync done")
                }
                is SyncEngine.Result.Failure -> {
                    onboardingStatus.text = "Sync failed: ${res.reason}"
                    toast("Sync failed: ${res.reason}")
                }
            }
            refresh()
        }
    }

    private fun deviceName(): String =
        android.os.Build.MODEL + " (" + android.os.Build.DEVICE + ")"
}
