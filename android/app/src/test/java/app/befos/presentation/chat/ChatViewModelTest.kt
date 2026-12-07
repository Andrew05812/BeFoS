package app.befos.presentation.chat

import app.befos.MainDispatcherRule
import app.befos.core.network.ApiResult
import app.befos.domain.model.Message
import app.befos.domain.model.MessageKinds
import app.befos.domain.model.MessageStatus
import app.befos.domain.model.PublicProfile
import app.befos.domain.repository.ChatEvent
import app.befos.domain.repository.ChatRepository
import app.befos.domain.repository.MatchRepository
import app.befos.domain.repository.MessageSync
import app.befos.domain.repository.SafetyRepository
import io.mockk.coEvery
import io.mockk.coVerify
import io.mockk.every
import io.mockk.mockk
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.channels.ClosedSendChannelException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.merge
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ChatViewModelTest {

    @get:Rule
    val mainRule = MainDispatcherRule()

    private val events = MutableSharedFlow<ChatEvent>(extraBufferCapacity = 16)
    private val repo: ChatRepository = mockk {
        every { socket(any()) } returns events
        // Stage 133. A catch-up from the greeting that finds nothing newer is the ordinary
        // reconnect; a case about a missed page states its own answer.
        coEvery { sync(any(), any()) } returns ApiResult.Success(MessageSync(emptyList()))
        // The ack of a line that flies in goes back on the socket while the thread is on screen.
        coEvery { acknowledgeOverSocket(any(), any()) } returns true
        coEvery { acknowledgeDelivered(any(), any()) } returns ApiResult.Success(1)
    }
    // The header name comes from `partner`; cases that watch it re-stub it, the rest keep the refusal.
    private val matchRepo: MatchRepository = mockk {
        coEvery { partner(any()) } returns ApiResult.Error(404, "no partner")
    }
    // Held by the complaint form the thread now carries. Cases that do not report leave it
    // unstubbed, so a send nobody asked for fails loudly instead of quietly succeeding.
    private val safety: SafetyRepository = mockk()

    private fun profile(name: String) = PublicProfile(
        userId = "them", name = name, age = 27, city = "Казань", about = null,
        datingGoal = "relationship", gender = "female", interests = emptyList(),
        photoUrls = emptyList(), compatibility = 74, categories = emptyList(),
        sharedInterests = emptyList(),
    )

    private fun message(id: String, own: Boolean, body: String = "hi", seq: Long = 0) = Message(
        id = id, matchId = "m1", senderId = if (own) "me" else "them",
        body = body, createdAt = "2026-01-01T00:00:0$id", isRead = false, isOwn = own,
        seq = seq,
    )

    @Test
    fun `history loads sorted messages`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("2", false), message("1", true)))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(listOf("1", "2"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `send appends returned message and clears draft`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "привет", any()) } returns ApiResult.Success(message("9", true, "привет"))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("привет")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals("", vm.uiState.value.draft)
        assertEquals(listOf("9"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a rejected send puts the text back on screen`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "too long", any()) } returns
            ApiResult.Error(422, "Сообщение слишком длинное — разбейте его на два.")

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("too long")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // A message the server refused must not silently vanish with the draft.
        assertEquals("too long", vm.uiState.value.draft)
        assertEquals("Сообщение слишком длинное — разбейте его на два.", vm.uiState.value.sendError)
        assertTrue(vm.uiState.value.messages.isEmpty())
    }

    @Test
    fun `a double tap on send posts one message`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "hey", any()) } coAnswers {
            delay(50)
            ApiResult.Success(message("5", true, "hey"))
        }

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("hey")
        vm.send()
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 1) { repo.send("m1", "hey", any()) }
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a retry of a send that never got an answer keeps the same name`() = runTest {
        val names = mutableListOf<String?>()
        var attempts = 0
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "again", captureNullable(names)) } coAnswers {
            attempts++
            // The first answer is a transport failure: the request may or may not have
            // reached the server, which is exactly what a named send is for.
            if (attempts == 1) ApiResult.Error(-1, "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.")
            else ApiResult.Success(message("9", true, "again"))
        }

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("again")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(2, names.size)
        assertEquals(1, names.distinct().size)
        assertTrue(names.first() != null)
        assertEquals(listOf("9"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a send retyped after an edit is a new message`() = runTest {
        val names = mutableListOf<String?>()
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "again", captureNullable(names)) } returnsMany listOf(
            ApiResult.Error(-1, "Сервер недоступен. Проверьте соединение и попробуйте ещё раз."),
            ApiResult.Success(message("9", true, "again")),
        )

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("again")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        // The person edits the text and puts it back: the next send is their intent, not a
        // retry of the old one, so it must be free to store.
        vm.onDraftChange("ага")
        vm.onDraftChange("again")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(2, names.size)
        assertEquals(2, names.distinct().size)
    }

    @Test
    fun `socket echo of own sent message is deduplicated`() = runTest {        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "hey", any()) } returns ApiResult.Success(message("5", true, "hey"))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("hey")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Backend echoes the same message over the socket.
        events.tryEmit(ChatEvent.IncomingMessage(message("5", true, "hey")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(1, vm.uiState.value.messages.size)
    }

    @Test
    fun `incoming message from other party is appended`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.IncomingMessage(message("7", false, "здорово")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertTrue(vm.uiState.value.messages.any { it.id == "7" })
    }

    @Test
    fun `a live read frame moves the author's line to прочитано`() = runTest {
        // Stage 137. The footer the author reads is drawn from `status`, not from `isRead`, so a
        // receipt that only flips the flag leaves «доставлено» on screen while the pair has
        // already opened the thread — the sender waits for a word that never comes.
        val read = message("5", true).copy(status = MessageStatus.DELIVERED, isRead = false)
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(read))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(MessageStatus.DELIVERED, vm.uiState.value.messages.single().status)

        events.tryEmit(ChatEvent.Read("them"))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(MessageStatus.READ, vm.uiState.value.messages.single().status)
        assertTrue(vm.uiState.value.messages.single().isRead)
    }

    @Test
    fun `a delivered frame after a read does not walk the line back`() = runTest {
        // Stage 137. The two receipts cross on the wire: the outbox retries an unacked row every
        // few seconds, so a `delivered` for a line the pair has already read reaches the author
        // after `read` did. The screen must not step backwards to a word that is now untrue.
        val read = message("5", true).copy(status = MessageStatus.READ, isRead = true)
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(read))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.Delivered(listOf("5")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(MessageStatus.READ, vm.uiState.value.messages.single().status)
        assertTrue(vm.uiState.value.messages.single().isRead)
    }

    @Test
    fun `connection state tracks socket connect and disconnect`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Not connected until the socket opens.
        assertEquals(false, vm.uiState.value.connected)

        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(true, vm.uiState.value.connected)

        // A typing indicator is cleared when the socket drops.
        events.tryEmit(ChatEvent.Typing(userId = "them", typing = true))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(true, vm.uiState.value.otherTyping)

        events.tryEmit(ChatEvent.Disconnected)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(false, vm.uiState.value.connected)
        assertEquals(false, vm.uiState.value.otherTyping)
    }

    @Test
    fun `a socket that will not open says why on the status line`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Nothing is connected yet, so the generic line stands until the dial answers.
        assertEquals(null, vm.uiState.value.socketReason)

        events.tryEmit(ChatEvent.Error("Этот чат больше недоступен."))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The reason replaces the promise of a recovery that cannot happen.
        assertEquals("Этот чат больше недоступен.", vm.uiState.value.socketReason)
        assertEquals(false, vm.uiState.value.connected)
    }

    @Test
    fun `a socket that came back stops repeating the old reason`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.Error("Сервер не отвечает. Попробуйте ещё раз."))
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(true, vm.uiState.value.connected)
        assertEquals(null, vm.uiState.value.socketReason)
    }

    @Test
    fun `a frame the server refuses over a live socket does not claim the link is down`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Error("Сообщение не отправлено. Попробуйте ещё раз."))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The socket is up and answered; a status line about a lost connection would be false.
        assertEquals(true, vm.uiState.value.connected)
        assertEquals(null, vm.uiState.value.socketReason)
    }

    @Test
    fun `a reconnect reads the messages that arrived while the socket was down`() = runTest {
        coEvery { repo.history("m1", any()) } returns
            ApiResult.Success(listOf(message("1", false, "привет", seq = 100)))
        // The room now stands at 2; the screen's own edge is 100, so that is what it asks from.
        coEvery { repo.sync("m1", 100) } returns
            ApiResult.Success(MessageSync(listOf(message("2", false, "пока", seq = 101))))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })

        // The screen joins a socket that is already open: the greeting states where the room
        // stands, and the page already on screen is the one it loaded — nothing is read again.
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        coVerify(exactly = 0) { repo.sync("m1", any()) }
        coVerify(exactly = 1) { repo.history("m1", any()) }

        // The connection really drops and comes back: this greeting is a gap, read from its own
        // number rather than from a page the screen would have had to guess at.
        events.tryEmit(ChatEvent.Disconnected)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 2))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("1", "2"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 1) { repo.history("m1", any()) }
        coVerify(exactly = 1) { repo.sync("m1", 100) }
    }

    @Test
    fun `a reconnect that finds nothing new leaves the thread alone`() = runTest {
        val known = listOf(message("1", false, "привет"))
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(known)
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.onDraftChange("черновик")

        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        assertEquals("черновик", vm.uiState.value.draft)
    }

    @Test
    fun `opening a chat does not ask for the receipt the read already wrote`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false)))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        coVerify(exactly = 0) { repo.markRead(any()) }

        // The same holds for the retry button: it re-reads the page, and the read marks again.
        vm.retryHistory()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 0) { repo.markRead(any()) }
    }

    @Test
    fun `a chat that did not load does not claim its backlog was read`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Error(0, "no network")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertTrue(vm.uiState.value.historyError != null)
        coVerify(exactly = 0) { repo.markRead(any()) }
    }

    @Test
    fun `a message arriving over the socket is still marked read`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Nothing re-reads the page here, so this receipt has no other way to travel.
        events.tryEmit(ChatEvent.IncomingMessage(message("7", false, "пока")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("7"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 1) { repo.markRead("m1") }

        events.tryEmit(ChatEvent.IncomingMessage(message("8", true, "ага")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        coVerify(exactly = 1) { repo.markRead("m1") }
    }

    @Test
    fun `a socket opening for the first time does not read the page again`() = runTest {
        // `ChatSocket` keeps the connection in a StateFlow, and a StateFlow re-states its current
        // value to every new collector: a screen that joins before the dial answers is handed
        // `Disconnected` as its first frame although the socket was never up. The shared flow the
        // other cases use cannot say that, so this one builds the stream the way production does.
        val connection = MutableStateFlow(false)
        val frames = MutableSharedFlow<ChatEvent>(extraBufferCapacity = 16)
        val dialingRepo: ChatRepository = mockk {
            every { socket(any()) } returns merge(
                connection.map { if (it) ChatEvent.Connected else ChatEvent.Disconnected },
                frames,
            )
            coEvery { history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
            coEvery { markRead("m1") } returns ApiResult.Success(Unit)
            coEvery { sendTyping(any(), any()) } returns Unit
            coEvery { sync(any(), any()) } returns ApiResult.Success(MessageSync(emptyList()))
            coEvery { acknowledgeOverSocket(any(), any()) } returns true
            coEvery { acknowledgeDelivered(any(), any()) } returns ApiResult.Success(1)
        }

        val vm = ChatViewModel(dialingRepo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The dial answers. Nothing arrived while the screen waited for the page it already has.
        connection.value = true
        frames.tryEmit(ChatEvent.SyncReady(seq = 40))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(true, vm.uiState.value.connected)
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 1) { dialingRepo.history("m1", any()) }
        // The screen never had a link to lose, so the greeting is not a gap and pays for no read.
        coVerify(exactly = 0) { dialingRepo.sync("m1", any()) }
    }

    @Test
    fun `a socket that was up and came back still reads what arrived between`() = runTest {
        val connection = MutableStateFlow(false)
        val frames = MutableSharedFlow<ChatEvent>(extraBufferCapacity = 16)
        val dialingRepo: ChatRepository = mockk {
            every { socket(any()) } returns merge(
                connection.map { if (it) ChatEvent.Connected else ChatEvent.Disconnected },
                frames,
            )
            coEvery { history("m1", any()) } returns
                ApiResult.Success(listOf(message("1", false, "привет", seq = 30)))
            // The room greets the reconnect at 40; the screen holds 30, so it asks from there.
            coEvery { sync("m1", 30) } returns
                ApiResult.Success(MessageSync(listOf(message("2", false, "пока", seq = 40))))
            coEvery { markRead("m1") } returns ApiResult.Success(Unit)
            coEvery { sendTyping(any(), any()) } returns Unit
            coEvery { acknowledgeOverSocket(any(), any()) } returns true
            coEvery { acknowledgeDelivered(any(), any()) } returns ApiResult.Success(1)
        }

        val vm = ChatViewModel(dialingRepo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        connection.value = true
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        frames.tryEmit(ChatEvent.SyncReady(seq = 40))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        coVerify(exactly = 1) { dialingRepo.history("m1", any()) }
        coVerify(exactly = 0) { dialingRepo.sync("m1", any()) }

        // A connection this screen really had, lost and won back: the page it never showed is
        // still only in the database.
        connection.value = false
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(false, vm.uiState.value.connected)

        connection.value = true
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        frames.tryEmit(ChatEvent.SyncReady(seq = 40))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(true, vm.uiState.value.connected)
        assertEquals(listOf("1", "2"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 1) { dialingRepo.history("m1", any()) }
        coVerify(exactly = 1) { dialingRepo.sync("m1", 30) }
    }

    @Test
    fun `a typing frame the socket cannot carry still sends the message`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping("m1", true) } returns Unit
        coEvery { repo.sendTyping("m1", false) } throws ClosedSendChannelException("WebSocket Session is closed")
        coEvery { repo.send("m1", "hey", any()) } returns ApiResult.Success(message("9", true, "hey"))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("hey")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 1) { repo.send("m1", "hey", any()) }
        assertEquals(listOf("9"), vm.uiState.value.messages.map { it.id })
        assertFalse(vm.uiState.value.sending)
    }

    @Test
    fun `a typing frame that fails on the first keystroke leaves the draft on screen`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping("m1", true) } throws ClosedSendChannelException("WebSocket Session is closed")
        coEvery { repo.sendTyping("m1", false) } returns Unit
        coEvery { repo.send("m1", "hey", any()) } returns ApiResult.Success(message("9", true, "hey"))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("hey")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals("hey", vm.uiState.value.draft)

        // The indicator is gone; the screen that carries it is not. A scope cancelled by the throw
        // would silently ignore this send, so the message itself is the proof of survival.
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 1) { repo.send("m1", "hey", any()) }
        assertEquals(listOf("9"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a send the server refuses names its own reason when the typing frame failed too`() = runTest {
        // The two failures travel together: the socket is down, so the hint throws, and the server
        // answers the HTTP send with its own refusal. Only the second one is worth showing, and
        // only if the first is allowed to pass without taking the request down with it.
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } throws ClosedSendChannelException("WebSocket Session is closed")
        coEvery { repo.send("m1", "too long", any()) } returns
            ApiResult.Error(422, "Сообщение слишком длинное — разбейте его на два.")

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("too long")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals("too long", vm.uiState.value.draft)
        assertEquals("Сообщение слишком длинное — разбейте его на два.", vm.uiState.value.sendError)
    }

    @Test
    fun `a retry after a typing frame the socket could not carry keeps the same name`() = runTest {
        val names = mutableListOf<String?>()
        var attempts = 0
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } throws ClosedSendChannelException("WebSocket Session is closed")
        coEvery { repo.send("m1", "again", captureNullable(names)) } coAnswers {
            attempts++
            if (attempts == 1) ApiResult.Error(-1, "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.")
            else ApiResult.Success(message("9", true, "again"))
        }

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.onDraftChange("again")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // A hint that could not fly is not a new message: the retry must reuse the name.
        assertEquals(2, names.size)
        assertEquals(1, names.distinct().size)
        assertTrue(names.first() != null)
        assertEquals(listOf("9"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a gap read that fails after reconnect names itself instead of staying silent`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
        coEvery { repo.sync("m1", 0) } returns
            ApiResult.Error(-1, "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.Disconnected)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The pill says the link is back, so the read that failed behind it has to say so too:
        // without a named failure the unseen messages are simply a thread that never happened.
        assertEquals(true, vm.uiState.value.connected)
        assertEquals(
            "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.",
            vm.uiState.value.historyError,
        )
    }

    @Test
    fun `a failed gap read leaves the open thread and the draft alone`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
        coEvery { repo.sync("m1", 0) } returns ApiResult.Error(-1, "Сервер недоступен.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        vm.onDraftChange("черновик")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        assertEquals("черновик", vm.uiState.value.draft)
    }

    @Test
    fun `retrying a thread that is already on screen does not blank it`() = runTest {
        coEvery { repo.history("m1", any()) } returnsMany listOf(
            ApiResult.Success(listOf(message("1", false, "привет"))),
            ApiResult.Error(-1, "Сервер недоступен."),
        )
        // The gap behind the notice is a catch-up of its own, and it failed the same way.
        coEvery { repo.sync("m1", 0) } returns ApiResult.Error(-1, "Сервер недоступен.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.retryHistory()

        // The notice sits over a thread the reader is looking at. Fetching its replacement must
        // not trade the bubbles for a skeleton on the way.
        assertFalse(vm.uiState.value.loading)
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a gap page that arrives after a failed read closes the notice`() = runTest {
        coEvery { repo.history("m1", any()) } returnsMany listOf(
            ApiResult.Success(listOf(message("1", false, "привет"))),
            ApiResult.Success(listOf(message("1", false, "привет"), message("2", false, "пока"))),
        )
        // The reconnect's catch-up is the read that failed here.
        coEvery { repo.sync("m1", 0) } returns ApiResult.Error(-1, "Сервер недоступен.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertTrue(vm.uiState.value.historyError != null)

        vm.retryHistory()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertNull(vm.uiState.value.historyError)
        assertEquals(listOf("1", "2"), vm.uiState.value.messages.map { it.id })
        assertEquals(false, vm.uiState.value.loading)
    }

    @Test
    fun `a message that flies in over the socket does not retire an unread gap page`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
        // The reconnect's catch-up is the read that failed here.
        coEvery { repo.sync("m1", 0) } returns ApiResult.Error(-1, "Сервер недоступен.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // One bubble arriving live says nothing about the rest of the page that did not
        // arrive: the notice stays until the read itself answers.
        events.tryEmit(ChatEvent.IncomingMessage(message("3", false, "там?")))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("1", "3"), vm.uiState.value.messages.map { it.id })
        assertTrue(vm.uiState.value.historyError != null)
    }

    @Test
    fun `a partner name the first read refused is re-read on the next connection`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { matchRepo.partner("m1") } returnsMany listOf(
            ApiResult.Error(-1, "Сервер недоступен."),
            ApiResult.Success(profile("Аня")),
        )

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertNull(vm.uiState.value.partnerName)

        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals("Аня", vm.uiState.value.partnerName)
    }

    @Test
    fun `a reconnect that names the header pays for it with one read`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { matchRepo.partner("m1") } returnsMany listOf(
            ApiResult.Error(-1, "Сервер недоступен."),
            ApiResult.Success(profile("Аня")),
        )

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 2) { matchRepo.partner("m1") }
        assertEquals("Аня", vm.uiState.value.partnerName)
    }

    @Test
    fun `a name the header already knows is not asked for again`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { matchRepo.partner("m1") } returns ApiResult.Success(profile("Аня"))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals("Аня", vm.uiState.value.partnerName)

        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 1) { matchRepo.partner("m1") }
    }

    @Test
    fun `a refused name read leaves the thread itself alone`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { matchRepo.partner("m1") } returns ApiResult.Error(-1, "Сервер недоступен.")

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        assertNull(vm.uiState.value.historyError)
        assertNull(vm.uiState.value.partnerName)
        assertFalse(vm.uiState.value.loading)
    }

    @Test
    fun `a name still missing after two refusals is asked for on the third connection`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { matchRepo.partner("m1") } returnsMany listOf(
            ApiResult.Error(-1, "Сервер недоступен."),
            ApiResult.Error(-1, "Сервер недоступен."),
            ApiResult.Success(profile("Аня")),
        )

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertNull(vm.uiState.value.partnerName)

        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals("Аня", vm.uiState.value.partnerName)
    }

    @Test
    fun `a thread the server refuses as gone is not offered a retry`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Error(404, "Пара не найдена. Обновите список.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Measured on the live stand (`s72_d11_block_pair.txt`, 03:17:13…03:17:16 UTC): once one
        // partner blocks, `ChatService._require_membership` answers 404 for every read of the pair
        // on both sides. A second read of the same match id pays for the same refusal, so the
        // screen cannot present this as a page that merely failed to arrive.
        assertTrue(vm.uiState.value.gone)
        assertEquals("Пара не найдена. Обновите список.", vm.uiState.value.historyError)
        assertFalse(vm.uiState.value.loading)
    }

    @Test
    fun `a thread a network failure could not answer is still worth a retry`() = runTest {
        coEvery { repo.history("m1", any()) } returns
            ApiResult.Error(-1, "Не получилось связаться с сервером. Попробуйте ещё раз.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Only a refusal that names the pair ends the thread: the transport codes the client
        // invents itself (-1, -2) and the session's 401 can answer differently next time.
        assertFalse(vm.uiState.value.gone)
        assertEquals("Не получилось связаться с сервером. Попробуйте ещё раз.", vm.uiState.value.historyError)
    }

    @Test
    fun `a gap read that finds the pair gone stops promising a retry`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("1", false, "привет")))
        coEvery { repo.sync("m1", 0) } returns ApiResult.Error(404, "Пара не найдена. Обновите список.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The bubbles the reader already has stay on screen; what ends is the promise that the
        // missing page can still be read.
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        assertTrue(vm.uiState.value.gone)
    }

    @Test
    fun `a page that arrives after a refusal leaves the thread open again`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Error(404, "Пара не найдена. Обновите список.")
        // The catch-up that follows is the pair answering for itself with a page.
        coEvery { repo.sync("m1", 0) } returns ApiResult.Success(MessageSync(listOf(message("1", false, "привет"))))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertTrue(vm.uiState.value.gone)

        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        events.tryEmit(ChatEvent.Disconnected)
        events.tryEmit(ChatEvent.SyncReady(seq = 0))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // A page that came through is the pair answering for itself: the end-of-thread state
        // cannot outlive the read that disproved it.
        assertEquals(listOf("1"), vm.uiState.value.messages.map { it.id })
        assertFalse(vm.uiState.value.gone)
        assertNull(vm.uiState.value.historyError)
    }

    @Test
    fun `a refusal of one send does not end a thread the screen is reading`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        coEvery { repo.send("m1", "привет", any()) } returns
            ApiResult.Error(404, "Пара не найдена. Обновите список.")

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.onDraftChange("привет")
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The read is what decides whether this screen is a conversation. A refused write keeps
        // the person's text where they typed it instead of hiding the field around it.
        assertFalse(vm.uiState.value.gone)
        assertEquals("привет", vm.uiState.value.draft)
        assertEquals("Пара не найдена. Обновите список.", vm.uiState.value.sendError)
    }

    @Test
    fun `a question the map carried opens in the composer and waits for the person`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        val carried = "Хочу спросить: Как вы решаете конфликты?"

        val vm = ChatViewModel(repo, matchRepo, safety, "m1", carried)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The map hands over a draft, not a message: sending it on the pair's behalf would put
        // words in a thread nobody typed, and a typing frame would announce a person who has not
        // touched the field yet.
        assertEquals(carried, vm.uiState.value.draft)
        coVerify(exactly = 0) { repo.send(any(), any(), any()) }
        coVerify(exactly = 0) { repo.sendTyping(any(), any()) }
    }

    @Test
    fun `a handover of nothing leaves an empty field rather than a blank line`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1", "   ")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // A route can only carry a string, so the empty case arrives as spaces. The send button is
        // held back by `draft.isNotBlank()`, and the placeholder text has to be what shows.
        assertEquals("", vm.uiState.value.draft)
    }

    @Test
    fun `what the map left in the field can be rewritten and sent as the person's own`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(emptyList())
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit
        val carried = "Хочу спросить: Как вы решаете конфликты?"
        val own = "Как ты решаешь конфликты?"
        coEvery { repo.send("m1", own, any()) } returns ApiResult.Success(message("9", true, own))

        val vm = ChatViewModel(repo, matchRepo, safety, "m1", carried)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.onDraftChange(own)
        vm.send()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The carried line is a starting point: editing it must produce one send of the edited
        // text, not a second message of the sentence the map wrote.
        coVerify(exactly = 1) { repo.send("m1", own, any()) }
        coVerify(exactly = 0) { repo.send("m1", carried, any()) }
        assertEquals("", vm.uiState.value.draft)
    }

    @Test
    fun `a line the person typed can be asked about`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())

        // The question names the row it is about, because the answer leaves nothing readable behind:
        // the screen has to be able to say which line it is about to erase.
        assertEquals("5", vm.uiState.value.recallConfirmation?.id)
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a line that is not the person's own is never offered for taking back`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("7", false, "я тоже")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())

        assertEquals(null, vm.uiState.value.recallConfirmation)
        // The server is the one that refuses somebody else's line; the screen only declines to ask a
        // question whose answer cannot be yes.
        coVerify(exactly = 0) { repo.recall(any(), any()) }
    }

    @Test
    fun `a card the pair's agreement wrote is not a sentence anybody can take back`() = runTest {
        val card = message("8", true, "Договорились: кино").copy(kind = MessageKinds.PLAN_AGREED)
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(card))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())

        // Own by sender, and still not the person's own words: erasing the journal page would rewrite
        // what the pair agreed to, which is another act on another screen.
        assertEquals(true, vm.uiState.value.messages.first().isOwn)
        assertEquals(null, vm.uiState.value.recallConfirmation)
        coVerify(exactly = 0) { repo.recall(any(), any()) }
    }

    @Test
    fun `the question can be set aside and the line stays exactly where it was`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())
        vm.cancelRecall()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(null, vm.uiState.value.recallConfirmation)
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
        coVerify(exactly = 0) { repo.recall(any(), any()) }
    }

    @Test
    fun `confirming takes the line off the screen without waiting for the frame`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.recall("m1", "5") } returns ApiResult.Success(Unit)
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())
        vm.confirmRecall()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        coVerify(exactly = 1) { repo.recall("m1", "5") }
        assertEquals(emptyList<String>(), vm.uiState.value.messages.map { it.id })
        assertEquals(null, vm.uiState.value.recallConfirmation)
        assertEquals(null, vm.uiState.value.recallError)
    }

    @Test
    fun `a refusal of the line leaves it on screen and says what happened`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.recall("m1", "5") } returns ApiResult.Error(404, "Эту строку уже нельзя забрать.")
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())
        vm.confirmRecall()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // The erasure did not happen, so the bubble that is still true must not be taken away with it.
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
        assertEquals("Эту строку уже нельзя забрать.", vm.uiState.value.recallError)

        vm.dismissRecallError()
        assertEquals(null, vm.uiState.value.recallError)
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `an erasure that arrives while the answer is still on its way removes one line, not two`() = runTest {
        var answered = false
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.recall("m1", "5") } coAnswers {
            // The frame lands first: the other device is already told, and this one's HTTP answer
            // arrives after it. Both paths end in the same removal, which has to be harmless.
            if (!answered) {
                events.tryEmit(ChatEvent.Recalled("5"))
                answered = true
            }
            delay(1)
            ApiResult.Success(Unit)
        }
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.askRecall(vm.uiState.value.messages.first())
        vm.confirmRecall()
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(emptyList<String>(), vm.uiState.value.messages.map { it.id })
    }

    @Test
    fun `a frame naming a row this screen does not hold changes nothing`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", true, "уходи")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        vm.onDraftChange("черновик")

        // A row of another pair, or one this device never read: the thread is not the place to guess
        // about it, and nothing the person wrote may be taken along with the unknown id.
        events.tryEmit(ChatEvent.Recalled("s-elsewhere"))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })
        assertEquals("черновик", vm.uiState.value.draft)
    }

    @Test
    fun `the partner's device loses the line the moment the frame arrives`() = runTest {
        coEvery { repo.history("m1", any()) } returns ApiResult.Success(listOf(message("5", false, "уходи")))
        coEvery { repo.markRead("m1") } returns ApiResult.Success(Unit)
        coEvery { repo.sendTyping(any(), any()) } returns Unit

        val vm = ChatViewModel(repo, matchRepo, safety, "m1")
        mainRule.testDispatcher.scheduler.advanceUntilIdle()
        assertEquals(listOf("5"), vm.uiState.value.messages.map { it.id })

        events.tryEmit(ChatEvent.Recalled("5"))
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Nothing is asked of this side of the thread: the words were erased, not replaced, so the
        // reader sees the line go and is told nothing about why.
        assertEquals(emptyList<String>(), vm.uiState.value.messages.map { it.id })
        assertEquals(null, vm.uiState.value.recallError)
        coVerify(exactly = 0) { repo.recall(any(), any()) }
    }
}
