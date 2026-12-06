package app.befos.data.repository

import app.befos.core.network.ApiResult
import app.befos.core.network.map
import app.befos.data.mapper.toDomain
import app.befos.data.offline.OfflineStore
import app.befos.data.remote.ApiService
import app.befos.domain.model.Compatibility
import app.befos.domain.model.MatchesPage
import app.befos.domain.model.PairProfile
import app.befos.domain.model.PublicProfile
import app.befos.domain.model.Recommendation
import app.befos.domain.model.Universe
import app.befos.domain.repository.MatchRepository

/**
 * The pair list, and the last page of it this device was actually shown.
 *
 * Only the newest page is remembered. The pairs behind the link are a *later* ask by definition —
 * a reader who never turned the page has not seen them, so there is nothing to show them offline —
 * and keeping a walking list would mean rewriting a growing document on every page turn for rows
 * nobody has read on this device yet.
 *
 * What is never remembered here is the deck's *next* card. A card is the server's answer about who
 * is eligible for *this* viewer right now, and inventing one from a file would put a person in
 * front of somebody the rules have since excluded — which is a decision only the server is
 * entitled to make. The page the server already handed over is a different thing and lives in
 * `HeldDeck`, beside the deck's own repository: there the device keeps the server's own answer
 * until the viewer has answered it, because the server marks a card served at delivery and would
 * spend the next page on every reopen. Offline no *new* card is ever read; the pairs a person
 * already has stay readable.
 */
class MatchRepositoryImpl(
    private val api: ApiService,
    private val offline: OfflineStore? = null,
) : MatchRepository {

    override suspend fun matches(cursor: String?): ApiResult<MatchesPage> {
        val page = api.getMatches(cursor).map {
            MatchesPage(
                matches = it.matches.map { card -> card.toDomain() },
                truncated = it.hasMore,
                nextCursor = it.nextCursor,
            )
        }
        if (cursor != null) return page
        when (page) {
            is ApiResult.Success -> offline?.write(KEY, page.data, MatchesPage.serializer())
            is ApiResult.Error ->
                // Only the radio's own silence earns a memory of the list. A 404 or a 401 is the
                // server having said something about *this* account, and a snapshot of its pairs
                // is not an argument against that.
                if (page.code == TRANSPORT_FAILURE) {
                    val held = offline?.read(KEY, MatchesPage.serializer())?.value
                    if (held != null) return ApiResult.Success(held, fromCache = true)
                }
        }
        return page
    }

    override suspend fun partner(matchId: String): ApiResult<PublicProfile> =
        api.getMatch(matchId).map { it.otherUser.toDomain() }

    override suspend fun compatibility(matchId: String): ApiResult<Compatibility> =
        api.getCompatibility(matchId).map { it.toDomain() }

    override suspend fun pairProfile(matchId: String): ApiResult<PairProfile> =
        api.getPairProfile(matchId).map { it.toDomain() }

    override suspend fun universe(matchId: String): ApiResult<Universe> =
        api.getUniverse(matchId).map { it.toDomain() }

    override suspend fun recommendations(matchId: String): ApiResult<List<Recommendation>> =
        api.getRecommendations(matchId).map { dto -> dto.recommendations.map { it.toDomain() } }

    override suspend fun selectRecommendation(matchId: String, activityId: Int): ApiResult<Unit> =
        api.selectRecommendation(matchId, activityId)

    override suspend fun declineRecommendation(matchId: String, activityId: Int): ApiResult<Unit> =
        api.declineRecommendation(matchId, activityId)

    override suspend fun restoreRecommendation(matchId: String, activityId: Int): ApiResult<Unit> =
        api.restoreRecommendation(matchId, activityId)

    override suspend fun proposeMeetingTime(matchId: String, activityId: Int, whenIso: String): ApiResult<Unit> =
        api.proposeMeetingTime(matchId, activityId, whenIso)

    override suspend fun acceptMeetingTime(matchId: String, activityId: Int, whenIso: String): ApiResult<Unit> =
        api.acceptMeetingTime(matchId, activityId, whenIso)

    override suspend fun dissolve(matchId: String): ApiResult<Unit> = api.dissolveMatch(matchId)
}

/** Where the newest page of the pair list is kept between runs. */
private const val KEY = "matches"

/** The transport's own word for a request that never reached anything. */
private const val TRANSPORT_FAILURE = -1
