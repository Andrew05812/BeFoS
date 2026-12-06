package app.befos.data.offline

import app.befos.core.network.SessionTokens
import app.befos.core.network.StoredAuth
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * The promise a person gets when they tap «отправить» with no network: *it is written down, and
 * it will go*.
 *
 * Each test here is one half of that sentence. Written down means a queue that outlives the
 * process that wrote it — so a few of them build a second queue over the same files, which is the
 * only way to prove the first one actually persisted something rather than remembered it. Will go
 * means the operations leave oldest-first, that a failure time may fix is asked again, and that a
 * refusal the server has already made is *not*, because knocking eight times on a door that said
 * no is not persistence, it is a loop.
 *
 * [Outbox.awaitIdle] appears after every enqueue because a drain is deliberately launched rather
 * than awaited — the person's tap must not block on a round trip — and a test asking what is on
 * disk has to wait for that pass to finish its own hop through the file system.
 */
class OutboxTest {

    private lateinit var root: File

    private val account = "11111111-1111-1111-1111-111111111111"

    private class FakeTokens(private val userId: String) : SessionTokens {
        override suspend fun current(): StoredAuth? =
            StoredAuth(accessToken = "a", refreshToken = "r", userId = userId)

        override suspend fun updateTokens(accessToken: String, refreshToken: String) = Unit

        override suspend fun clear() = Unit
    }

    @Before
    fun setUp() {
        root = File(
            System.getProperty("java.io.tmpdir"),
            "befos-outbox-test-" + System.nanoTime(),
        )
        root.mkdirs()
    }

    @After
    fun tearDown() {
        root.deleteRecursively()
    }

    private fun store(): OfflineStore = OfflineStore(root, FakeTokens(account))

    private fun message(id: String, body: String, at: Long) = OutboxEntry(
        id = id,
        kind = OutboxEntry.KIND_MESSAGE,
        matchId = "m1",
        payload = body,
        createdAtEpochMs = at,
    )

    private fun successExecutor(): OutboxExecutor = OutboxExecutor { OpResult.Done }

    /**
     * Unconfined, so a scheduled drain starts at the point it is scheduled rather than waiting for
     * a queue behind this test: these cases are about what is on disk when, not about which of two
     * dispatchers got there first.
     */
    private fun scope(): CoroutineScope = CoroutineScope(Dispatchers.Unconfined)

    @Test
    fun `an operation written for a send that never left the device is still there afterwards`() =
        runBlocking {
            val first = Outbox(store(), successExecutor(), scope(), now = { 1_000L })
            first.enqueue(message("op-1", "привет", at = 1_000L))
            first.awaitIdle()

            // A second queue over the same files is what the process looks like after it is killed.
            val afterRestart = Outbox(store(), successExecutor(), scope(), now = { 1_000L })

            assertEquals(
                "the message was in memory and nowhere else — a restart loses the person's words",
                listOf("привет"),
                afterRestart.snapshot().map { it.payload },
            )
        }

    @Test
    fun `two operations leave in the order the person did them`() = runBlocking {
        val sent = mutableListOf<String>()
        val queue = Outbox(
            store(),
            { entry -> sent += entry.payload.orEmpty(); OpResult.Done },
            scope(),
            now = { 1_000L },
        )
        // Written before it is sent: the second tap is durable even while the first is in flight.
        queue.enqueue(message("op-1", "первое", at = 1_000L))
        queue.awaitIdle()
        queue.enqueue(message("op-2", "второе", at = 2_000L))
        queue.awaitIdle()

        assertEquals("первое", sent.firstOrNull())
        assertTrue(
            "a later line overtook an earlier one and reordered the conversation",
            sent.indexOf("первое") < sent.indexOf("второе"),
        )
        assertEquals(listOf("synced", "synced"), queue.snapshot().map { it.status })
    }

    @Test
    fun `a failure the time may fix is asked again, and gives up after eight`() = runBlocking {
        var attempts = 0
        var clock = 0L
        val queue = Outbox(
            store(),
            { attempts++; OpResult.Retry("Нет подключения к интернету.") },
            scope(),
            now = { clock },
        )
        queue.enqueue(message("op-1", "привет", at = 0L))
        queue.awaitIdle()

        // A drain stops on the first entry that is not yet due, so each pass moves the clock past
        // the gap the previous one asked for — which is what a person waiting for a lift does too.
        repeat(12) {
            clock += Outbox.MAX_BACKOFF_MS + 1
            queue.drain()
        }

        val entry = queue.snapshot().single()
        assertEquals(
            "eight is where the queue stops: a ninth attempt is a loop nobody is watching",
            Outbox.MAX_ATTEMPTS,
            entry.attempts,
        )
        assertEquals(OutboxEntry.STATUS_FAILED, entry.status)
        assertEquals(Outbox.MAX_ATTEMPTS, attempts)
    }

