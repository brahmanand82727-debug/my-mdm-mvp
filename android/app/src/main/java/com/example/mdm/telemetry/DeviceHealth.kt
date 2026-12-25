package com.example.mdm.telemetry

/**
 * Typed device-health snapshot collected from the device and reported to the
 * backend. Privacy-safe: battery, coarse network type, and Android version/SDK
 * only. No SSID, IP, passwords, browsing data, or installed-app lists.
 *
 * Pure mapping/validation lives here so it can be unit-tested without Android
 * system services.
 */
data class DeviceHealth(
    val batteryPercent: Int,
    val chargingState: ChargingState,
    val networkType: NetworkType,
    val androidVersion: String?,
    val sdkInt: Int?
) {
    init {
        require(batteryPercent in 0..100) { "batteryPercent out of range: $batteryPercent" }
    }

    /** ISO-8601 UTC timestamp of when this snapshot was collected. */
    fun observedAt(epochMillis: Long): String =
        java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", java.util.Locale.US)
            .apply { timeZone = java.util.TimeZone.getTimeZone("UTC") }
            .format(java.util.Date(epochMillis))

    companion object {
        // Android constant values (inlined so this file stays JVM-testable):
        //   BatteryManager.BATTERY_STATUS_*: 2=CHARGING, 3=DISCHARGING, 5=FULL
        //   NetworkCapabilities.TRANSPORT_*: 0=CELLULAR, 1=WIFI, 9=ETHERNET, 11=VPN,
        //     4=BLUETOOTH, 47=USB, 0x80000=WIFI_AWARE
        /** Map BatteryManager.BATTERY_STATUS_* to our enum. */
        fun fromBatteryStatus(status: Int): ChargingState = when (status) {
            2 -> ChargingState.CHARGING      // BATTERY_STATUS_CHARGING
            3 -> ChargingState.DISCHARGING   // BATTERY_STATUS_DISCHARGING
            5 -> ChargingState.FULL          // BATTERY_STATUS_FULL
            else -> ChargingState.UNKNOWN    // NOT_CHARGING/UNKNOWN/invalid
        }

        /** Map a NetworkCapabilities primary-transport value to our coarse network type.
         * null means no active network (offline/unknown).
         */
        fun fromTransport(transport: Int?): NetworkType = when (transport) {
            null -> NetworkType.OFFLINE
            0 -> NetworkType.CELLULAR
            1 -> NetworkType.WIFI
            9, 4, 11, 47, 0x80000 -> NetworkType.OTHER
            else -> NetworkType.UNKNOWN
        }

        /** Validate + clamp a raw battery percentage read from a system service. */
        fun sanitizeBattery(raw: Int?): Int = when {
            raw == null -> 0
            raw < 0 -> 0
            raw > 100 -> 100
            else -> raw
        }
    }
}

enum class ChargingState { CHARGING, DISCHARGING, FULL, UNKNOWN }

enum class NetworkType { WIFI, CELLULAR, OFFLINE, OTHER, UNKNOWN }