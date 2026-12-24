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
import com.example.mdm.schedule.ScheduledLock
import com.example.mdm.update.UpdateChecker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

class MainActivity : AppCompatActivity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var statusText: TextView
    private lateinit var infoText: TextView
    private lateinit var scheduleStatus: TextView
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

        findViewById<Button>(R.id.btnActivateAdmin).setOnClickListener { activateAdmin() }
        findViewById<Button>(R.id.btnDeviceOwner).setOnClickListener { tryDeviceOwner() }
        findViewById<Button>(R.id.btnLock).setOnClickListener { runCommand("LOCK") }
        findViewById<Button>(R.id.btnRefresh).setOnClickListener { refresh() }
        findViewById<Button>(R.id.btnUpdate).setOnClickListener { checkUpdate() }

        setupScheduleUi()
        updateScheduleStatus()

        refresh()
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
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
}
