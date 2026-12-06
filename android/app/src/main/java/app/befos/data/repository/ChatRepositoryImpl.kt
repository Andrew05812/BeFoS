package app.befos.data.repository

import app.befos.core.network.ApiConfig
import app.befos.core.network.ApiResult
import app.befos.core.network.CHAT_CLOSED
import app.befos.core.network.TokenStore
import app.befos.core.network.befosJson
import app.befos.core.network.defaultHttpMessage
import app.befos.core.network.friendlyNetworkMessage
import app.befos.core.network.localizeBackendError
import app.befos.core.network.map
import app.befos.core.diagnostics.ClientDiagnostics
import app.befos.data.mapper.toDomain
import app.befos.data.offline.ChatSnapshot
import app.befos.data.offline.OfflineStore
import app.befos.data.remote.ApiService
import app.befos.domain.model.Message
import app.befos.domain.model.MessagePlan
import app.befos.domain.model.MessageStatus
import app.befos.domain.repository.MessageSync
import app.befos.domain.repository.ChatEvent
import app.befos.domain.repository.ChatRepository
import io.ktor.client.HttpClient
import io.ktor.client.call.body
import io.ktor.client.plugins.websocket.webSocket
import io.ktor.client.request.get
import io.ktor.websocket.Frame
import io.ktor.websocket.readText
import java.util.Base64
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.emitAll
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.merge
import kotlinx.coroutines.flow.onEach
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put

/**
 * A resilient WebSocket connection to a single match. Incoming frames are
 * published to [events]; outgoing typing is written to the live session.
 *
 * The socket is dialled only while somebody is collecting [events] and is shut down when
 * the last collector goes away. Dialling at construction time instead left one reconnect
 * loop per match the user ever opened running for the life of the process — and after a
 * logout those loops kept probing for an access token that could never return.
 */
