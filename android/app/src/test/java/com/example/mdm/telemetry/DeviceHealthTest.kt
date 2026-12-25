package com.example.mdm.telemetry

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JVM unit tests for the pure mapping/validation logic in DeviceHealth.
 * No Android framework services needed (constants are inlined).
 */
class DeviceHealthTest {

    // --- battery percentage mapping ---

    @Test
    fun batteryStatus_charging() {
        assertEquals(ChargingState.CHARGING, DeviceHealth.fromBatteryStatus(2))
    }

    @Test
    fun batteryStatus_discharging() {
        assertEquals(ChargingState.DISCHARGING, DeviceHealth.fromBatteryStatus(3))
    }

    @Test
    fun batteryStatus_full() {
        assertEquals(ChargingState.FULL, DeviceHealth.fromBatteryStatus(5))
    }

    @Test
    fun batteryStatus_unknown_and_invalid() {
        assertEquals(ChargingState.UNKNOWN, DeviceHealth.fromBatteryStatus(1))    // NOT_CHARGING
        assertEquals(ChargingState.UNKNOWN, DeviceHealth.fromBatteryStatus(0))    // UNKNOWN
        assertEquals(ChargingState.UNKNOWN, DeviceHealth.fromBatteryStatus(99))   // invalid
    }

    // --- network transport mapping ---

    @Test
    fun transport_wifi() {
        assertEquals(NetworkType.WIFI, DeviceHealth.fromTransport(1))
    }

    @Test
    fun transport_cellular() {
        assertEquals(NetworkType.CELLULAR, DeviceHealth.fromTransport(0))
    }

    @Test
    fun transport_other() {
        assertEquals(NetworkType.OTHER, DeviceHealth.fromTransport(9))    // ETHERNET
        assertEquals(NetworkType.OTHER, DeviceHealth.fromTransport(11))   // VPN
        assertEquals(NetworkType.OTHER, DeviceHealth.fromTransport(4))    // BLUETOOTH
        assertEquals(NetworkType.OTHER, DeviceHealth.fromTransport(47))   // USB
        assertEquals(NetworkType.OTHER, DeviceHealth.fromTransport(0x80000)) // WIFI_AWARE
    }

    @Test
    fun transport_offline_null() {
        assertEquals(NetworkType.OFFLINE, DeviceHealth.fromTransport(null))
    }

    @Test
    fun transport_unknown() {
        assertEquals(NetworkType.UNKNOWN, DeviceHealth.fromTransport(12345))
    }

    // --- sanitizeBattery ---

    @Test
    fun sanitizeBattery_clamps() {
        assertEquals(0, DeviceHealth.sanitizeBattery(-5))
        assertEquals(0, DeviceHealth.sanitizeBattery(null))
        assertEquals(100, DeviceHealth.sanitizeBattery(120))
        assertEquals(42, DeviceHealth.sanitizeBattery(42))
    }

    // --- DeviceHealth validation ---

    @Test(expected = IllegalArgumentException::class)
    fun deviceHealth_rejectsOversizedBattery() {
        DeviceHealth(batteryPercent = 101, chargingState = ChargingState.UNKNOWN,
            networkType = NetworkType.UNKNOWN, androidVersion = "15", sdkInt = 35)
    }

    @Test(expected = IllegalArgumentException::class)
    fun deviceHealth_rejectsNegativeBattery() {
        DeviceHealth(batteryPercent = -1, chargingState = ChargingState.UNKNOWN,
            networkType = NetworkType.UNKNOWN, androidVersion = "15", sdkInt = 35)
    }

    @Test
    fun deviceHealth_acceptsBoundaries() {
        val low = DeviceHealth(0, ChargingState.DISCHARGING, NetworkType.OFFLINE, null, null)
        val high = DeviceHealth(100, ChargingState.FULL, NetworkType.WIFI, "15", 35)
        assertEquals(0, low.batteryPercent)
        assertEquals(100, high.batteryPercent)
        assertNull(low.androidVersion)
        assertEquals("15", high.androidVersion)
        assertEquals(35, high.sdkInt)
    }

    @Test
    fun deviceHealth_observedAt_isUtcIso() {
        val h = DeviceHealth(50, ChargingState.DISCHARGING, NetworkType.WIFI, "14", 34)
        val iso = h.observedAt(0L) // 1970-01-01T00:00:00Z
        assertTrue(iso.endsWith("Z"))
        assertTrue(iso.startsWith("1970-01-01T00:00:00"))
    }
}