package app.befos.data.repository

import app.befos.core.network.ApiResult
import app.befos.core.network.SessionTokens
import app.befos.core.network.StoredAuth
import app.befos.core.network.createHttpClient
import app.befos.data.offline.OfflineStore
import app.befos.data.remote.ApiService
import io.ktor.client.HttpClient
import io.ktor.client.engine.mock.MockEngine
import io.ktor.client.engine.mock.respond
import io.ktor.http.ContentType
import io.ktor.http.HttpHeaders
import io.ktor.http.HttpStatusCode
import io.ktor.http.headersOf
import java.io.File
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * The cards a viewer is holding, and the restart that used to burn them.
 *
 * The deck hands a card out once — the server marks it seen at delivery — so a request that starts
 * over (which is what every process start sends) is answered with the *next* page and the cards in
 * hand are gone from the deck for good. Android takes the process back between sessions, so without
 * a memory of them each reopen spent a page: three restarts and «Анкеты закончились» was shown to
 * somebody who never answered a single card. This file pins the memory and the four rules it has to
 * hold: what the viewer was given comes back instead of a fresh page, an answered card leaves it, a
 * page walked into joins it rather than replacing it, and the moment it runs out the server is asked
 * again like any other page.
 *
 * "Restart" here is a new repository over the same store — the state that does not survive the
 * process is the ViewModel's, and the point of the file is that this one does.
 */
class HeldDeckReadTest {

    private lateinit var root: File
    private lateinit var tokens: FakeTokens
    private val clients = mutableListOf<HttpClient>()

    private val account = "11111111-1111-1111-1111-111111111111"

    private class FakeTokens(private val userId: String?) : SessionTokens {
        override suspend fun current(): StoredAuth? =
            userId?.let { StoredAuth(accessToken = "a", refreshToken = "r", userId = it) }

        override suspend fun updateTokens(accessToken: String, refreshToken: String) = Unit

        override suspend fun clear() = Unit
    }

    private data class Exchange(val method: String, val path: String, val cursor: String?)

    @Before
    fun setUp() {
        root = File(
            System.getProperty("java.io.tmpdir"),
            "befos-held-deck-test-" + System.nanoTime(),
        )
        root.mkdirs()
        tokens = FakeTokens(account)
    }

    @After
    fun tearDown() {
        clients.forEach { runCatching { it.close() } }
        clients.clear()
        root.deleteRecursively()
    }

    private fun page(vararg ids: String, nextCursor: String? = null, hasMore: Boolean = false) =
        """{"items":[${ids.joinToString(",") { card(it) }}],"next_cursor":${cursor(nextCursor)},"has_more":$hasMore}"""

    private fun card(id: String) =
        """{"user_id":"$id","name":"Человек $id","age":25,"city":"Москва"}"""

    private fun cursor(value: String?) = value?.let { "\"$it\"" } ?: "null"

    private val pageOne = page("a", "b", nextCursor = "r1", hasMore = true)
    private val pageTwo = page("c", nextCursor = "r2")
    private val pageFresh = page("d")

    /**
     * One repository, one server: the answers are handed out in the order they are given, and every
     * request is written down — a request the test did not expect is a failed assertion, not a
     * silent extra round trip.
     */
    private fun stand(
        store: OfflineStore,
        vararg answers: Pair<HttpStatusCode, String>,
    ): Pair<DiscoveryRepositoryImpl, MutableList<Exchange>> {
        val queue = ArrayDeque(answers.toList())
        val seen = mutableListOf<Exchange>()
        val client = createHttpClient(tokens, MockEngine { request ->
            seen += Exchange(request.method.value, request.url.encodedPath, request.url.parameters["cursor"])
            val (status, body) = queue.removeFirstOrNull()
                ?: throw IllegalStateException("the test did not expect this request: ${request.url}")
            respond(body, status, headersOf(HttpHeaders.ContentType, ContentType.Application.Json.toString()))
        })
        clients += client
        return DiscoveryRepositoryImpl(ApiService(client), store) to seen
    }

    private fun store() = OfflineStore(root, tokens)

    private val ok get() = HttpStatusCode.OK
    private val refused get() = HttpStatusCode.InternalServerError

