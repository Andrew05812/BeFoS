package app.befos.data.offline

import java.io.File
import java.util.UUID
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.KSerializer
import kotlinx.serialization.Serializable
import kotlinx.serialization.SerializationStrategy
import kotlinx.serialization.json.Json
import app.befos.core.network.SessionTokens

/**
 * What a snapshot carries besides the snapshot: when the server last answered with it.
 *
 * The timestamp is the whole difference between a screen that is showing the truth and a screen
 * that is showing what the truth was. Without it, an offline read and a live read are
 * indistinguishable to the app, and a cache that cannot say its own age ends up being presented as
 * current — which is the one thing an offline-first app must never do to a person.
 */
@Serializable
data class Cached<T>(val savedAtEpochMs: Long, val value: T)

/**
 * Durable per-account snapshots, one JSON file each, under the app's private files directory.
 *
 * Why files and not Room, and not the preferences DataStore this app already holds:
 *
 * * **Not Room.** It would be the right answer for an unbounded, queried table — a message
 *   history a person scrolls through. It is the wrong answer here: every snapshot is read whole
 *   and written whole, there is never a predicate over a row, and the cost of adding it is a
 *   code-generation plugin, a schema export and a migration track for a store that holds four or
 *   five documents. The stage's own rule is a minimal justified change, and the message history's
 *   own source of truth is the server's `seq` cursor, not a local table that would need
 *   reconciling with it.
 * * **Not the preferences DataStore.** Preferences are a flat key→primitive map written back as
 *   one file on every change; a chat snapshot is a document, and rewriting every preference the
 *   account holds because one message arrived is a write amplification the file was never shaped
 *   for. It also has no natural home for *several* documents that change independently.
 *
 * What this buys instead: one file per document, an atomic replace per write (a crash leaves the
 * old snapshot, never a half one), and a directory per account so that isolation is a path rather
 * than a rule somebody has to remember to apply.
 *
 * Every failure mode is a miss, never a crash: a snapshot that will not parse is deleted and read
 * as absent, because a corrupt cache must not be able to keep a person out of their own app.
 */
