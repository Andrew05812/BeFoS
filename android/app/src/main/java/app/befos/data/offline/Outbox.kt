package app.befos.data.offline

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.Serializable
import kotlinx.serialization.SerializationException
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.builtins.serializer
import kotlinx.serialization.json.Json

/**
 * What an action in the queue went through, and what it is owed next.
 *
 * Four states, and the difference between the last two is the one a person can act on:
 * `pending` has not been asked for yet or is waiting for its next attempt, `syncing` is on the
 * wire right now, `synced` reached the server, and `failed` was answered by the server with
 * something repeating cannot fix. A queue that only had "waiting" could not tell somebody that
 * their message is never going to arrive.
 */
@Serializable
data class OutboxEntry(
    /** The operation's own id, and for a message the `client_msg_id` the server keys on. */
    val id: String,
    val kind: String,
    val matchId: String? = null,
    /** Kind-specific body: the text of a message, or a JSON array of ids for a receipt. */
    val payload: String? = null,
    val createdAtEpochMs: Long,
    val attempts: Int = 0,
    val nextAttemptAtEpochMs: Long = 0,
    val status: String = STATUS_PENDING,
    /** The server's own words for a refusal, kept so the retry verb can quote them. */
    val failure: String? = null,
) {
    companion object {
        const val STATUS_PENDING = "pending"
        const val STATUS_SYNCING = "syncing"
        const val STATUS_SYNCED = "synced"
        const val STATUS_FAILED = "failed"

        const val KIND_MESSAGE = "message"
        const val KIND_DELIVERED = "delivered"
    }
}

@Serializable
private data class OutboxFile(val entries: List<OutboxEntry> = emptyList())

/** What the executor learned about one attempt. */
sealed interface OpResult {
    /** The server took it. */
    data object Done : OpResult

    /**
     * It never got there, or the answer was a failure that time may fix. Safe to send again —
     * which is the whole reason this operation is in the queue in the first place.
     */
    data class Retry(val reason: String) : OpResult

    /**
     * The server answered, and answering again would not change its mind. Repeating a refusal is
     * how a queue turns one bad row into a permanent loop.
     */
    data class Refused(val reason: String) : OpResult
}

fun interface OutboxExecutor {
    /** Sends exactly one queued operation. Never throws: transport failures are a [OpResult.Retry]. */
    suspend fun send(entry: OutboxEntry): OpResult
}

data class OutboxState(
    val pending: Int = 0,
    val syncing: Int = 0,
    val synced: Int = 0,
    val failed: Int = 0,
    /** The server's words for the newest refusal, so the notice can quote them rather than guess. */
    val lastFailure: String? = null,
) {
    /** Nothing is waiting, nothing is out, nothing needs the person's attention. */
    val isIdle: Boolean get() = pending == 0 && syncing == 0 && failed == 0

    /** Something is owed to the server, which is the state a reconnect has to drain. */
    val hasWork: Boolean get() = pending > 0 || syncing > 0
}

/**
 * The durable queue between "the person did it" and "the server has it".
 *
 * The rule the whole thing is built on: **an operation is written to disk before it is sent, and
 * it is not removed until the server has answered.** A phone that loses its network mid-send, a
 * person who swipes the app away, a device that reboots — all three leave the operation exactly
 * where it was, and the next start finds it. The alternative, deciding to retry from a flag held
 * in memory, is the promise nobody can keep across the only failure this is for.
 *
 * What may be queued is decided by the server's contract, not by convenience. A message carries
 * `client_msg_id`, so a second send of the same id is answered with the stored row rather than a
 * second copy (stage 133); a like and a pass are both `ON CONFLICT DO NOTHING` writes of a
 * set-operations's own row, so a repeat changes nothing. Everything else — plans, blocks,
 * reports, an erased account, a withdrawn tap — either asks the server to decide something about
 * the present or answers 404 on a repeat, and a queue cannot tell those apart from the transport's
 * silence. Those are refused at the point of the tap instead, honestly, rather than promised.
 *
 * Retries are bounded and spaced: eight attempts with an exponential gap that stops growing at
 * five minutes, after which the operation is `failed` and stays — visible, quotable, and repeatable
 * by the person rather than by a loop nobody is watching.
 */
