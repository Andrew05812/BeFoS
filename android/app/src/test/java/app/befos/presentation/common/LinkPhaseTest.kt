package app.befos.presentation.common

import app.befos.data.offline.OutboxState
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The five words the strip above the tabs can say, and the evidence each one needs.
 *
 * The rule the table below is really testing: **nothing is claimed without a measurement behind
 * it.** The radio being back is not the server being back, and the app only says the second thing
 * when the timestamp of the last real answer is older than the moment the link returned. A screen
 * that guessed it would be promising a probe it never ran.
 */
class LinkPhaseTest {

    private val idle = OutboxState()

    @Test
    fun `a phone with no network is offline, whatever else is true`() {
        assertEquals(
            LinkPhase.OFFLINE,
            linkPhase(online = false, cameBackAtMs = 0, lastSuccessAtMs = 9_000, outbox = idle),
        )
        // Even while the queue is full: nothing can leave this device, and «отправляем» would
        // promise a send the radio is not going to carry.
        assertEquals(
            LinkPhase.OFFLINE,
            linkPhase(
                online = false,
                cameBackAtMs = 0,
                lastSuccessAtMs = 0,
                outbox = OutboxState(pending = 3),
            ),
        )
    }

    @Test
    fun `a link that came back and has not been answered yet is restoring, not healthy`() {
        assertEquals(
            LinkPhase.RECONNECTING,
            linkPhase(online = true, cameBackAtMs = 10_000, lastSuccessAtMs = 9_000, outbox = idle),
        )
    }

    @Test
    fun `the first answer since the link returned closes the restoring notice`() {
        assertEquals(
            LinkPhase.ONLINE,
            linkPhase(online = true, cameBackAtMs = 10_000, lastSuccessAtMs = 12_000, outbox = idle),
        )
        // A link that has never dropped has no return moment, and a phone that has been online all
        // day must not be told its connection is being restored.
        assertEquals(
            LinkPhase.ONLINE,
            linkPhase(online = true, cameBackAtMs = 0, lastSuccessAtMs = 0, outbox = idle),
        )
    }

    @Test
    fun `something owed to the server is sending, even on a healthy link`() {
        assertEquals(
            LinkPhase.SYNCING,
            linkPhase(
                online = true,
                cameBackAtMs = 0,
                lastSuccessAtMs = 99_000,
                outbox = OutboxState(pending = 2),
            ),
        )
        assertEquals(
            LinkPhase.SYNCING,
            linkPhase(
                online = true,
                cameBackAtMs = 0,
                lastSuccessAtMs = 99_000,
                outbox = OutboxState(syncing = 1),
            ),
        )
    }

    @Test
    fun `a refusal outranks the radio, because only one of them has a verb for the person`() {
        assertEquals(
            "the queue has stopped on its own and needs a tap; «нет сети» would hide it",
            LinkPhase.SYNC_FAILED,
            linkPhase(
                online = true,
                cameBackAtMs = 0,
                lastSuccessAtMs = 99_000,
                outbox = OutboxState(failed = 1),
            ),
        )
        assertEquals(
            LinkPhase.SYNC_FAILED,
            linkPhase(
                online = false,
                cameBackAtMs = 0,
                lastSuccessAtMs = 0,
                outbox = OutboxState(failed = 1),
            ),
        )
    }

    @Test
    fun `a healthy link with nothing owed says nothing at all`() {
        assertEquals(
            LinkPhase.ONLINE,
            linkPhase(online = true, cameBackAtMs = 5_000, lastSuccessAtMs = 6_000, outbox = idle),
        )
        assertEquals(idle.isIdle, true)
    }
}
