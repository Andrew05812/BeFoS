package app.befos.data.repository

import app.befos.core.network.ApiResult
import app.befos.core.network.isGone
import app.befos.core.network.map
import app.befos.data.mapper.toDomain
import app.befos.data.model.DiscoveryEmptyDto
import app.befos.data.model.MyLikesDto
import app.befos.data.model.PassedUsersDto
import app.befos.data.offline.HeldDeck
import app.befos.data.offline.OfflineStore
import app.befos.data.remote.ApiService
import app.befos.domain.model.DiscoveryEmpty
import app.befos.domain.model.DiscoveryPage
import app.befos.domain.model.LikeOutcome
import app.befos.domain.model.LikedMePage
import app.befos.domain.model.OutgoingLikesPage
import app.befos.domain.model.PassedPage
import app.befos.domain.repository.DiscoveryRepository

class DiscoveryRepositoryImpl(
    private val api: ApiService,
    // The held page is an optimisation of the read, not a second source of truth: with the store
    // gone the repository behaves exactly as it did before it existed, asking the server every time.
    private val offline: OfflineStore? = null,
) : DiscoveryRepository {

    override suspend fun feed(limit: Int, cursor: String?): ApiResult<DiscoveryPage> {
        // A reader who still holds cards is not asking for more pages, she is coming back to the one
        // she never finished. Answering that request from the server would hand her the *next* page —
        // `deck_claim` marks a card seen at delivery, so nothing she was given can be given again —
        // and the cards in hand would be gone from the deck for good while she never answered them.
        // This is what a restart asks for: the page already in hand, its own cursor, its own word
        // about what follows. It is the server's answer, delayed; no card here is one this device
        // made up, and the first page nobody holds still comes from the network like any other.
        if (cursor == null) {
            val held = readHeld()
            if (held != null && held.cards.isNotEmpty()) {
                return ApiResult.Success(
                    DiscoveryPage(
                        cards = held.cards,
                        nextCursor = held.nextCursor,
                        hasMore = held.hasMore,
                    ),
                    fromCache = true,
                )
            }
        }
        val page = api.discover(limit, cursor).map { dto ->
            DiscoveryPage(
                cards = dto.items.map { it.toDomain() },
                nextCursor = dto.nextCursor,
                hasMore = dto.hasMore,
                empty = dto.empty?.toDomain(),
            )
        }
        if (page is ApiResult.Success) {
            if (cursor == null) writeHeld(HeldDeck(page.data.cards, page.data.nextCursor, page.data.hasMore))
            else joinHeld(page.data)
        }
        return page
    }

    override suspend fun likedMe(cursor: String?): ApiResult<LikedMePage> =
        api.likedMe(cursor).map { page ->
            LikedMePage(
                likes = page.likes.map { it.toDomain() },
                truncated = page.hasMore,
                nextCursor = page.nextCursor,
            )
        }

    override suspend fun like(userId: String): ApiResult<LikeOutcome> {
        val result = api.like(userId).map { LikeOutcome(it.match, it.matchId, it.compatibility) }
        leaveHeld(userId, result)
        return result
    }

    override suspend fun pass(userId: String): ApiResult<Unit> {
        val result = api.pass(userId).map { Unit }
        leaveHeld(userId, result)
        return result
    }

    override suspend fun passed(cursor: String?): ApiResult<PassedPage> =
        api.passedUsers(cursor).map { it.toPage() }

    /**
     * The list the screen paints, built from the server's rows rather than from the deck left in
     * memory: a released person is gone from this page because the write said so, and comes back to
     * the deck through its own next refill.
     */
    override suspend fun unpass(userId: String): ApiResult<PassedPage> =
        api.unpass(userId).map { it.toPage() }

    private fun PassedUsersDto.toPage() = PassedPage(
        passed = passed.map { it.toDomain() },
        truncated = hasMore,
        nextCursor = nextCursor,
    )

    /**
     * The account's own taps, and the list that stands after one of them is taken back. Both answers
     * are built the same way: rows the server holds, never the rows this screen happened to remember.
     *
     * The withdrawal answers with the newest page and its own link, so a screen that is standing three
     * pages deep keeps its place by the cursor it already holds rather than by being handed back the
     * first fifty rows it has moved past.
     */
    override suspend fun liked(cursor: String?): ApiResult<OutgoingLikesPage> =
        api.likedUsers(cursor).map { it.toPage() }

    override suspend fun unlike(userId: String): ApiResult<OutgoingLikesPage> =
        api.unlike(userId).map { it.toPage() }

    private fun MyLikesDto.toPage() = OutgoingLikesPage(
        likes = likes.map { it.toDomain() },
        truncated = hasMore,
        nextCursor = nextCursor,
    )

    private fun DiscoveryEmptyDto.toDomain() = DiscoveryEmpty(
        reason = reason,
        audience = audience,
        nearby = nearby,
        someonePreparingHere = someonePreparingHere,
        canWidenFilters = canWidenFilters,
        waitlistJoined = waitlistJoined,
        waitlistCity = waitlistCity,
    )

    // --- the page this device holds ---------------------------------------

    private suspend fun readHeld(): HeldDeck? = offline?.read(KEY, HeldDeck.serializer())?.value

    private suspend fun writeHeld(held: HeldDeck) {
        if (held.cards.isEmpty()) {
            // Nothing owed means nothing to hold: the file would only be a promise the next open
            // could not keep, and its absence is what sends the next read to the server.
            offline?.remove(KEY)
            return
        }
        offline?.write(KEY, held, HeldDeck.serializer())
    }

    /** Fold the page the reader walked into the one already held, in the order she saw them. */
    private suspend fun joinHeld(page: DiscoveryPage) {
        val held = readHeld()
        val known = held?.cards?.map { it.userId }?.toSet().orEmpty()
        writeHeld(
            HeldDeck(
                cards = (held?.cards.orEmpty()) + page.cards.filterNot { it.userId in known },
                nextCursor = page.nextCursor,
                hasMore = page.hasMore,
            )
        )
    }

    /**
     * Take an answered card out of the held page — and a card the server says nobody can answer.
     *
     * Two exits and no others. The answer landed, so the card has done its work, or the person is
     * gone ([isGone]: deleted, hidden or blocked between the delivery and this tap — the same
     * refusal the deck's own `AnsweredUsers` signal handles while the process is alive). A refusal
     * the viewer can retry — a dead radio, a 500 — leaves the card exactly where it is, because the
     * next attempt is still about this card, and a card dropped over a flaky network is a card the
     * deck would silently lose.
     */
    private suspend fun leaveHeld(userId: String, result: ApiResult<*>) {
        if (result !is ApiResult.Success && !result.isGone) return
        val held = readHeld() ?: return
        if (held.cards.none { it.userId == userId }) return
        writeHeld(held.copy(cards = held.cards.filterNot { it.userId == userId }))
    }
}

/** Where the cards this account holds — handed over, not yet answered — are kept between runs. */
private const val KEY = "held-deck"
