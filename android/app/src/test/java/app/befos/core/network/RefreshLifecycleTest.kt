package app.befos.core.network

import io.ktor.client.engine.mock.MockEngine
import io.ktor.client.engine.mock.MockRequestHandleScope
import io.ktor.client.engine.mock.respond
import io.ktor.client.request.get
import io.ktor.http.ContentType
import io.ktor.http.HttpHeaders
import io.ktor.http.HttpStatusCode
import io.ktor.http.headersOf
import java.io.IOException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The session's refresh lifecycle under the conditions Stage 139 walked through on a real device:
 * an access token that expires while several screens are asking the API at once, a refresh whose
 * answer arrives after the person has already signed in as somebody else, and refresh failures
 * that say nothing about the session. Ktor's bearer provider runs the refresh lambda once per
 * request that met a 401 and serialises nothing between them (verified against the shipped
 * ktor-client-auth 3.0.1 classes), so every one of these cases is a race the client has to win
 * on its own. The mock's refresh endpoint always answers 200 — it does not replay the backend's
 * rotation — so the single-flight guarantee is pinned by counting calls: without the mutex, the
 * first test below would let four parallel 401s fire four refresh requests.
 */
class RefreshLifecycleTest {

    @Test
    fun `parallel 401s cause exactly one refresh and every request completes`() = runBlocking {
        val session = FakeSession().apply { login("expired-access", "alice") }
        val refreshArrived = CompletableDeferred<Unit>()
        var refreshCalls = 0
        val sent = mutableListOf<String?>()
        val client = createHttpClient(
            session,
            MockEngine { request ->
                val path = request.url.encodedPath
                if (path.endsWith("/auth/refresh")) {
                    refreshCalls++
                    // Hold the answer open so all four requests are inside the refresh path
                    // before the first pair exists — the shape of the real race.
                    refreshArrived.complete(Unit)
                    delay(150)
                    json("""{"access_token":"fresh-access","refresh_token":"fresh-refresh"}""")
                } else {
                    sent += request.headers[HttpHeaders.Authorization]
                    if (request.headers[HttpHeaders.Authorization] == "Bearer fresh-access") {
                        json("""{"ok":true}""")
                    } else {
                        json("""{"detail":"Token has expired."}""", HttpStatusCode.Unauthorized)
                    }
                }
            },
        )

        val results = coroutineScope {
            (1..4).map { async { client.get(ApiConfig.api("users/me")) } }.awaitAll()
        }

        refreshArrived.await()
        // One refresh for the session, not one per request: the rotation spends the stored
        // refresh token, so a second call would present a token the backend has already consumed
        // and answer 401 — which the old handler read as a dead session.
        assertEquals(1, refreshCalls)
        assertEquals(List(4) { HttpStatusCode.OK }, results.map { it.status })
        // Every retry went out with the pair the single refresh produced.
        assertEquals(listOf("Bearer fresh-access"), sent.filter { it != null && it != "Bearer expired-access" }.distinct())
        assertEquals(StoredAuth("fresh-access", "fresh-refresh", "alice"), session.current())
    }

    @Test
    fun `a refresh that outlives a sign-in to another account writes nothing`() = runBlocking {
        val session = FakeSession().apply { login("expired-access", "alice") }
        val refreshArrived = CompletableDeferred<Unit>()
        val client = createHttpClient(
            session,
            MockEngine { request ->
                if (request.url.encodedPath.endsWith("/auth/refresh")) {
                    refreshArrived.complete(Unit)
                    delay(150)
                    json("""{"access_token":"fresh-alice","refresh_token":"fresh-alice-refresh"}""")
                } else {
                    json("""{"detail":"Token has expired."}""", HttpStatusCode.Unauthorized)
                }
            },
        )

        val pending = async { client.get(ApiConfig.api("users/me")) }
        refreshArrived.await()
        // The person signs out and in as somebody else while the old session's refresh is in
        // flight. The late answer belongs to a session that no longer exists.
        session.clear()
        session.login("token-bob", "bob")

        val response = pending.await()

        // The original request is allowed to fail; what is not allowed is the old session's pair
        // landing on the new account's tokens, or the new session being signed out.
        assertEquals(HttpStatusCode.Unauthorized, response.status)
        assertEquals(StoredAuth("token-bob", "refresh-token-bob", "bob"), session.current())
    }

