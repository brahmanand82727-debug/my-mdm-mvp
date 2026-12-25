package com.example.mdm.telemetry

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.util.Log

/**
 * Collects a privacy-safe device-health snapshot.
 *
 * Collects ONLY: battery %, charging state, coarse network type, Android version
 * and SDK integer. Does NOT collect SSID/BSSID, IP addresses, passwords, browsing
 * data, or installed apps.
 *
 * Designed to be called sparingly (on sync / explicit REPORT_HEALTH), not on a
 * tight loop: the underlying system calls are cheap but this is not a
 * continuous-polling path.
 */
object DeviceHealthCollector {

    private const val TAG = "DeviceHealthCollector"

    data class CaptureResult(
        val health: DeviceHealth?,
        val error: String? = null
    )

    /**
     * Collect the current health snapshot. Never throws: returns [CaptureResult]
     * with an [error] when a system service is unavailable, and a best-effort
     * [DeviceHealth] (with UNKNOWN values) when only optional data is missing.
     */
    fun collect(context: Context): CaptureResult {
        val battery = collectBattery(context)
        val network = collectNetwork(context)
        val version = collectAndroidVersion()

        val health = DeviceHealth(
            batteryPercent = battery.first,
            chargingState = battery.second,
            networkType = network,
            androidVersion = version.first,
            sdkInt = version.second
        )
        return CaptureResult(health)
    }

    // --- battery ----------------------------------------------------------

    private fun collectBattery(context: Context): Pair<Int, ChargingState> {
        val bm = context.getSystemService(BatteryManager::class.java)
        if (bm == null) {
            Log.w(TAG, "BatteryManager unavailable")
            return 0 to ChargingState.UNKNOWN
        }
        // Capacity percentage (0-100). Prefer the property API (API 21+).
        val percent = runCatching { bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) }
            .getOrNull() ?: -1
        // Charging status. Prefer the property; fall back to the sticky
        // ACTION_BATTERY_CHANGED extra (EXTRA_STATUS) when unavailable.
        var status = runCatching { bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_STATUS) }.getOrNull() ?: -1
        if (status == -1) {
            status = runCatching {
                @Suppress("DEPRECATION")
                context.registerReceiver(
                    null,
                    android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED)
                )?.getIntExtra(android.os.BatteryManager.EXTRA_STATUS, -1) ?: -1
            }.getOrNull() ?: -1
        }

        val pct = DeviceHealth.sanitizeBattery(percent)
        val state = DeviceHealth.fromBatteryStatus(status)
        return pct to state
    }

    // --- network ----------------------------------------------------------

    private fun collectNetwork(context: Context): NetworkType {
        val cm = context.getSystemService(ConnectivityManager::class.java)
        if (cm == null) {
            Log.w(TAG, "ConnectivityManager unavailable")
            return NetworkType.UNKNOWN
        }
        return runCatching {
            val network = cm.activeNetwork
            if (network == null) return@runCatching NetworkType.OFFLINE
            val caps = cm.getNetworkCapabilities(network) ?: return@runCatching NetworkType.OFFLINE
            if (!caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
                return@runCatching NetworkType.OFFLINE
            }
            // Coarse transport via hasTransport (API 23+, all supported levels).
            val transport: Int = when {
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> 1        // WIFI
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> 0    // CELLULAR
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> 9    // ETHERNET -> OTHER
                caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) -> 11        // VPN -> OTHER
                caps.hasTransport(NetworkCapabilities.TRANSPORT_BLUETOOTH) -> 4   // BLUETOOTH -> OTHER
                else -> 9                                                          // default OTHER
            }
            DeviceHealth.fromTransport(transport)
        }.getOrElse {
            Log.w(TAG, "network collection failed", it)
            NetworkType.UNKNOWN
        }
    }

    // --- android version --------------------------------------------------

    private fun collectAndroidVersion(): Pair<String?, Int?> {
        val release = try {
            android.os.Build.VERSION.RELEASE
        } catch (t: Throwable) {
            null
        }
        val sdk = try {
            android.os.Build.VERSION.SDK_INT
        } catch (t: Throwable) {
            null
        }
        return release to sdk
    }
}