class ChatSocket(
    private val client: HttpClient,
    private val tokenStore: TokenStore,
    private val matchId: String,
    private val scope: CoroutineScope,
) {
    private val _events = MutableSharedFlow<ChatEvent>(extraBufferCapacity = 64)

    /**
     * Connection lives in a StateFlow, not in the event stream: a StateFlow re-states the
     * truth to every new collector, so the indicator can only be as wrong as the socket
     * itself, never stuck at whatever was broadcast while the screen was closed.
     */
    private val _connected = MutableStateFlow(false)

    private val collectors = AtomicInteger(0)
    private val lifecycle = Any()

    @Volatile
    private var session: io.ktor.client.plugins.websocket.DefaultClientWebSocketSession? = null

    @Volatile
    private var job: Job? = null

    val events: Flow<ChatEvent> = flow {
        if (collectors.incrementAndGet() == 1) start()
        try {
            emitAll(
                merge(
                    _connected.map { if (it) ChatEvent.Connected else ChatEvent.Disconnected },
                    _events,
                )
            )
        } finally {
            if (collectors.decrementAndGet() == 0) stop()
        }
    }

    private fun start() {
        synchronized(lifecycle) {
            if (job?.isActive != true) job = scope.launch { dialLoop() }
        }
    }

    private fun stop() {
        synchronized(lifecycle) {
            job?.cancel()
            job = null
            session = null
        }
        _connected.value = false
    }

    private suspend fun CoroutineScope.dialLoop() {
        var failures = 0
        var tokenlessStreak = 0
        while (isActive) {
            val token = freshAccessToken()
            if (token == null) {
                // Either signed out or the token store has not answered yet. Both are worth
                // another attempt on the capped schedule, but not forever: a missing token is
                // not a network hiccup a retry can fix. The next collector to arrive starts
                // the loop again from scratch, so ending it costs nothing a real visit cannot
                // undo.
                tokenlessStreak++
                if (!keepDialing(tokenlessStreak)) return
                failures++
                delay(reconnectBackoffMs(failures))
                continue
            }
            tokenlessStreak = 0
            var opened = false
            try {
                client.webSocket(urlString = "${ApiConfig.wsUrl(matchId)}?token=$token") {
                    session = this
                    _connected.value = true
                    opened = true
                    ClientDiagnostics.recordSocketConnected()
                    for (frame in incoming) {
                        if (frame is Frame.Text) {
                            parse(frame.readText())?.let { _events.tryEmit(it) }
                        }
                    }
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (e: Exception) {
                _events.tryEmit(ChatEvent.Error(socketFailureMessage(e)))
                // An authorization answer is the pair's state, not the network's: no amount of
                // redialling turns a refused handshake into a room.
                if (!retryAfterDialFailure(e)) return
            } finally {
                session = null
                _connected.value = false
                if (opened) ClientDiagnostics.recordSocketDropped()
            }
            failures = if (opened) 0 else failures + 1
            delay(reconnectBackoffMs(failures))
        }
    }

    /**
     * The socket authorizes via a token query param, which cannot trigger the
     * Ktor refresh flow on 401. A cheap authenticated call rotates an expired
     * access token before the socket dials, avoiding a 403 reconnect loop — but
     * only when the token really is expired, which its own payload says.
     */
    private suspend fun freshAccessToken(): String? {
        val stored = tokenStore.current()?.accessToken ?: return null
        if (!accessTokenNeedsProbe(stored, System.currentTimeMillis() / 1000)) return stored
        runCatching { client.get(ApiConfig.api("users/me")).body<JsonObject>() }
        return tokenStore.current()?.accessToken
    }

    suspend fun sendTyping(typing: Boolean) {
        val payload = buildJsonObject {
            put("type", "typing")
            put("typing", typing)
        }
        session?.outgoing?.send(Frame.Text(payload.toString()))
    }

    /**
     * Stage 133. Tell the room this device holds these lines, so the sender's «доставлено» is the
     * recipient phone's word and not this server's hope. It is the socket's ack when the chat is
     * open and the REST call when the phone was away; both settle on the same row.
     */
    suspend fun acknowledge(messageIds: List<String>): Boolean {
        if (messageIds.isEmpty()) return false
        val live = session ?: return false
        val payload = buildJsonObject {
            put("type", "delivered")
            put("message_ids", JsonArray(messageIds.map { JsonPrimitive(it) }))
        }
        return runCatching { live.outgoing.send(Frame.Text(payload.toString())) }.isSuccess
    }

    internal suspend fun parse(text: String): ChatEvent? {
        val obj = runCatching { befosJson.parseToJsonElement(text) as JsonObject }.getOrNull() ?: return null
        val me = tokenStore.current()?.userId
        return when (obj["type"]?.jsonPrimitive?.content) {
            "message" -> {
                val senderId = obj["sender_id"]?.jsonPrimitive?.content ?: return null
                ChatEvent.IncomingMessage(
                    Message(
                        id = obj["id"]?.jsonPrimitive?.content ?: "",
                        matchId = obj["match_id"]?.jsonPrimitive?.content ?: matchId,
                        senderId = senderId,
                        body = obj["body"]?.jsonPrimitive?.content ?: "",
                        createdAt = obj["created_at"]?.jsonPrimitive?.content ?: "",
                        isRead = obj["is_read"]?.jsonPrimitive?.boolean ?: false,
                        isOwn = senderId == me,
                        // Stage 133. The frame carries the line's position and the author's
                        // status, so a socket that is alive says the same words a sync would and
                        // the screen reconciles both by the id it already holds.
                        seq = obj["seq"]?.jsonPrimitive?.longOrNull ?: 0L,
                        status = MessageStatus.of(obj["status"]?.jsonPrimitive?.contentOrNull),
                        deliveredAt = obj["delivered_at"]?.jsonPrimitive?.contentOrNull,
                        // A frame from a server that has no journal carries neither key, and the
                        // defaults are what that server's lines always were: a typed sentence.
                        kind = obj["kind"]?.jsonPrimitive?.content ?: "text",
                        plan = (obj["plan"] as? JsonObject)?.let(::planFromFrame),
                    ),
                )
            }
            "typing" -> ChatEvent.Typing(
                userId = obj["user_id"]?.jsonPrimitive?.content ?: "",
                typing = obj["typing"]?.jsonPrimitive?.boolean ?: true,
            )
            "sync_ready" -> ChatEvent.SyncReady(
                seq = obj["seq"]?.jsonPrimitive?.longOrNull ?: 0L,
            )
            "delivered" -> {
                // The partner's device acknowledged these lines, named by id: the author's own
                // «доставлено» for those bubbles refreshes by the ids it holds, not by a timestamp
                // it would have to guess from.
                val ids = obj["message_ids"]?.jsonArray
                    ?.mapNotNull { it.jsonPrimitive.contentOrNull }
                    .orEmpty()
                if (ids.isEmpty()) null else ChatEvent.Delivered(ids)
            }
            "read" -> ChatEvent.Read(obj["user_id"]?.jsonPrimitive?.content ?: "")
            "message_recalled" -> ChatEvent.Recalled(obj["message_id"]?.jsonPrimitive?.content ?: "")
            "presence" -> ChatEvent.Presence(
                userId = obj["user_id"]?.jsonPrimitive?.content ?: "",
                online = obj["online"]?.jsonPrimitive?.boolean ?: false,
            )
            // A frame error concerns a frame this client sent while the socket was healthy, so
            // it is worded as a refused request, never as a lost connection.
            "error" -> ChatEvent.Error(
                localizeBackendError(obj["message"]?.jsonPrimitive?.content.orEmpty(), "invalid_request", 400),
            )
            else -> null
        }
    }
}

/**
 * The plan a frame announces, read key by key as the rest of this parser reads a frame.
 *
 * Nothing here is guessed: a frame that names no activity leaves the id absent rather than
 * borrowing one from the thread, and a line without a moment stays a line without a moment. The
 * card the screen draws from these values is only allowed to say what arrived.
 */
internal fun planFromFrame(obj: JsonObject) = MessagePlan(
    activityId = obj["activity_id"]?.jsonPrimitive?.contentOrNull?.toIntOrNull(),
    activityTitle = obj["activity_title"]?.jsonPrimitive?.contentOrNull,
    whenIso = obj["when"]?.jsonPrimitive?.contentOrNull,
    planId = obj["plan_id"]?.jsonPrimitive?.contentOrNull,
    isLatest = obj["is_latest"]?.jsonPrimitive?.booleanOrNull ?: false,
)

/**
 * The status a websocket handshake was refused with, or null when the dial never got an
 * answer. Measured against the live API with this same Ktor/OkHttp stack: a pair the server
 * will not grant — deleted match, blocked caller, expired session — surfaces as
 * `java.net.ProtocolException: Expected HTTP 101 response but was '403 Forbidden'`. The
 * status survives only inside that English sentence, so it is read out here instead of being
 * handed to the screen as the engine wrote it.
 */
internal fun handshakeStatus(e: Throwable): Int? =
    generateSequence(e) { it.cause }
        .firstNotNullOfOrNull { Regex("was '(\\d{3})").find(it.message.orEmpty())?.groupValues?.get(1)?.toIntOrNull() }

/**
 * Product copy for a dial that failed. A refused handshake answers with the reason the pair
 * is gone, and everything else goes through the same network wording the REST calls use, so
 * no English protocol text reaches the UI from either path.
 */
internal fun socketFailureMessage(e: Throwable): String = when (val status = handshakeStatus(e)) {
    null -> friendlyNetworkMessage(e)
    401 -> "Сессия истекла. Войдите снова."
    403 -> CHAT_CLOSED
    else -> defaultHttpMessage(status)
}

/** Whether the dial loop may pay for another attempt: a server that answered 401 or 403 will answer the same way. */
internal fun retryAfterDialFailure(e: Throwable): Boolean = handshakeStatus(e) !in setOf(401, 403)

/**
 * A dropped socket that never opened is retried 4, 8, 16 and then 30 s apart rather than
 * every two seconds, so an unreachable backend costs one dial per half minute. A socket
 * that did open restarts the schedule: losing a live connection is worth a fast retry.
 */
internal fun reconnectBackoffMs(failures: Int): Long =
    (BASE_BACKOFF_MS * (1L shl failures.coerceIn(0, 4))).coerceAtMost(MAX_BACKOFF_MS)

/**
 * How many attempts in a row may find no access token before the dial loop ends. The streak
 * resets on any token, so a cold start that reads the store a moment late is not counted
 * against it; six capped attempts span about a minute and a half.
 */
internal fun keepDialing(tokenlessStreak: Int): Boolean = tokenlessStreak < MAX_TOKENLESS_DIALS

/**
 * Whether the dial must pay for a probe before knocking.
 *
 * The probe exists for one case: an access token the server no longer accepts, which the socket
 * cannot repair by itself. The token answers that question on its own — it is a JWT whose payload
 * names the second it stops working, and an expiry date is not a secret. A token with minutes of
 * life left cannot be that case, so the request that would have asked is dropped. Anything the
 * client cannot read stays suspect and the probe runs: this guess only ever removes a request,
 * never adds one.
 */
internal fun accessTokenNeedsProbe(token: String?, nowEpochSeconds: Long): Boolean {
    val exp = token?.let(::jwtExpirySeconds) ?: return true
    return exp - nowEpochSeconds < PROBE_MARGIN_SECONDS
}

private fun jwtExpirySeconds(token: String): Long? =
    token.split('.').getOrNull(1)?.let { payload ->
        runCatching {
            val json = String(Base64.getUrlDecoder().decode(payload), Charsets.UTF_8)
            (befosJson.parseToJsonElement(json) as JsonObject)["exp"]?.jsonPrimitive?.content?.toLongOrNull()
        }.getOrNull()
    }

/**
 * How much future a token must still have for the dial to trust it. Kept well below the 30 minutes
 * the backend signs, and above the time a handshake takes; not measured against a device clock.
 */
private const val PROBE_MARGIN_SECONDS = 60L

private const val BASE_BACKOFF_MS = 2_000L
private const val MAX_BACKOFF_MS = 30_000L
private const val MAX_TOKENLESS_DIALS = 6

/**
 * The transport's own word for "this never reached anything".
 *
 * It is the only answer a screen may trade for a memory of what the server once said. Every other
 * failure is the server talking — a pair that dissolved, a session that ran out, a body that could
 * not be read — and believing a cache over those would put last week's conversation in front of a
 * person the server has just told something else.
 */
private const val TRANSPORT_FAILURE = -1

class ChatRepositoryImpl(
    private val api: ApiService,
    private val client: HttpClient,
    private val tokenStore: TokenStore,
    private val scope: CoroutineScope,
    /**
     * Where this conversation is remembered between runs. Null in a build or a test that has no
     * filesystem, in which case every read is a network read and the app simply has no offline
     * face — the fallback path is never a failure, it is the absence of one feature.
     */
    private val offline: OfflineStore? = null,
) : ChatRepository {

    private val sockets = mutableMapOf<String, ChatSocket>()

    private fun socketFor(matchId: String): ChatSocket = synchronized(sockets) {
        sockets.getOrPut(matchId) { ChatSocket(client, tokenStore, matchId, scope) }
    }

    private fun key(matchId: String) = "chat/$matchId"

    /**
     * Fold what the server just said into the device's memory of this conversation.
     *
     * Every path that learns a line goes through here — a page read, a reconnect's window, a
     * successful send, and the socket's own frames — because a cache that is written on one of the
     * four is a cache that goes stale in exactly the case somebody opens the chat offline after
     * talking in it. Failures are swallowed on purpose: not being able to write a memory must not
     * be able to fail the read that produced it.
     */
    private suspend fun remember(matchId: String, lines: List<Message>) {
        val store = offline ?: return
        if (lines.isEmpty()) return
        val held = store.read(key(matchId), ChatSnapshot.serializer())?.value?.messages.orEmpty()
        store.write(key(matchId), ChatSnapshot(ChatSnapshot.merge(held, lines)), ChatSnapshot.serializer())
    }

    /**
     * What this device last knew of the conversation, or null when it knows nothing.
     *
     * Returned only when the network was asked and did not answer — never when the server refused,
     * because a 404 for a dissolved pair is a fact about the conversation and a snapshot of it is
     * not an argument against the server.
     */
    private suspend fun recall(matchId: String): List<Message>? =
        offline?.read(key(matchId), ChatSnapshot.serializer())?.value?.messages

    override suspend fun history(matchId: String, beforeId: String?): ApiResult<List<Message>> {
        val result = api.getMessages(matchId, beforeId = beforeId)
        if (result is ApiResult.Success) {
            val lines = result.data.messages.map { it.toDomain() }
            remember(matchId, lines)
            return ApiResult.Success(lines, result.fromCache)
        }
        // Only the newest page has a snapshot to fall back to: it is the one the screen opens with,
        // and a page further back is a thing the device asks for on purpose rather than the
        // conversation it is trying to read. A server that *answered* — a dissolved pair, a session
        // that ran out — is believed, because those are facts, not transport.
        if (result is ApiResult.Error && result.code == TRANSPORT_FAILURE && beforeId == null) {
            val held = recall(matchId)
            if (held != null) return ApiResult.Success(held, fromCache = true)
        }
        return result.map { page -> page.messages.map { it.toDomain() } }
    }

    override suspend fun send(matchId: String, body: String, clientMsgId: String?): ApiResult<Message> =
        api.sendMessage(matchId, body, clientMsgId).map { it.toDomain() }
            .also {
                if (it is ApiResult.Success) remember(matchId, listOf(it.data))
                if (it is ApiResult.Error) ClientDiagnostics.recordSendFailure()
            }

    override suspend fun sync(matchId: String, afterSeq: Long): ApiResult<MessageSync> {
        val result = api.syncMessages(matchId, afterSeq = afterSeq).map { page ->
            MessageSync(
                messages = page.messages.map { it.toDomain() },
                nextSeq = page.nextSeq,
                hasMore = page.hasMore,
            )
        }
        when (result) {
            is ApiResult.Success -> remember(matchId, result.data.messages)
            is ApiResult.Error -> ClientDiagnostics.recordSyncFailure()
        }
        return result
    }

    override suspend fun acknowledgeDelivered(matchId: String, messageIds: List<String>): ApiResult<Int> =
        api.acknowledgeDelivered(matchId, messageIds).map { it.delivered }

    /**
     * The same word over the open socket, when there is one. A send over a closed session throws in
     * the caller's face and the answer here is «no socket said it», which the caller reads as the
     * reason to take the REST door; a live socket's frame is answered with `delivered_ack`.
     */
    override suspend fun acknowledgeOverSocket(matchId: String, messageIds: List<String>): Boolean =
        socketFor(matchId).acknowledge(messageIds)

    override suspend fun markRead(matchId: String): ApiResult<Unit> = api.markRead(matchId)

    override suspend fun recall(matchId: String, messageId: String): ApiResult<Unit> =
        api.recallMessage(matchId, messageId)

    // The socket's own frames are remembered here rather than in the screen: a line that arrived
    // while the phone had a network has to be on disk by the time the phone has none, and a screen
    // that is closed when it arrives is exactly when the screen that opens offline would miss it.
    override suspend fun cachedAt(matchId: String): Long? =
        offline?.read(key(matchId), ChatSnapshot.serializer())?.savedAtEpochMs

    override fun socket(matchId: String): Flow<ChatEvent> = socketFor(matchId).events.onEach { event ->
        if (event is ChatEvent.IncomingMessage) remember(matchId, listOf(event.message))
    }

    override suspend fun sendTyping(matchId: String, typing: Boolean) =
        socketFor(matchId).sendTyping(typing)
}