class OfflineStore(
    private val root: File,
    private val session: SessionTokens,
    private val json: Json = Json {
        ignoreUnknownKeys = true
        explicitNulls = false
        encodeDefaults = true
        coerceInputValues = true
        isLenient = true
    },
) {
    private val mutex = Mutex()

    /**
     * The account whose snapshots are live, remembered across a sign-out.
     *
     * `TokenStore.clear()` runs before anything can ask who was signed in — it has to, because a
     * token that outlives the sign-out is the bug the clear exists to prevent. So by the time the
     * sign-out is observed, the answer to "whose files are these?" is already gone, and a store that
     * only ever asked the token would leave the previous person's snapshots sitting in the app for
     * the next account to read. This is the one piece of state that outlives the token, and it is
     * an id — never a name, a mail address or anything that describes a person.
     */
    private var lastAccountId: String? = null

    /**
     * The same id, kept in the directory itself so it outlives the process that first wrote it.
     *
     * The account above only becomes known once *this* process has touched a snapshot, and a session
     * can be refused before it touches one: the app opens on the screen it was killed on, that screen
     * is the first thing to ask the server, the refresh comes back refused — and by then nothing in
     * memory says whose files those are, so the wipe would silently clean nothing and the previous
     * person's cards and conversations would sit on the phone that a different person now holds. The
     * marker is that answer across a process death: an id, in the store's own directory, read by the
     * wipe it exists for and deleted with it. It is written once per account per process and, like
     * everything else here, is an id — never a name, a mail address or anything that describes one.
     */
    private var lastMarkerAccount: String? = null

    suspend fun <T> read(key: String, deserializer: KSerializer<T>): Cached<T>? =
        withContext(Dispatchers.IO) {
            val file = fileFor(key) ?: return@withContext null
            mutex.withLock {
                if (!file.exists()) return@withLock null
                val text = try {
                    file.readText(Charsets.UTF_8)
                } catch (_: Exception) {
                    // Unreadable is the same as absent: the screen falls back to its empty state
                    // and the next successful read replaces whatever this was.
                    file.delete()
                    return@withLock null
                }
                try {
                    json.decodeFromString(Cached.serializer(deserializer), text)
                } catch (_: Exception) {
                    // A snapshot from a build that wrote a shape this one does not know, or a file
                    // the system cut in half. Deleting it is what stops the same refusal from
                    // repeating on every open until somebody clears the app's data by hand.
                    file.delete()
                    null
                }
            }
        }

    suspend fun <T> write(key: String, value: T, serializer: KSerializer<T>): Boolean =
        withContext(Dispatchers.IO) {
            val file = fileFor(key) ?: return@withContext false
            val payload = Cached(System.currentTimeMillis(), value)
            val text = try {
                json.encodeToString(Cached.serializer(serializer), payload)
            } catch (_: Exception) {
                return@withContext false
            }
            mutex.withLock {
                runCatching {
                    val staging = File(file.parentFile, file.name + ".tmp")
                    staging.writeText(text, Charsets.UTF_8)
                    if (!staging.renameTo(file)) {
                        // The only remaining way the rename fails on the same volume is a target
                        // that cannot be replaced; writing through is the fallback, and the staging
                        // file is gone either way so it never becomes a second copy to reconcile.
                        file.writeText(text, Charsets.UTF_8)
                        staging.delete()
                    }
                }.isSuccess
            }
        }

    suspend fun remove(key: String) = withContext(Dispatchers.IO) {
        val file = fileFor(key) ?: return@withContext
        mutex.withLock { runCatching { file.delete() } }
    }

    /**
     * Delete every snapshot of the account that was signed in, whether or not a token still names
     * them. Called on sign-out and on the session being refused — the two moments a different
     * person can end up holding this device.
     *
     * Whose they are is asked of this process first and of the directory second: a refusal that
     * arrives before this process read or wrote anything knows nothing in memory, and answering
     * «nobody» there is what used to leave the files behind. A directory the marker does not name is
     * never touched — another account's snapshots on the same phone are not this sign-out's to take.
     */
    suspend fun wipeRememberedAccount() = withContext(Dispatchers.IO) {
        val id = lastAccountId ?: readMarker()
        mutex.withLock {
            if (id != null) runCatching { File(root, id).deleteRecursively() }
            runCatching { markerFile.delete() }
        }
        lastAccountId = null
        lastMarkerAccount = null
    }

    /** The account the directory itself remembers, read as an id and refused if it is not one. */
    private fun readMarker(): String? = runCatching {
        markerFile.takeIf { it.isFile }?.readText(Charsets.UTF_8)?.trim()
    }.getOrNull()?.takeIf { UUID_PATTERN.matches(it) }

    private val markerFile: File get() = File(root, MARKER)

    /** For tests and diagnostics: which account's directory is live right now. */
    fun rememberedAccountId(): String? = lastAccountId

    private suspend fun fileFor(key: String): File? {
        if (!KEY.matches(key) || key.contains("..")) return null
        val id = session.current()?.userId
        // The id becomes a path segment, so it is checked as one. It comes from this app's own
        // storage, but "we wrote it" is not a reason to let a value pick a directory outside the root.
        val account = id?.takeIf { UUID_PATTERN.matches(it) } ?: return null
        lastAccountId = account
        if (lastMarkerAccount != account) {
            runCatching { markerFile.writeText(account, Charsets.UTF_8) }
            lastMarkerAccount = account
        }
        val directory = File(root, account)
        if (!directory.isDirectory && !directory.mkdirs()) return null
        return File(directory, key)
    }

    companion object {
        private val KEY = Regex("^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")
        private val UUID_PATTERN =
            Regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

        /** Which account's directory sits here, for the wipe that can arrive after this process ends. */
        private const val MARKER = ".last-account"

        fun defaultRoot(context: android.content.Context): File =
            File(context.applicationContext.filesDir, "befos-offline")
    }
}
