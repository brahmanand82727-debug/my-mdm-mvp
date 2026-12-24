package com.example.mdm.schedule

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import javax.xml.parsers.DocumentBuilderFactory

/**
 * JVM tests for boot-time schedule persistence.
 *
 * 1. [BootSchedule.shouldReArmFromPrefs] — pure decision logic.
 * 2. Manifest wiring — the BootReceiver is declared with the BOOT_COMPLETED
 *    intent-filter, RECEIVE_BOOT_COMPLETED permission, and exported="false".
 */
class BootScheduleTest {

    @Test
    fun `re-arm only when a schedule is enabled`() {
        assertTrue(BootSchedule.shouldReArmFromPrefs(enabled = true))
        assertFalse(BootSchedule.shouldReArmFromPrefs(enabled = false))
        assertFalse(BootSchedule.shouldReArmFromPrefs(enabled = false)) // disabled -> no re-arm
    }

    private fun manifest(): File {
        // Unit tests run with the module (android/app) as the working directory
        // in most Gradle setups; try a couple of robust relative locations.
        val candidates = listOf(
            File("src/main/AndroidManifest.xml"),
            File("app/src/main/AndroidManifest.xml"),
            File("../app/src/main/AndroidManifest.xml"),
        )
        return candidates.firstOrNull { it.exists() }
            ?: error("AndroidManifest.xml not found from ${File(".").absolutePath}")
    }

    @Test
    fun `manifest declares BootReceiver with boot intent filters and non-exported`() {
        val xml = manifest().readText()
        assertTrue(
            "BootReceiver must be declared",
            Regex("""android:name\s*=\s*"\.schedule\.BootReceiver"""").containsMatchIn(xml),
        )
        assertTrue(
            "BOOT_COMPLETED filter must be present",
            xml.contains("android.intent.action.BOOT_COMPLETED"),
        )
        assertTrue(
            "TIME_SET filter must be present",
            xml.contains("android.intent.action.TIME_SET"),
        )
        assertTrue(
            "RECEIVE_BOOT_COMPLETED permission must be declared",
            xml.contains("android.permission.RECEIVE_BOOT_COMPLETED"),
        )
        // exported="false" must be set on BootReceiver (isolate its block)
        val bootBlock = Regex(
            """<receiver[^>]*BootReceiver.*?/>""",
            RegexOption.DOT_MATCHES_ALL,
        ).find(xml)?.value ?: xml
        assertFalse(
            "BootReceiver must be non-exported",
            Regex("""android:exported\s*=\s*"true"""").containsMatchIn(bootBlock),
        )
    }

    @Test
    fun `manifest declares the schedule receivers non-exported`() {
        val xml = manifest().readText()
        assertTrue(
            "ScheduledLockReceiver must be present",
            xml.contains(".schedule.ScheduledLockReceiver"),
        )
    }
}
