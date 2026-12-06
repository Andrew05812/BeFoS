package app.befos.data.offline

import app.befos.core.network.ApiResult
import app.befos.data.remote.ApiService
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.builtins.serializer
import kotlinx.serialization.json.Json

/**
 * What the queue says to the server, one operation at a time.
 *
 * The whole class exists to answer one question honestly: *did this reach the server, might it
 * reach it later, or has the server already answered and repeating it would change nothing?*
 * The split is not cosmetic. A queue that treated a refusal as a temporary failure would keep
 * knocking on a door that has said no eight times; one that treated a dropped radio as a refusal
 * would throw away a message the moment the lift doors closed.
 *
 * What may be queued at all is decided by the server's contract rather than by convenience, and
 * only two things pass it: a message, which the server keys on `client_msg_id` and answers with
 * the stored row on a repeat, and a delivery receipt, whose repeat is defined to move nothing.
 * A tap in the deck does not — its answer carries whether a match just formed, and a card cannot
 * show that from a device that has not asked. `docs/OFFLINE_SYNC.md` keeps the three categories;
 * this file is only the transport of the first one.
 *
 * The mapping follows the transport's own contract ([app.befos.core.network.ApiResult.Error.code]):
 *
 * * `-1` — the request never reached anything. Nothing happened, so nothing can be double-done;
 * * `-2` — the server answered and its body could not be read. The write may have landed, and
 *   every operation queued here is one the server answers idempotently, so asking again is safe;
 * * `408`, `429`, `5xx` — the server is unhealthy or asking for space. Time may fix it;
 * * every other `4xx` — the server read it and said no. A deleted peer, an expired session, a
 *   pair that no longer exists: repeating is exactly what will not work.
 */
class ApiOutboxExecutor(
    private val api: ApiService,
    private val json: Json = Json { ignoreUnknownKeys = true; isLenient = true },
) : OutboxExecutor {

    override suspend fun send(entry: OutboxEntry): OpResult {
        return when (entry.kind) {
            OutboxEntry.KIND_MESSAGE -> {
            val matchId = entry.matchId ?: return OpResult.Refused(NO_TARGET)
            val body = entry.payload ?: return OpResult.Refused(EMPTY_ACTION)
            // The id the operation was queued under *is* the `client_msg_id`: stage 133 made the
            // server key a send on it and answer a repeat with the stored row, which is what lets
            // this retry be a retry rather than a second copy of somebody's sentence.
            verdict(api.sendMessage(matchId, body, clientMsgId = entry.id))
        }

            OutboxEntry.KIND_DELIVERED -> {
            val matchId = entry.matchId ?: return OpResult.Refused(NO_TARGET)
            val ids = Outbox.decodeIds(json, entry.payload)
            if (ids.isEmpty()) return OpResult.Refused(EMPTY_ACTION)
            verdict(api.acknowledgeDelivered(matchId, ids))
        }

            else -> OpResult.Refused(UNKNOWN_ACTION)
        }
    }

    private fun verdict(result: ApiResult<*>): OpResult = when (result) {
        is ApiResult.Success -> OpResult.Done
        is ApiResult.Error -> when (result.code) {
            TRANSPORT_FAILURE, UNREADABLE_BODY -> OpResult.Retry(result.message)
            REQUEST_TIMEOUT, TOO_MANY_REQUESTS -> OpResult.Retry(result.message)
            in 500..599 -> OpResult.Retry(result.message)
            else -> OpResult.Refused(result.message)
        }
    }

    companion object {
        /** The request never left this device: nothing was done, so nothing can be done twice. */
        const val TRANSPORT_FAILURE = -1

        /** The server answered with something this device could not read; the write may have landed. */
        const val UNREADABLE_BODY = -2

        const val REQUEST_TIMEOUT = 408
        const val TOO_MANY_REQUESTS = 429

        private const val NO_TARGET = "Не удалось отправить: не назван получатель."
        private const val EMPTY_ACTION = "Не удалось отправить: пустое действие."
        private const val UNKNOWN_ACTION = "Не удалось отправить: неизвестное действие."

        /**
         * A receipt's payload is a JSON array of message ids, so the queue carries words the server
         * already understands rather than a shape this file would have to invent.
         
         */
        fun receiptPayload(ids: List<String>): String =
            Json.encodeToString(ListSerializer(String.serializer()), ids)
    }
}
