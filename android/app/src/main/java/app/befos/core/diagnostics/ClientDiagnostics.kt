package app.befos.core.diagnostics

import java.util.concurrent.atomic.AtomicLong

/**
 * Stage 134. What this installation could tell support, kept on the device and never sent.
 *
 * These are counters, not events: how many requests the client made, how many never reached the
 * server, how many answers were 5xx, how often the socket dropped, and how often a sync or a send
 * failed. Nothing here names a person, a conversation or a message, and nothing leaves the process
 * — there is no crash-reporting provider in this build, so the honest basis is a snapshot a future
 * in-app diagnostic screen or an explicitly consented export could read.
 *
 * Network code is the only writer. A screen must not use these numbers as content: they help a
 * developer answer «is this device having a bad connection», not a person decide anything.
 */
object ClientDiagnostics {
    private val requests = AtomicLong()
    private val successes = AtomicLong()
    private val networkFailures = AtomicLong()
    private val serverErrors = AtomicLong()
    private val clientErrors = AtomicLong()
    private val decodeFailures = AtomicLong()
    private val totalMs = AtomicLong()
    private val slowestMs = AtomicLong()
    private val socketConnects = AtomicLong()
    private val socketDrops = AtomicLong()
    private val syncFailures = AtomicLong()
    private val sendFailures = AtomicLong()
    private val lastSuccessAt = AtomicLong()

    /** A transport result: HTTP status, or -1 when the request never reached the server. */
    fun recordHttp(status: Int, elapsedMs: Long) {
        requests.incrementAndGet()
        val safeMs = elapsedMs.coerceAtLeast(0)
        totalMs.addAndGet(safeMs)
        slowestMs.updateAndGet { current -> maxOf(current, safeMs) }
        when {
            status == -1 -> networkFailures.incrementAndGet()
            status == -2 -> decodeFailures.incrementAndGet()
            status in 500..599 -> serverErrors.incrementAndGet()
            status in 400..499 -> clientErrors.incrementAndGet()
            status in 200..299 -> {
                successes.incrementAndGet()
                // When the server last actually answered. The one number that separates "the
                // radio is back" from "the backend is back": a link that returned and a first
                // request still in flight are indistinguishable without it, and a screen that
                // claimed otherwise would be describing a server it has not reached.
                lastSuccessAt.set(System.currentTimeMillis())
            }
        }
    }

    /** When any request last came back 2xx, 0 if none has since the process started. */
    fun lastSuccessAtMs(): Long = lastSuccessAt.get()

    fun recordSocketConnected() {
        socketConnects.incrementAndGet()
    }

    /** A socket that was open and then ended, however it ended. A failed dial is a network failure. */
    fun recordSocketDropped() {
        socketDrops.incrementAndGet()
    }

    fun recordSyncFailure() {
        syncFailures.incrementAndGet()
    }

    fun recordSendFailure() {
        sendFailures.incrementAndGet()
    }

    /** A copy for a diagnostic screen or a test; no reference to the live counters escapes. */
    fun snapshot(): Map<String, Long> {
        val made = requests.get()
        return mapOf(
            "requests" to made,
            "successes" to successes.get(),
            "networkFailures" to networkFailures.get(),
            "serverErrors" to serverErrors.get(),
            "clientErrors" to clientErrors.get(),
            "decodeFailures" to decodeFailures.get(),
            "averageMs" to if (made == 0L) 0L else totalMs.get() / made,
            "slowestMs" to slowestMs.get(),
            "socketConnects" to socketConnects.get(),
            "socketDrops" to socketDrops.get(),
            "syncFailures" to syncFailures.get(),
            "lastSuccessAtMs" to lastSuccessAt.get(),
            "sendFailures" to sendFailures.get(),
        )
    }

    /** Tests only: start every count from zero. No production path calls this. */
    fun reset() {
        for (counter in listOf(
            requests, successes, networkFailures, serverErrors, clientErrors,
            decodeFailures, totalMs, slowestMs, socketConnects, socketDrops,
            syncFailures, sendFailures,
        )) {
            counter.set(0)
        }
    }
}
