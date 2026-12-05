package app.befos.core.diagnostics

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test

/**
 * Stage 134. The client keeps a small, local account of its own trouble.
 *
 * The value is in the shape, not the numbers: a transport failure is not a server error, an
 * unreadable answer is neither, and none of these counters can name a person or a message.
 */
class ClientDiagnosticsTest {
    @Before
    fun setUp() = ClientDiagnostics.reset()

    @After
    fun tearDown() = ClientDiagnostics.reset()

    @Test
    fun `a request that never left is a network failure, not a server error`() {
        ClientDiagnostics.recordHttp(-1, 120)

        val snapshot = ClientDiagnostics.snapshot()
        assertEquals(1L, snapshot["requests"])
        assertEquals(1L, snapshot["networkFailures"])
        assertEquals(0L, snapshot["serverErrors"])
        assertEquals(0L, snapshot["successes"])
        assertEquals(120L, snapshot["slowestMs"])
    }

    @Test
    fun `a five hundred and a four hundred are counted apart`() {
        ClientDiagnostics.recordHttp(503, 20)
        ClientDiagnostics.recordHttp(422, 10)
        ClientDiagnostics.recordHttp(200, 30)

        val snapshot = ClientDiagnostics.snapshot()
        assertEquals(3L, snapshot["requests"])
        assertEquals(1L, snapshot["serverErrors"])
        assertEquals(1L, snapshot["clientErrors"])
        assertEquals(1L, snapshot["successes"])
        assertEquals(20L, snapshot["averageMs"])
        assertEquals(30L, snapshot["slowestMs"])
    }

    @Test
    fun `an unreadable answer is a decode failure`() {
        ClientDiagnostics.recordHttp(-2, 40)

        val snapshot = ClientDiagnostics.snapshot()
        assertEquals(1L, snapshot["decodeFailures"])
        assertEquals(0L, snapshot["networkFailures"])
        assertEquals(0L, snapshot["serverErrors"])
    }

    @Test
    fun `socket and sync trouble stay separate`() {
        ClientDiagnostics.recordSocketConnected()
        ClientDiagnostics.recordSocketDropped()
        ClientDiagnostics.recordSyncFailure()
        ClientDiagnostics.recordSendFailure()

        val snapshot = ClientDiagnostics.snapshot()
        assertEquals(1L, snapshot["socketConnects"])
        assertEquals(1L, snapshot["socketDrops"])
        assertEquals(1L, snapshot["syncFailures"])
        assertEquals(1L, snapshot["sendFailures"])
    }
}
