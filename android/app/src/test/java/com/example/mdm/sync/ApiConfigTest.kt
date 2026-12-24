package com.example.mdm.sync

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * JVM tests for [ApiConfig] pure helpers (no Android framework needed for the
 * URL normalisation logic; the Android Context parts are covered by compile +
 * instrumented/manual verification).
 */
class ApiConfigTest {

    @Test
    fun `normalize adds http scheme when missing`() {
        assertEquals("http://10.0.2.2:8000", ApiConfig.normalizeBaseUrl("10.0.2.2:8000"))
        assertEquals("http://example.com", ApiConfig.normalizeBaseUrl("example.com"))
    }

    @Test
    fun `normalize keeps scheme and strips trailing slash`() {
        assertEquals("https://api.example.com", ApiConfig.normalizeBaseUrl("https://api.example.com/"))
        assertEquals("http://10.0.2.2:8000", ApiConfig.normalizeBaseUrl("http://10.0.2.2:8000/"))
    }

    @Test
    fun `normalize leaves valid url unchanged`() {
        assertEquals("https://mdm.example.com/v1", ApiConfig.normalizeBaseUrl("https://mdm.example.com/v1"))
    }
}
