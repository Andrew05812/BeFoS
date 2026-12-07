package app.befos.presentation.chat

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import app.befos.core.network.ApiResult
import app.befos.domain.model.Message
import app.befos.domain.model.MessageStatus
import app.befos.domain.repository.ChatEvent
import app.befos.domain.repository.ChatRepository
import app.befos.domain.repository.MatchRepository
import app.befos.data.offline.ApiOutboxExecutor
import app.befos.data.offline.ChatSnapshot
import app.befos.data.offline.Outbox
import app.befos.data.offline.OutboxEntry
import app.befos.domain.repository.SafetyRepository
import app.befos.presentation.common.ReportForm
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class ChatUiState(
    val loading: Boolean = true,
    val messages: List<Message> = emptyList(),
    val draft: String = "",
    val sending: Boolean = false,
    val otherTyping: Boolean = false,
    val otherOnline: Boolean = false,
    val connected: Boolean = false,
    /** Stage 133. The socket is back and this screen is reading what it missed. */
    val syncing: Boolean = false,
    /**
     * Stage 135. These lines came from this device's own memory of the conversation, because the
     * server could not be asked — not from a read that just happened.
     *
     * The one thing a screen must never do to a person is present a memory as an answer. This flag
     * is what turns the header's quiet «нет сети» into a statement about *these* words rather than
     * about the app in general.
     */
    val fromCache: Boolean = false,
    /** When that memory was written, so the screen can say how old it is instead of not saying. */
    val cacheSavedAtEpochMs: Long? = null,
    /** More lines stand above the oldest one on screen — the verb that pulls them down. */
    val hasOlder: Boolean = false,
    /** An older page is on the wire; the lines already shown stay put while it waits. */
    val loadingOlder: Boolean = false,
    /** Why the page above the thread did not come. Kept apart from [historyError]: the conversation
     * below it was read perfectly well, and a full-screen failure would say otherwise. */
    val olderError: String? = null,
    /**
     * What the queue said when it finally gave up on a line this thread is still showing.
     *
     * Deliberately not [sendError]: that one is the composer's own answer to a tap that never
     * left the device, and its notice promises the text is still in the field. This one is about
     * a line that *was* written down, is still on screen, and needs the person's tap to go again —
     * two different objects, so two different sentences and two different verbs.
     */
    val queueError: String? = null,
    val partnerName: String? = null,
    /**
     * Who the thread is with, taken from the same read that brings the name. A complaint has to name
     * a person, and the pair id is not one; the id arrives with the partner's card, so a conversation
     * opened while the network was down has no one to report until that card answers.
     */
    val partnerUserId: String? = null,
    val historyError: String? = null,
    val sendError: String? = null,
    /**
     * Why a line that was meant to go on living stayed on the screen. The refusal is the only case
     * where the person is told about a tap that erased nothing, because the erasure cannot be undone
     * and the words are already gone from the server's side.
     */
    val recallError: String? = null,
    /**
     * The typed line whose erasure the person has been asked to confirm. Holding the whole line,
     * rather than its id, is what lets the question quote the words back — once the answer is given
     * the server keeps nothing of them, and a confirmation that named only a number would ask about
     * something the person can no longer read.
     */
    val recallConfirmation: Message? = null,
    /**
     * Why the socket is not live, in the same product voice as every other failure. Null until
     * the dial answers: a drop that ended cleanly leaves the generic reconnecting line.
     */
    val socketReason: String? = null,
    /**
     * Whether the server refuses this thread as one that does not exist. A read of a dissolved
     * pair is not a page that failed to arrive: the refusal is the pair's state, so another read
     * of the same id pays for the same answer, and a screen that keeps offering one promises what
     * cannot happen. Only a read of the thread sets it, and only a page that arrived takes it back.
     */
    val gone: Boolean = false,
)