class Outbox(
    private val store: OfflineStore,
    private val executor: OutboxExecutor,
    private val scope: CoroutineScope,
    private val json: Json = Json {
        ignoreUnknownKeys = true
        explicitNulls = false
        encodeDefaults = true
        isLenient = true
    },
    private val now: () -> Long = System::currentTimeMillis,
) {
    private val _state = MutableStateFlow(OutboxState())
    val state: StateFlow<OutboxState> = _state.asStateFlow()

    /**
     * The queue itself, for the one screen whose rows the queue *is* — a conversation waiting to
     * send. Counts answer «is anything owed»; this answers «what, and for whom», which is the only
     * form a chat can draw a waiting bubble from.
     */
    private val _entries = MutableStateFlow<List<OutboxEntry>>(emptyList())
    val entries: StateFlow<List<OutboxEntry>> = _entries.asStateFlow()

    private val lock = kotlinx.coroutines.sync.Mutex()
    private var drainJob: Job? = null
    private val inFlight = mutableSetOf<String>()

    init {
        // Restate the queue on construction: an operation left over from the last run has to be
        // counted before anything decides whether the app has work to do.
        scope.launch { reload() }
    }

    /** Durably record the action, then try to send it if there is anything to send it with. */
    suspend fun enqueue(entry: OutboxEntry): Boolean {
        val entries = load().toMutableList()
        // Two identical ids is the same action twice, and the second write would make the queue
        // answer the server twice for one thing the person did once.
        if (entries.any { it.id == entry.id }) return false
        entries.add(entry)
        if (!save(entries)) return false
        reload()
        scheduleDrain()
        return true
    }

    /**
     * Wait until whatever the queue started on its own has finished.
     *
     * A drain is launched rather than awaited — a person tapping «отправить» must not be held
     * hostage to a round trip, and the answer they get is «written down», which is already true.
     * A test, though, is asking a different question: *what is on disk now*, and that question has
     * no answer until the launched pass has made its own hop through the file system. Joining the
     * job is the honest wait; a sleep would only be a bet on how long the hop takes.
     */
    suspend fun awaitIdle() {
        drainJob?.join()
    }

    /** Start a drain if none is running. Safe to call from anywhere, as often as you like. */
    fun scheduleDrain() {
        if (drainJob?.isActive == true) return
        drainJob = scope.launch { drain() }
    }

    /**
     * Send everything that is owed, oldest first, until the queue is empty, the network is gone,
     * or the next attempt is not due yet.
     *
     * Strictly in order: two swipes at the same person and a message typed between them are one
     * sequence of things the person did, and letting a later one overtake an earlier one would
     * reorder their own history.
     */
    suspend fun drain() {
        if (!lock.tryLock()) return
        try {
            while (true) {
                val entries = load()
                val due = entries
                    .filter {
                        it.status == OutboxEntry.STATUS_PENDING && it.nextAttemptAtEpochMs <= now()
                    }
                    .minByOrNull { it.createdAtEpochMs } ?: break
                if (!inFlight.add(due.id)) break
                val result = try {
                    executor.send(due)
                } catch (cancelled: kotlinx.coroutines.CancellationException) {
                    throw cancelled
                } catch (e: Exception) {
                    // An executor that throws has not told us anything about the server, so the
                    // answer is the same as a transport failure: try again, later.
                    OpResult.Retry(e.message ?: "Не удалось отправить. Попробуйте ещё раз.")
                } finally {
                    inFlight.remove(due.id)
                }
                val finished = when (result) {
                    is OpResult.Done -> due.copy(status = OutboxEntry.STATUS_SYNCED, failure = null)
                    is OpResult.Refused -> due.copy(
                        status = OutboxEntry.STATUS_FAILED,
                        failure = result.reason,
                        attempts = due.attempts + 1,
                    )
                    is OpResult.Retry -> {
                        val attempts = due.attempts + 1
                        if (attempts >= MAX_ATTEMPTS) {
                            due.copy(
                                status = OutboxEntry.STATUS_FAILED,
                                failure = result.reason,
                                attempts = attempts,
                            )
                        } else {
                            due.copy(
                                status = OutboxEntry.STATUS_PENDING,
                                attempts = attempts,
                                nextAttemptAtEpochMs = now() + backoffMs(attempts),
                            )
                        }
                    }
                }
                val next = entries.map { if (it.id == due.id) finished else it }
                save(next)
                reload()
                if (finished.status == OutboxEntry.STATUS_PENDING) {
                    // Waiting out its own gap rather than spinning on an entry that is not due: a
                    // backoff that the loop ignores is a busy-wait with better manners.
                    continue
                }
            }
        } finally {
            lock.unlock()
        }
    }

    /**
     * Try the operations the server refused again, on the person's own tap.
     *
     * A refusal is usually about that one moment — a peer who had gone, a session that had run
     * out — and the honest response to "try again" is to start the count over rather than to
     * insist that the eighth attempt is the one that will work.
     */
    suspend fun retryFailed() {
        val before = load()
        val entries = before.map {
            if (it.status == OutboxEntry.STATUS_FAILED) {
                it.copy(
                    status = OutboxEntry.STATUS_PENDING,
                    attempts = 0,
                    nextAttemptAtEpochMs = 0,
                    failure = null,
                )
            } else it
        }
        if (entries == before) return
        save(entries)
        reload()
        scheduleDrain()
    }

    /** Drop what the server has taken, once holding it has stopped being useful. */
    suspend fun sweepSynced(olderThanMs: Long = SYNCED_RETENTION_MS) {
        val cutoff = now() - olderThanMs
        val entries = load().filterNot {
            it.status == OutboxEntry.STATUS_SYNCED && it.createdAtEpochMs < cutoff
        }
        save(entries)
        reload()
    }

    /** Every operation currently held, for a screen that has to name what is waiting. */
    suspend fun snapshot(): List<OutboxEntry> = load()

    private fun backoffMs(attempts: Int): Long {
        val shift = (attempts - 1).coerceIn(0, 10)
        return (BASE_BACKOFF_MS shl shift).coerceAtMost(MAX_BACKOFF_MS)
    }

    private suspend fun load(): List<OutboxEntry> =
        store.read(KEY, OutboxFile.serializer())?.value?.entries.orEmpty()

    /**
     * Persist the queue, refusing to send anything whose record did not land.
     *
     * The rule this guards: an operation is on disk before it is on the wire. A caller that kept
     * going after a failed write would be back to retrying from memory, which is the promise
     * this whole queue exists to keep.
     *
     * What gets trimmed is only what the server has already taken. A `synced` row is news about a
     * completed action and news goes stale; a `pending` row is a thing the person did and has not
     * happened yet, and no size limit is worth silently dropping it. `failed` rows are trimmed
     * oldest-first only once there are more than [MAX_ENTRIES] of them — they are already visible
     * as refusals, and a loop that refuses faster than a person can read them must not become a
     * document that grows forever.
     */
    private suspend fun save(entries: List<OutboxEntry>): Boolean {
        val synced = entries.filter { it.status == OutboxEntry.STATUS_SYNCED }
        val failed = entries.filter { it.status == OutboxEntry.STATUS_FAILED }
        val pending = entries.filter {
            it.status == OutboxEntry.STATUS_PENDING || it.status == OutboxEntry.STATUS_SYNCING
        }
        val keptSynced = synced.takeLast(MAX_SYNCED_RETAINED)
        val keptFailed = if (failed.size > MAX_ENTRIES) failed.takeLast(MAX_ENTRIES) else failed
        val keep = (keptSynced + keptFailed + pending).mapTo(HashSet()) { it.id }
        return store.write(KEY, OutboxFile(entries.filter { it.id in keep }), OutboxFile.serializer())
    }

    private suspend fun reload() {
        val entries = load()
        _entries.value = entries
        // An operation on the wire is still `pending` on disk — it has not been answered yet — so
        // the two counts are separated here rather than by writing a status the next read would
        // have to interpret. What the person sees is "sending N" while it is out and "waiting for
        // the network" while it is not.
        val waiting = entries.count { it.status == OutboxEntry.STATUS_PENDING }
        _state.value = OutboxState(
            pending = (waiting - inFlight.size).coerceAtLeast(0),
            syncing = inFlight.size,
            synced = entries.count { it.status == OutboxEntry.STATUS_SYNCED },
            failed = entries.count { it.status == OutboxEntry.STATUS_FAILED },
            lastFailure = entries.lastOrNull { it.status == OutboxEntry.STATUS_FAILED }?.failure
                ?: _state.value.lastFailure,
        )
    }

    companion object {
        /** Eight is enough to outlast a lift ride and short enough to stop before it becomes a loop. */
        const val MAX_ATTEMPTS = 8
        const val BASE_BACKOFF_MS = 2_000L
        const val MAX_BACKOFF_MS = 300_000L
        const val MAX_ENTRIES = 200

        /** How many acknowledged operations are kept for a screen that has just shown them go. */
        const val MAX_SYNCED_RETAINED = 50

        /** An acknowledged operation stops being news after this long, but is not dropped at once. */
        const val SYNCED_RETENTION_MS = 5 * 60 * 1000L

        const val KEY = "outbox"

        /** Parse a [OutboxEntry.payload] holding a JSON array of ids (the receipt kind). */
        fun decodeIds(json: Json, payload: String?): List<String> =
            if (payload.isNullOrBlank()) emptyList()
            else try {
                json.decodeFromString(ListSerializer(String.serializer()), payload)
            } catch (_: SerializationException) {
                emptyList()
            }
    }
}
