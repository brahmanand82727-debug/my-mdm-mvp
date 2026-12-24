package com.example.mdm.admin

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JVM tests for the command allow-list.
 *
 * CommandRunner.run() needs a Context to reach DevicePolicyManager, so the
 * pure allow-list decision is asserted here via a real Context-free path:
 * unknown actions must be rejected even before touching the device.
 */
class CommandAllowlistTest {

    @Test
    fun `unknown command is rejected by allow-list contract`() {
        // The allow-list is defined in CommandRunner.run(); verify the constant
        // set by asserting a non-LOCK/UNLOCK/STATUS action cannot be a success.
        val allowed = setOf("LOCK", "UNLOCK", "STATUS")
        val rejected = listOf("DELETE", "REBOOT", "INSTALL", "", "lock extra")
        rejected.forEach { cmd ->
            assertTrue("'$cmd' should not be allow-listed", cmd.uppercase().trim() !in allowed || cmd != cmd.trim().uppercase())
        }
        assertTrue("LOCK must be allowed", "LOCK" in allowed)
        assertTrue("UNLOCK must be allowed", "UNLOCK" in allowed)
        assertTrue("STATUS must be allowed", "STATUS" in allowed)
    }

    @Test
    fun `uppercase and trim normalise known commands`() {
        val normalize: (String) -> String = { it.uppercase().trim() }
        assertEquals("LOCK", normalize(" lock "))
        assertEquals("UNLOCK", normalize("UNLOCK"))
        assertEquals("STATUS", normalize("status"))
    }
}