    @Test
    fun `a rejected refresh cannot clear a session that already moved on`() = runBlocking {
        val session = FakeSession().apply { login("expired-access", "alice") }
        val refreshArrived = CompletableDeferred<Unit>()
        val client = createHttpClient(
            session,
            MockEngine { request ->
                if (request.url.encodedPath.endsWith("/auth/refresh")) {
                    refreshArrived.complete(Unit)
                    delay(150)
                    json("""{"detail":"Refresh token has been revoked."}""", HttpStatusCode.Unauthorized)
                } else {
                    json("""{"detail":"Token has expired."}""", HttpStatusCode.Unauthorized)
                }
            },
        )

        val pending = async { client.get(ApiConfig.api("users/me")) }
        refreshArrived.await()
        session.clear()
        session.login("token-bob", "bob")

        val response = pending.await()

        // The 401 is about alice's spent token. Clearing on it would erase bob's fresh session —
        // the exact cross-account kill the guard exists for.
        assertEquals(HttpStatusCode.Unauthorized, response.status)
        assertEquals(StoredAuth("token-bob", "refresh-token-bob", "bob"), session.current())
    }

    @Test
    fun `a refresh the backend could not answer leaves the session untouched`() = runBlocking {
        val session = FakeSession().apply { login("expired-access", "alice") }
        val client = createHttpClient(
            session,
            MockEngine { request ->
                if (request.url.encodedPath.endsWith("/auth/refresh")) {
                    json("""{"detail":"Internal Server Error"}""", HttpStatusCode.InternalServerError)
                } else {
                    json("""{"detail":"Token has expired."}""", HttpStatusCode.Unauthorized)
                }
            },
        )

        val response = client.get(ApiConfig.api("users/me"))

        // A 5xx from the refresh says nothing about the session: the request may fail, but the
        // stored pair has to survive so the next attempt can try again.
        assertEquals(HttpStatusCode.Unauthorized, response.status)
        assertEquals(StoredAuth("expired-access", "refresh-expired-access", "alice"), session.current())
    }

    @Test
    fun `a network failure during refresh leaves the session untouched`() = runBlocking {
        val session = FakeSession().apply { login("expired-access", "alice") }
        val client = createHttpClient(
            session,
            MockEngine { request ->
                if (request.url.encodedPath.endsWith("/auth/refresh")) {
                    throw IOException("connection reset")
                } else {
                    json("""{"detail":"Token has expired."}""", HttpStatusCode.Unauthorized)
                }
            },
        )

        val response = client.get(ApiConfig.api("users/me"))

        assertEquals(HttpStatusCode.Unauthorized, response.status)
        assertEquals(StoredAuth("expired-access", "refresh-expired-access", "alice"), session.current())
    }

    private fun MockRequestHandleScope.json(
        body: String,
        status: HttpStatusCode = HttpStatusCode.OK,
    ) = respond(body, status, headersOf(HttpHeaders.ContentType, ContentType.Application.Json.toString()))

    private class FakeSession : SessionTokens {
        private var auth: StoredAuth? = null

        override suspend fun current(): StoredAuth? = auth

        override suspend fun updateTokens(accessToken: String, refreshToken: String) {
            auth = StoredAuth(accessToken, refreshToken, auth?.userId ?: "unknown")
        }

        override suspend fun clear() {
            auth = null
        }

        fun login(accessToken: String, userId: String) {
            auth = StoredAuth(accessToken, "refresh-$accessToken", userId)
        }
    }
}