    @Test
    fun `the page the viewer was handed comes back instead of the next one`() = runBlocking {
        val deck = store()
        val (first, seen) = stand(deck, ok to pageOne)

        val opened = first.feed(20, null)
        assertEquals(listOf("a", "b"), (opened as ApiResult.Success).data.cards.map { it.userId })
        assertFalse("the first page is the server's answer, not a memory of one", opened.fromCache)
        assertEquals(1, seen.size)

        // The process goes; the store does not. The next open must answer with the cards in hand —
        // the server would answer with page two and spend it, because a served card is never served
        // again, and the two cards nobody ever answered would be gone from the deck for good.
        val (again, seenAfter) = stand(deck)
        val resumed = again.feed(20, null)

        assertEquals("a reader who still holds cards must not ask for more", 0, seenAfter.size)
        val page = (resumed as ApiResult.Success).data
        assertTrue("the screen has to know these are the cards it already had", resumed.fromCache)
        assertEquals(listOf("a", "b"), page.cards.map { it.userId })
        assertEquals("r1", page.nextCursor)
        assertTrue("the word about what follows travels with the held cards", page.hasMore)
    }

    @Test
    fun `an answered card leaves the page the device holds`() = runBlocking {
        val deck = store()
        val (first, _) = stand(deck, ok to pageOne, ok to """{"liked":true,"match":false}""")
        first.feed(20, null)
        first.like("a")

        val (again, seenAfter) = stand(deck)
        val resumed = again.feed(20, null) as ApiResult.Success

        assertEquals(0, seenAfter.size)
        assertEquals(listOf("b"), resumed.data.cards.map { it.userId })
        assertTrue(resumed.fromCache)
    }

    @Test
    fun `when the held cards run out the server is asked again`() = runBlocking {
        val deck = store()
        val (first, _) = stand(
            deck,
            ok to pageOne,
            ok to """{"liked":true,"match":false}""",
            ok to """{"passed":true}""",
        )
        first.feed(20, null)
        first.like("a")
        first.pass("b")

        val (again, seenAfter) = stand(deck, ok to pageFresh)
        val resumed = again.feed(20, null) as ApiResult.Success

        // Nothing is owed any more, so the next open is an ordinary first page: the server decides
        // what the viewer has not been given, which is the only side entitled to decide that.
        assertEquals(1, seenAfter.size)
        assertEquals("a first page carries no cursor", 0, seenAfter[0].cursor?.length ?: 0)
        assertEquals(listOf("d"), resumed.data.cards.map { it.userId })
        assertFalse(resumed.fromCache)
    }

    @Test
    fun `the page walked into joins the held one instead of replacing it`() = runBlocking {
        val deck = store()
        val (first, _) = stand(deck, ok to pageOne, ok to pageTwo)
        first.feed(20, null)
        first.feed(20, "r1")

        val (again, seenAfter) = stand(deck)
        val resumed = again.feed(20, null) as ApiResult.Success

        assertEquals(0, seenAfter.size)
        assertEquals(listOf("a", "b", "c"), resumed.data.cards.map { it.userId })
        assertEquals("r2", resumed.data.nextCursor)
        assertFalse(resumed.data.hasMore)
    }

    @Test
    fun `a refusal the viewer can retry keeps the card in hand`() = runBlocking {
        val deck = store()
        val (first, _) = stand(deck, ok to pageOne, refused to """{"error":{"code":"internal","message":"boom"}}""")
        first.feed(20, null)
        first.like("a")

        val (again, seenAfter) = stand(deck)
        val resumed = again.feed(20, null) as ApiResult.Success

        // A dead radio is not an answer about the card: dropping it here would be the deck losing a
        // person to a flaky network, which is the very loss this file exists to prevent.
        assertEquals(0, seenAfter.size)
        assertEquals(listOf("a", "b"), resumed.data.cards.map { it.userId })
    }

    @Test
    fun `a person the server no longer has leaves the held page too`() = runBlocking {
        val deck = store()
        val (first, _) = stand(
            deck,
            ok to pageOne,
            HttpStatusCode.NotFound to """{"error":{"code":"not_found","message":"User not found."}}""",
        )
        first.feed(20, null)
        first.like("a")

        val (again, seenAfter) = stand(deck)
        val resumed = again.feed(20, null) as ApiResult.Success

        // The card has no meaning the server would accept any more: holding it would offer a person
        // who is gone on every open, and the refusal would never turn into anything else.
        assertEquals(0, seenAfter.size)
        assertEquals(listOf("b"), resumed.data.cards.map { it.userId })
    }

    @Test
    fun `a deck the server answered with nothing leaves nothing held`() = runBlocking {
        val deck = store()
        val (first, _) = stand(deck, ok to page())
        first.feed(20, null)

        val (again, seenAfter) = stand(deck, ok to pageFresh)
        val resumed = again.feed(20, null) as ApiResult.Success

        // An exhausted deck must not pretend to hold cards: with nothing owed, the next open goes to
        // the server, and that is the one path which can ever bring somebody new.
        assertEquals(1, seenAfter.size)
        assertEquals(listOf("d"), resumed.data.cards.map { it.userId })
    }
}