    @Test
    fun `a refusal the server already made is not asked again by the loop`() = runBlocking {
        var attempts = 0
        val queue = Outbox(
            store(),
            { attempts++; OpResult.Refused("Этого человека больше нет.") },
            scope(),
            now = { 1_000L },
        )
        queue.enqueue(message("op-1", "привет", at = 1_000L))
        queue.awaitIdle()
        queue.drain()

        assertEquals("the server said no once and the queue kept asking", 1, attempts)
        assertEquals(OutboxEntry.STATUS_FAILED, queue.snapshot().single().status)
        assertEquals(
            "the refusal's own words are what a screen quotes back",
            "Этого человека больше нет.",
            queue.snapshot().single().failure,
        )
    }

    @Test
    fun `the person's own tap starts the count over rather than waiting for a ninth`() =
        runBlocking {
            var attempts = 0
            val queue = Outbox(
                store(),
                { attempts++; OpResult.Refused("Сессия истекла.") },
                scope(),
                now = { 1_000L },
            )
            queue.enqueue(message("op-1", "привет", at = 1_000L))
            queue.awaitIdle()
            assertEquals(1, attempts)

            queue.retryFailed()
            queue.awaitIdle()

            assertEquals("retrying a refusal costs one more attempt, not eight", 2, attempts)
            assertEquals(
                "the second refusal is the same refusal, and the queue says so again",
                1,
                queue.state.value.failed,
            )
            assertEquals("Сессия истекла.", queue.state.value.lastFailure)
        }

    @Test
    fun `an operation the server took stops being news after a while, and only then`() =
        runBlocking {
            var clock = 1_000L
            val queue = Outbox(store(), { OpResult.Done }, scope(), now = { clock })
            queue.enqueue(message("op-1", "привет", at = clock))
            queue.awaitIdle()
            assertEquals(1, queue.state.value.synced)

            clock += Outbox.SYNCED_RETENTION_MS / 2
            queue.sweepSynced()
            assertEquals(
                "a receipt is dropped the moment it is written, and a screen cannot say «отправлено»",
                1,
                queue.snapshot().size,
            )

            clock += Outbox.SYNCED_RETENTION_MS
            queue.sweepSynced()
            assertEquals(0, queue.snapshot().size)
        }

    @Test
    fun `nothing is owed when the queue is empty, and something is the moment it is not`() =
        runBlocking {
            val queue = Outbox(store(), successExecutor(), scope(), now = { 1_000L })
            assertTrue(queue.state.value.isIdle)
            assertFalse(queue.state.value.hasWork)

            queue.enqueue(message("op-1", "привет", at = 1_000L))
            queue.awaitIdle()

            // Synced, not pending: the work went, and what is left is a receipt.
            assertEquals(1, queue.state.value.synced)
            assertFalse(queue.state.value.hasWork)
        }

    @Test
    fun `the same operation offered twice is one operation`() = runBlocking {
        val queue = Outbox(store(), successExecutor(), scope(), now = { 1_000L })
        assertTrue(queue.enqueue(message("op-1", "привет", at = 1_000L)))
        queue.awaitIdle()
        assertFalse(
            "a second write would make the queue send one sentence twice",
            queue.enqueue(message("op-1", "привет", at = 1_000L)),
        )
        assertEquals(1, queue.snapshot().size)
    }

    @Test
    fun `acknowledged operations are trimmed, not accumulated`() = runBlocking {
        var clock = 1_000L
        val queue = Outbox(store(), { OpResult.Done }, scope(), now = { clock })
        repeat(Outbox.MAX_SYNCED_RETAINED + 20) { index ->
            clock += 1
            queue.enqueue(message("op-$index", "строка $index", at = clock))
            queue.awaitIdle()
        }
        queue.sweepSynced(olderThanMs = 0)
        assertTrue(
            "the queue holds ${queue.snapshot().size} acknowledged operations after a sweep",
            queue.snapshot().size <= Outbox.MAX_SYNCED_RETAINED,
        )
    }

    @Test
    fun `a queue with no store to write under refuses to send what it could not record`() =
        runBlocking {
            // The session answers "nobody is signed in", so the offline store has no directory to
            // write under — and an operation that cannot be recorded must not be sent, or the
            // guarantee is exactly the memory it was built to replace.
            val queue = Outbox(
                OfflineStore(root, object : SessionTokens {
                    override suspend fun current(): StoredAuth? = null
                    override suspend fun updateTokens(accessToken: String, refreshToken: String) = Unit
                    override suspend fun clear() = Unit
                }),
                successExecutor(),
                scope(),
                now = { 1_000L },
            )
            assertFalse(queue.enqueue(message("op-1", "привет", at = 1_000L)))
            assertNull(queue.state.value.lastFailure)
            assertTrue(queue.snapshot().isEmpty())
        }
}
