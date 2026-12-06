package app.befos.data.offline

import app.befos.core.network.SessionTokens
import app.befos.core.network.StoredAuth
import java.io.File
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.builtins.serializer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * What the device keeps, and whose it is.
 *
 * The three properties every screen offline depends on, tested against the file system rather than
 * a mock of it: a snapshot comes back the way it went in, a snapshot belongs to exactly one
 * account, and a snapshot nobody can read is treated as nothing rather than as a wall.
 */
class OfflineStoreTest {

    private lateinit var root: File

    private val accountA = "11111111-1111-1111-1111-111111111111"
    private val accountB = "22222222-2222-2222-2222-222222222222"

    private class FakeTokens(@Volatile var userId: String?) : SessionTokens {
        override suspend fun current(): StoredAuth? =
            userId?.let { StoredAuth(accessToken = "a", refreshToken = "r", userId = it) }

        override suspend fun updateTokens(accessToken: String, refreshToken: String) = Unit

        override suspend fun clear() = Unit
    }

    @Before
    fun setUp() {
        root = File(
            System.getProperty("java.io.tmpdir"),
            "befos-store-test-" + System.nanoTime(),
        )
        root.mkdirs()
    }

    @After
    fun tearDown() {
        root.deleteRecursively()
    }

    @Test
    fun `a snapshot comes back the way it went in, with the moment it was written`() = runBlocking {
        val store = OfflineStore(root, FakeTokens(accountA))
        assertTrue(store.write("matches", listOf("Аня", "Боря"), ListSerializer(String.serializer())))

        val read = store.read("matches", ListSerializer(String.serializer()))

        assertEquals(listOf("Аня", "Боря"), read?.value)
        assertTrue("a snapshot with no age cannot be shown as fresh", (read?.savedAtEpochMs ?: 0) > 0)
    }

    @Test
    fun `one account's snapshot is invisible to the next account on the same phone`() = runBlocking {
        val tokens = FakeTokens(accountA)
        val store = OfflineStore(root, tokens)
        store.write("matches", listOf("только мои"), ListSerializer(String.serializer()))

        tokens.userId = accountB
        assertNull(
            "the next person to pick up this phone read the previous person's pairs",
            store.read("matches", ListSerializer(String.serializer())),
        )

        tokens.userId = accountA
        assertEquals(
            listOf("только мои"),
            store.read("matches", ListSerializer(String.serializer()))?.value,
        )
    }

    @Test
    fun `signing out takes the snapshots with it`() = runBlocking {
        val tokens = FakeTokens(accountA)
        val store = OfflineStore(root, tokens)
        store.write("chat/1", listOf("привет"), ListSerializer(String.serializer()))
        assertTrue(File(root, accountA).isDirectory)

        tokens.userId = null
        store.wipeRememberedAccount()

        assertEquals(
            "the previous account's conversation is still on a phone somebody else now holds",
            0,
            File(root, accountA).listFiles()?.size ?: 0,
        )
        assertNull(store.rememberedAccountId())
    }

    @Test
    fun `the refusal that arrives in a fresh process still takes the snapshots with it`() = runBlocking {
        val store = OfflineStore(root, FakeTokens(accountA))
        store.write("chat/1", listOf("привет"), ListSerializer(String.serializer()))
        assertTrue(File(root, accountA).isDirectory)

        // The process that wrote those files is gone. The next one is refused before it reads or
        // writes anything — by then `TokenStore` is already cleared, so nothing in memory can say
        // whose files those are, and answering «nobody» there is what left them on the phone.
        val restarted = OfflineStore(root, FakeTokens(null))
        restarted.wipeRememberedAccount()

        assertEquals(
            "the account that left is named by the directory itself, and its files stay",
            0,
            File(root, accountA).listFiles()?.size ?: 0,
        )
        assertNull(restarted.rememberedAccountId())
        assertFalse("the name the wipe read is not left behind for the next one", File(root, ".last-account").exists())
    }

    @Test
    fun `a snapshot nobody can read is a miss, not a wall`() = runBlocking {
        val tokens = FakeTokens(accountA)
        val store = OfflineStore(root, tokens)
        store.write("matches", listOf("страница"), ListSerializer(String.serializer()))
        val file = File(File(root, accountA), "matches")
        file.writeText("{ this is not the document you wrote }")

        assertNull(
            "a corrupt cache must fall back to the empty state, not refuse to open the screen",
            store.read("matches", ListSerializer(String.serializer())),
        )
        assertTrue("the unreadable file is not left behind to fail again", !file.exists())
    }

    @Test
    fun `a key that tries to leave the account's own directory is refused`() = runBlocking {
        val store = OfflineStore(root, FakeTokens(accountA))

        assertNull(store.read("../secrets", String.serializer()))
        assertNull(store.read("chat/../../etc/passwd", String.serializer()))
        assertTrue("the traversal wrote a file outside the account", root.listFiles()!!.size <= 1)
    }
}