/**
 * How many lines one page of history is.
 *
 * The server's page size for this door, mirrored here for exactly one decision: whether a page
 * that came back means the thread has more above it. The answer's type carries the lines and not
 * the server's own `has_more`, so the count is the honest stand-in — a page that returns fewer
 * lines than were asked for is the beginning of the thread, whatever else is true.
 */
private const val HISTORY_PAGE = 50

class ChatViewModel(
    private val chatRepository: ChatRepository,
    private val matchRepository: MatchRepository,
    safetyRepository: SafetyRepository,
    private val matchId: String,
    /**
     * A line another screen handed over for the pair to send, already sitting in the composer when
     * the thread opens. It is a draft and nothing more: this ViewModel never sends it, so the message
     * stays the person's own, and an edit of it is an edit of a draft that has not been attempted
     * yet — `pendingAttempt` is still empty.
     */
    private val initialDraft: String? = null,
    /**
     * The durable queue of things this device owes the server. Null in the tests that are about
     * everything a send does *except* leaving the device, in which case a send that cannot reach
     * anything behaves exactly as it did before the queue existed: the text comes back to the
     * composer and the refusal is named.
     */
    private val outbox: Outbox? = null,
) : ViewModel() {

    private val _uiState = MutableStateFlow(
        ChatUiState(draft = initialDraft?.takeIf { it.isNotBlank() }.orEmpty())
    )
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    /**
     * The complaint form the profile screen and the deck render too. A conversation is where a
     * person becomes unpleasant over time, and until stage 102 the only flag in the product sat on
     * the card — which a pair can open, but which is not where the reason to complain is read.
     */
    val report = ReportForm(safetyRepository, viewModelScope)

    private var socketJob: Job? = null

    /**
     * The one send attempt that has not been answered yet, named by the app. The name is
     * what lets a retry of a lost response reuse the stored message instead of writing a
     * second copy; it belongs to exactly the text that failed, so an edit ends it.
     */
    private var pendingAttempt: PendingAttempt? = null

    private data class PendingAttempt(val body: String, val clientMsgId: String)

    private var socketWasDown = false

    /**
     * Operations this screen has already reacted to, so one completion is one catch-up read and
     * one notice rather than one per re-emission of a list that still holds the receipt.
     */
    private val settledSeen = mutableSetOf<String>()

    private var partnerJob: Job? = null

    init {
        loadHistory()
        observeSocket()
        loadPartner()
        observeQueue()
    }

    /**
     * The header names the conversation, and `init` is the only other thing that asks for the name.
     * Opening a thread while the network was down therefore left it anonymous for the rest of the
     * screen's life: the refusal was dropped without a word and nothing ever asked again. A
     * connection is the moment the network is known to answer, so that is when the missing name is
     * asked for — once per connection, never while a read of it is already in flight, and not at
     * all once the name is already on screen.
     */
    private fun loadPartner() {
        if (_uiState.value.partnerName != null || partnerJob?.isActive == true) return
        partnerJob = viewModelScope.launch {
            when (val result = matchRepository.partner(matchId)) {
                is ApiResult.Success -> _uiState.update {
                    it.copy(partnerName = result.data.name, partnerUserId = result.data.userId)
                }
                // Nothing to tell the person: the header keeps its own word for a partner whose
                // name has not arrived, and the next connection retries it.
                is ApiResult.Error -> Unit
            }
        }
    }

    private fun loadHistory() {
        viewModelScope.launch {
            when (val result = chatRepository.history(matchId)) {
                is ApiResult.Success -> _uiState.update { state ->
                    val held = state.messages.filter { it.id.startsWith(ChatSnapshot.LOCAL_PREFIX) }
                    state.copy(
                        loading = false,
                        gone = false,
                        // The server's position first; a server that predates it leaves every seq
                        // at 0 ('the page is the order'), as does the first line until it is answered.
                        // A line this device is still owed the network for is folded back in: a
                        // read must not unmake a sentence the person has already seen on screen.
                        messages = merge(result.data.sortedWith(inOrder), held),
                        historyError = null,
                        fromCache = result.fromCache,
                        // A page that came back short is the thread's beginning — that is what the
                        // server's own `has_more` would say, and this answer's type does not carry
                        // it. A full page only *suggests* more, so one tap may buy one empty
                        // request; the short answer after it closes the verb for good.
                        hasOlder = result.data.size >= HISTORY_PAGE,
                        olderError = null,
                    )
                }
                // The read itself writes the receipt and tells the partner's socket, so a page
                // that arrived needs no second call — and a page that did not arrive must not
                // claim a backlog the person never saw.
                is ApiResult.Error -> _uiState.update {
                    it.copy(
                        loading = false,
                        historyError = result.message,
                        gone = it.gone || isEndOfThread(result.code),
                    )
                }
            }
            if (_uiState.value.fromCache) {
                // Only ever asked once the answer was already known to be a memory of one: the
                // moment the screen says "these words are from this device" it owes the person the
                // age of that memory too, and an unknown age would be the same promise in weaker ink.
                _uiState.update { it.copy(cacheSavedAtEpochMs = chatRepository.cachedAt(matchId)) }
            }
        }
    }

    /**
     * Pull down the lines above the ones on the screen.
     *
     * The conversation grows downward in the thread and *upward* in the reader's own history: the
     * first page is the newest window, and everything older is asked for by naming the oldest line
     * the device already holds. The lines already on screen stay exactly where they are — a page
     * that arrived is appended above them by the same merge the first read uses, so a person in
     * the middle of reading never watches the thread jump.
     */
    fun loadOlder() {
        val state = _uiState.value
        if (state.loadingOlder || state.loading) return
        val anchor = state.messages.firstOrNull { !it.id.startsWith(ChatSnapshot.LOCAL_PREFIX) }
            ?: return
        _uiState.update { it.copy(loadingOlder = true, olderError = null) }
        viewModelScope.launch {
            when (val result = chatRepository.history(matchId, beforeId = anchor.id)) {
                is ApiResult.Success -> _uiState.update { current ->
                    val older = result.data.sortedWith(inOrder)
                    current.copy(
                        messages = merge(current.messages, older),
                        loadingOlder = false,
                        // A page that arrived is the pair answering for itself: whatever refused
                        // the screen earlier, the rows it just handed over say the thread lives.
                        gone = false,
                        // A short page means the thread begins here and the verb goes away; a full
                        // one leaves it standing so the reader can ask again.
                        hasOlder = older.size >= HISTORY_PAGE,
                    )
                }
                is ApiResult.Error -> _uiState.update {
                    // The thread below keeps its place. One page above it did not arrive, and the
                    // notice that says so is the only thing that changes — a full-screen failure
                    // would claim the conversation itself could not be read.
                    it.copy(loadingOlder = false, olderError = result.message)
                }
            }
        }
    }

    fun retryOlder() = loadOlder()

    fun retryHistory() {
        // A thread that is already on screen keeps showing while its replacement is fetched:
        // blanking it would trade the bubbles the reader is looking at for a skeleton.
        _uiState.update { it.copy(loading = it.messages.isEmpty(), historyError = null) }
        loadHistory()
    }

    private fun observeSocket() {
        socketJob = viewModelScope.launch {
            chatRepository.socket(matchId).collect { event ->
                when (event) {
                    is ChatEvent.IncomingMessage -> {
                        upsert(event.message)
                        // Stage 133. The phone screens this thread right now, so the line is held:
                        // the word goes back on the socket, and the sender's bubble moves off
                        // «отправлено» without the reader opening a chat they are already looking at.
                        if (!event.message.isOwn) {
                            val ids = listOf(event.message.id)
                            if (!chatRepository.acknowledgeOverSocket(matchId, ids)) {
                                val ack = chatRepository.acknowledgeDelivered(matchId, ids)
                                // Stage 135. The receipt is what moves the partner's bubble to
                                // «доставлено», and a line that arrives with no network behind it
                                // would leave that bubble standing at «отправлено» for as long as
                                // the sender waits. The server answers a repeat with `delivered: 0`,
                                // so writing it down costs nothing but the row it repeats.
                                if (ack is ApiResult.Error && ack.code == TRANSPORT_FAILURE) {
                                    queueReceipt(ids)
                                }
                            }
                        }
                    }
                    // Stage 133. The pair's devices answered for these lines: the author's own
                    // bubbles carry «доставлено» from the ids they hold, never from a timestamp.
                    is ChatEvent.Delivered -> markDelivered(event.messageIds)
                    // Stage 133. The greeting is the connection — and, on a reconnect, the position the
                    // room states. Nothing here is drawn; what it changes is which read follows it. A
                    // dial that never answered a greeting, or a socket that went quiet unbroken,
                    // reaches the screen as Connected alone: it can close that, and it cannot open a
                    // gap, because a flag without a position is not one to read from.
                    is ChatEvent.SyncReady -> {
                        val wasDown = socketWasDown
                        socketWasDown = false
                        _uiState.update { it.copy(connected = true, socketReason = null) }
                        if (wasDown) {
                            // Where this screen stopped, not where the room now stands: a greeting
                            // is the server's high-water mark, and asking from it would skip every
                            // line written while the socket was down.
                            val knownThrough = _uiState.value.messages.maxOfOrNull { it.seq } ?: 0L
                            fillGap(knownThrough)
                        }
                        loadPartner()
                    }
                    is ChatEvent.Typing -> _uiState.update { it.copy(otherTyping = event.typing) }
                    // Stage 137. The footer the author reads is drawn from `status`, so the receipt
                    // has to move that word too: a flag without the word leaves «доставлено» on a
                    // line the pair has already opened, and only a reopen would ever correct it.
                    is ChatEvent.Read -> _uiState.update { st ->
                        st.copy(messages = st.messages.map {
                            if (it.isOwn) it.copy(isRead = true, status = MessageStatus.READ) else it
                        })
                    }
                    is ChatEvent.Recalled -> drop(event.messageId)
                    is ChatEvent.Presence -> _uiState.update { it.copy(otherOnline = event.online) }
                    // A socket that opened says `sync_ready` first, and Connected says nothing a
                    // greeting does not: the greeting is the connection, and the drop is reported
                    // by `Disconnected` alone, so no bubble claims a link on a bare flag.
                    is ChatEvent.Connected -> Unit
                    is ChatEvent.Disconnected -> {
                        // The connection lives in a StateFlow, which re-states its current value to
                        // every new collector, so the first frame of a screen can be `Disconnected`
                        // while the socket has never been up. Only losing a connection this screen
                        // has actually had leaves a page nobody has read.
                        if (_uiState.value.connected) socketWasDown = true
                        _uiState.update { it.copy(connected = false, otherTyping = false) }
                    }
                    // A frame the server refused while the socket is healthy says nothing the
                    // user can act on; the same text while the socket is down is the reason the
                    // reconnect has not finished, and the status line says it for them.
                    is ChatEvent.Error -> _uiState.update {
                        if (it.connected) it else it.copy(socketReason = event.message)
                    }
                }
            }
        }
    }

    /**
     * What arrived while the socket was down exists only in the database, so the gap is filled from
     * the conversation's own position instead of being guessed at.
     *
     * `cursor` is the newest `seq` this screen holds: everything above it was written while the
     * socket was down, so asking from it cannot step over a line the socket will never repeat. The
     * greeting (`SyncReady`) is the connection, not the cursor — its number is where the room now
     * stands, which may be many lines past this device. The first connection of a screen is not a
     * gap — its history load is the same read — so only a socket that comes back after dropping
     * calls this.
     *
     * A cursor can be 0 against a server that predates the position, or on the first open of an empty
     * thread: the read then answers the newest window, and the merge below settles it by id (a line the
     * screen already has is not drawn twice), so nothing is guessed either way.
     */
    private fun fillGap(cursor: Long) {
        viewModelScope.launch {
            val known = _uiState.value.messages.mapTo(HashSet()) { it.id }
            var next = cursor
            var fetched = 0
            _uiState.update { it.copy(syncing = true) }
            try {
                while (true) {
                    val page = when (val result = chatRepository.sync(matchId, next)) {
                        is ApiResult.Error -> {
                            // The status pill has just said the link is back, so a page that did not come
                            // through it cannot go unmentioned: the gap stays real until the read answers,
                            // and naming it is what gives the retry something to act on. A page the pair
                            // refuses outright is not a gap the next read closes.
                            _uiState.update {
                                it.copy(
                                    historyError = result.message,
                                    gone = it.gone || isEndOfThread(result.code),
                                )
                            }
                            return@launch
                        }
                        is ApiResult.Success -> {
                            fetched += result.data.messages.count { it.id !in known }
                            known += result.data.messages.map { it.id }
                            _uiState.update {
                                it.copy(messages = merge(it.messages, result.data.messages),
                                    otherTyping = false, historyError = null, gone = false)
                            }
                            result.data
                        }
                    }
                    if (page.messages.isEmpty()) break
                    if (!page.hasMore || page.nextSeq <= next) break
                    next = page.nextSeq
                }
            } finally {
                _uiState.update { it.copy(syncing = false) }
            }
            if (fetched == 0) _uiState.update { it.copy(historyError = null) }
        }
    }

    /**
     * The thread with a fresh window folded in, by id: a line the screen already holds keeps the words
     * that describe it unless the window is newer, and a line it does not hold is added.
     *
     * A re-read of the same window therefore draws nothing a second time, and the speaker's blocks
     * close as a window that begins mid-conversation begins around a sentence rather than a change
     * of speaker.
     */
    private fun merge(held: List<Message>, window: List<Message>): List<Message> {
        if (window.isEmpty()) return held
        val byId = LinkedHashMap<String, Message>(held.size + window.size)
        for (line in held) byId[line.id] = line
        for (line in window) {
            val old = byId[line.id]
            // An older copy of a line never replaces a newer word about it: a status can only move
            // forward, and a reopened window may carry the line as it stood before the acknowledgement.
            byId[line.id] = when {
                old == null -> line
                statusRank(line) < statusRank(old) && !line.isRead -> old
                line.isRead && !old.isRead -> line
                else -> old
            }
        }
        val ordered = byId.values.toList()
        return ordered.sortedWith(inOrder)
    }

    /**
     * Where a line sits in the conversation. The server's position when it named one — a socket
     * frame that predates stage 133, or the local echo of a send before its answer, leaves `seq` at 0,
     * and such a line is ordered by the clock it was stamped with instead of being drawn first.
     */
    private val inOrder: Comparator<Message> = compareBy<Message>(
        { if (it.seq > 0) it.seq else Long.MAX_VALUE },
        { it.createdAt },
        { it.id },
    )

    private fun statusRank(line: Message): Int = when (line.status) {
        MessageStatus.READ -> 3
        MessageStatus.DELIVERED -> 2
        MessageStatus.SENT -> 1
        // Below every server word: a line nobody has been told about cannot outrank one somebody
        // has, and this rank is what stops a local echo from being treated as the newer truth
        // when the server's own row for the same sentence finally arrives.
        MessageStatus.QUEUED -> 0
        null -> if (line.isRead) 3 else 0
    }


    private fun upsert(message: Message) {
        _uiState.update { state ->
            if (state.messages.any { it.id == message.id }) return@update state
            val next = merge(state.messages, listOf(message))
            state.copy(messages = next, otherTyping = false)
        }
        if (!message.isOwn) {
            viewModelScope.launch { chatRepository.markRead(matchId) }
        }
    }

    /** Replaces the state of the author's own bubbles with what the partner's device has said. */
    private fun markDelivered(messageIds: Collection<String>) {
        val ids = messageIds.toHashSet()
        if (ids.isEmpty()) return
        _uiState.update { state ->
            state.copy(
                messages = state.messages.map { line ->
                    when {
                        line.id in ids && line.isOwn && line.status != MessageStatus.READ ->
                            line.copy(status = MessageStatus.DELIVERED)
                        line.id in ids && line.isOwn -> line.copy(isRead = true, status = MessageStatus.READ)
                        else -> line
                    }
                }
            )
        }
    }

    /**
     * Takes a line the thread no longer holds out of the screen. Both the frame and the answer to
     * this screen's own tap end up here, and either may be the second to say it: a tap whose socket
     * had dropped still erased the line on the server, and a frame can arrive while the HTTP answer
     * is on its way.
     */
    private fun drop(messageId: String) {
        _uiState.update { state ->
            if (state.messages.none { it.id == messageId }) return@update state
            state.copy(messages = state.messages.filterNot { it.id == messageId })
        }
    }

    /**
     * Opens the question about a line the person typed. Only a sentence somebody typed can be asked
     * about: the lines the pair's agreement writes are the plan's own record, and the server refuses
     * them as firmly as it refuses a partner's — an action the tap cannot perform is not offered.
     */
    fun askRecall(message: Message) {
        if (!message.isOwn || message.isPlanEvent) return
        _uiState.update { it.copy(recallConfirmation = message, recallError = null) }
    }

    fun cancelRecall() {
        _uiState.update { it.copy(recallConfirmation = null) }
    }

    /**
     * Erases the confirmed line. The words are gone either way, so the screen does not wait for the
     * frame to say it: the socket that would carry it may be down on this very device, and a bubble
     * that outlives its own erasure promises a text the server no longer holds.
     */
    fun confirmRecall() {
        val message = _uiState.value.recallConfirmation ?: return
        _uiState.update { it.copy(recallConfirmation = null) }
        viewModelScope.launch {
            when (val result = chatRepository.recall(matchId, message.id)) {
                is ApiResult.Success -> drop(message.id)
                is ApiResult.Error -> _uiState.update { it.copy(recallError = result.message) }
            }
        }
    }

    fun dismissRecallError() {
        _uiState.update { it.copy(recallError = null) }
    }

    fun onDraftChange(v: String) {
        val wasTyping = _uiState.value.draft.isNotBlank()
        // A failed send keeps its name only while the text that failed sits untouched; once
        // the person edits, the next send is a new message and must be free to store.
        pendingAttempt = pendingAttempt?.takeIf { it.body == v.trim() }
        _uiState.update { it.copy(draft = v) }
        // One frame per blank/non-blank transition instead of one per keystroke.
        if (wasTyping != v.isNotBlank()) viewModelScope.launch { sendTypingHint(v.isNotBlank()) }
    }

    /**
     * A typing frame is a hint about the composer, not the message: the partner's indicator, not
     * their inbox. The socket that carries it can be closing right now — Ktor's write channel
     * answers a send after its session ended with `ClosedSendChannelException` — and neither call
     * site is on the path a message travels, which goes over HTTP. Letting that exception out of
     * `send` threw between `sending = true` and the request, so the typed text was already off the
     * screen, the send button was already disabled, and the refusal the person needed to see never
     * arrived; letting it out of the keystroke frame escaped the coroutine as an unhandled
     * exception over an indicator. The `finally` that drops that session also drops `_connected`,
     * so the link is still reported by the status line — a hint is all this swallows.
     */
    private suspend fun sendTypingHint(typing: Boolean) {
        try {
            chatRepository.sendTyping(matchId, typing)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            // `ChatRepository.sendTyping` has these two call sites and nothing else, and the
            // product has no retry for an indicator — the message it travels beside is the part
            // that owes the person an answer.
        }
    }

    fun send() {
        val body = _uiState.value.draft.trim()
        if (body.isEmpty() || _uiState.value.sending) return
        val attempt = pendingAttempt?.takeIf { it.body == body }
            ?: PendingAttempt(body, UUID.randomUUID().toString())
        pendingAttempt = attempt
        _uiState.update { it.copy(sending = true, draft = "", sendError = null) }
        viewModelScope.launch {
            sendTypingHint(false)
            when (val result = chatRepository.send(matchId, attempt.body, attempt.clientMsgId)) {
                is ApiResult.Success -> {
                    pendingAttempt = null
                    upsert(result.data)
                    _uiState.update { it.copy(sending = false) }
                }
                // The attempt keeps its name: an unanswered send may have stored the message,
                // and a retry under the same name is the difference between one copy and two.
                is ApiResult.Error -> if (result.code == TRANSPORT_FAILURE && outbox != null) {
                    // Nothing reached the server, so nothing it holds can be contradicted by
                    // trying again — and the person has already watched the line leave the
                    // composer. It is written down first and sent later, which is the only
                    // honest answer to a tap made in a lift: not «sent», not «failed», but owed.
                    val entry = OutboxEntry(
                        id = attempt.clientMsgId,
                        kind = OutboxEntry.KIND_MESSAGE,
                        matchId = matchId,
                        payload = attempt.body,
                        createdAtEpochMs = System.currentTimeMillis(),
                    )
                    if (outbox.enqueue(entry)) {
                        pendingAttempt = null
                        _uiState.update { it.copy(sending = false) }
                    } else {
                        // The queue could not take it — a full disk, a store with no account to
                        // write under. Saying so keeps the composer's own promise: the text comes
                        // back to be sent by a hand that can.
                        _uiState.update {
                            it.copy(
                                sending = false,
                                draft = attempt.body,
                                sendError = result.message,
                            )
                        }
                    }
                } else _uiState.update {
                    it.copy(sending = false, draft = attempt.body, sendError = result.message)
                }
            }
        }
    }

    fun dismissSendError() {
        _uiState.update { it.copy(sendError = null) }
    }

    /**
     * What this thread still owes the server, and what the server has said about it.
     *
     * The queue is the authority on which lines this device is still carrying, so the screen is
     * drawn from it rather than keeping a second list of its own: a line is on screen as a
     * waiting bubble exactly while its operation is `pending` or `syncing`, and it stops being
     * one the moment the server answers — which is also when the catch-up read pulls in the row
     * the server actually stored. One source, so a bubble cannot outlive the thing it stands for.
     *
     * `first` is what keeps a restart quiet. An operation that finished while the app was closed
     * is still in the queue as a receipt, and reacting to it again would fire one catch-up read
     * per retained row the first time a screen opens; the first emission only marks them known.
     */
    private fun observeQueue() {
        val queue = outbox ?: return
        var first = true
        viewModelScope.launch {
            queue.entries.collect { entries ->
                val mine = entries.filter {
                    it.kind == OutboxEntry.KIND_MESSAGE && it.matchId == matchId
                }
                // A line stays a waiting bubble for as long as its operation has not been
                // answered — including one the queue has given up on. Removing it on a refusal
                // would take the person's own sentence off the screen at the exact moment they
                // most need to see it, and the notice below is what says why it is still there.
                val waiting = mine.filter { it.status != OutboxEntry.STATUS_SYNCED }
                val waitingIds = waiting.mapTo(HashSet()) { it.id }
                val refused = mine.lastOrNull { it.status == OutboxEntry.STATUS_FAILED }
                _uiState.update { state ->
                    val held = state.messages.filter { line ->
                        !line.id.startsWith(ChatSnapshot.LOCAL_PREFIX) ||
                            line.id.removePrefix(ChatSnapshot.LOCAL_PREFIX) in waitingIds
                    }
                    val born = waiting
                        .filter { entry -> held.none { it.id == echoId(entry) } }
                        .map { entry -> echo(entry) }
                    state.copy(
                        messages = merge(held, born),
                        queueError = refused?.let { it.failure ?: SEND_DID_NOT_GO },
                    )
                }
                for (entry in mine) {
                    if (entry.status != OutboxEntry.STATUS_SYNCED) continue
                    // Reacted to once. The receipt of a send that finished while the app was
                    // closed stays in the queue, and announcing it per emission would fire one
                    // catch-up read per retained row the first time a screen opens.
                    if (first || !settledSeen.add(entry.id)) continue
                    // The server has it. The bubble this device drew was a promise about a row
                    // that did not exist; the pair's own position is where that row is now, so the
                    // catch-up the reconnect already uses brings it in and replaces the promise.
                    fillGap(_uiState.value.messages.maxOfOrNull { it.seq } ?: 0L)
                }
                first = false
            }
        }
    }

    /** The id a queued operation's waiting bubble carries until the server answers for it. */
    private fun echoId(entry: OutboxEntry): String = ChatSnapshot.LOCAL_PREFIX + entry.id

    /**
     * Write down a receipt this device could not hand over. No bubble for it and no status word:
     * the person never tapped anything, and what is being kept is the *other* phone's claim that
     * it is holding a line — a claim that costs nothing to repeat and nothing to drop, which is
     * the whole reason it is allowed into the queue when a tap in the deck is not.
     */
    private fun queueReceipt(ids: List<String>) {
        val queue = outbox ?: return
        viewModelScope.launch {
            queue.enqueue(
                OutboxEntry(
                    id = UUID.randomUUID().toString(),
                    kind = OutboxEntry.KIND_DELIVERED,
                    matchId = matchId,
                    payload = ApiOutboxExecutor.receiptPayload(ids),
                    createdAtEpochMs = System.currentTimeMillis(),
                ),
            )
        }
    }

    private fun echo(entry: OutboxEntry): Message = Message(
        id = echoId(entry),
        matchId = matchId,
        // No `sender_id`, because there is no row to have one yet: the field describes what the
        // server stored, and nothing has. The bubble draws from `isOwn`, which is a fact about
        // this device and needs no answer from anybody.
        senderId = "",
        body = entry.payload.orEmpty(),
        createdAt = java.time.Instant.ofEpochMilli(entry.createdAtEpochMs).toString(),
        isRead = false,
        isOwn = true,
        status = MessageStatus.QUEUED,
    )

    /** Put the lines the queue gave up on back in front of the person who wrote them. */
    fun retryQueuedSends() {
        _uiState.update { it.copy(queueError = null) }
        viewModelScope.launch { outbox?.retryFailed() }
    }

    fun dismissQueueError() {
        _uiState.update { it.copy(queueError = null) }
    }

    /**
     * Opens the complaint form for the partner. Asking for a moderator is not asking to keep
     * writing: a thread the server has closed for messages still has a person to report, and the
     * only thing that has to have arrived first is the id naming them — the pair id is not one.
     */
    fun askReport() {
        val userId = _uiState.value.partnerUserId ?: return
        report.open(userId)
    }

    fun closeReport() = report.close()

    override fun onCleared() {
        super.onCleared()
        socketJob?.cancel()
    }
}

/**
 * Whether a refused thread read ends the conversation instead of pausing it.
 *
 * The status is the only part of the answer that separates the two, and `ApiResult.Error` carries
 * it. Measured on the live stand (`s72_d11_block_pair.txt`, прогон 03:17:13…03:17:16 UTC): after
 * one partner blocks, every read of the pair answers 404 on both sides, because
 * `ChatService._require_membership` raises the same `NotFoundError` for a row that is not there as
 * for a row that is not yours. A transport failure is worded by the client as -1, and a session
 * that has run out as 401 — both can answer differently on the next read, so neither ends a thread.
 */
private fun isEndOfThread(code: Int): Boolean = code == 404

/**
 * The transport's own word for "this never reached anything", and the only failure an operation
 * may be queued from. Every other refusal is the server having read the message and answered it,
 * and re-sending what was already answered is how one sentence becomes two.
 */
private const val TRANSPORT_FAILURE = -1

/** What the notice says when the queue finally gave up on a line nobody else will carry. */
private const val SEND_DID_NOT_GO = "Сообщение не отправилось. Нажмите, чтобы попробовать ещё раз."
