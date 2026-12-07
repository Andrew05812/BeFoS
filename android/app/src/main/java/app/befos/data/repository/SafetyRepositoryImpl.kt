package app.befos.data.repository

import app.befos.core.network.ApiResult
import app.befos.core.network.map
import app.befos.data.mapper.toDomain
import app.befos.data.model.BlockedUsersDto
import app.befos.data.model.PushStateDto
import app.befos.data.remote.ApiService
import app.befos.domain.model.BlockedUser
import app.befos.domain.model.PushState
import app.befos.domain.repository.SafetyRepository

/**
 * The block list, and the wire it now arrives on.
 *
 * Stage 135 gave `GET /users/me/blocks` a page, because it was the one read with no ceiling at
 * all: every row the account had ever written, dressed against two more reads, in one body. What
 * this class does with that page is *not* to show it — both of its callers need the whole list
 * (the screen a person manages their blocks on, and the account's own export), and a management
 * list that stops at fifty without saying so is exactly the defect the page replaced.
 *
 * So the page is a property of the wire rather than of the answer: bounded requests, complete
 * result, no screen changed. A list that grows past what one person will ever block costs a
 * second round-trip rather than a second screen.
 */
class SafetyRepositoryImpl(private val api: ApiService) : SafetyRepository {

    override suspend fun block(userId: String): ApiResult<Unit> = api.block(userId)

    override suspend fun unblock(userId: String): ApiResult<List<BlockedUser>> =
        afterFirst(api.unblock(userId))

    override suspend fun blockedUsers(): ApiResult<List<BlockedUser>> =
        afterFirst(api.blockedUsers())

    /**
     * Everything behind the first page, or the refusal that stopped the walk.
     *
     * A page that does not arrive is an error rather than the rows collected so far: a screen
     * showing fifty of eighty blocks while claiming to show the account's blocks is a lie about
     * what the person did, and the person cannot see the difference from the rows alone.
     */
    private suspend fun afterFirst(first: ApiResult<BlockedUsersDto>): ApiResult<List<BlockedUser>> {
        val page = when (first) {
            is ApiResult.Success -> first.data
            is ApiResult.Error -> return first
        }
        val all = page.blocked.map { it.toDomain() }.toMutableList()
        var cursor = if (page.hasMore) page.nextCursor else null
        var hops = 0
        while (cursor != null) {
            // A guard against a server that keeps handing out links rather than a product limit:
            // an account that has blocked five thousand people still gets its five thousand.
            if (++hops > MAX_PAGES) {
                return ApiResult.Error(-2, "Список не поместился. Попробуйте позже.")
            }
            when (val next = api.blockedUsers(cursor)) {
                is ApiResult.Success -> {
                    all += next.data.blocked.map { it.toDomain() }
                    cursor = if (next.data.hasMore) next.data.nextCursor else null
                }
                is ApiResult.Error -> return next
            }
        }
        return ApiResult.Success(all)
    }

    override suspend fun report(userId: String, reason: String, details: String?): ApiResult<Unit> =
        api.report(userId, reason, details)

    override suspend fun setVisibility(hidden: Boolean): ApiResult<Unit> = api.setVisibility(hidden)

    override suspend fun deleteAccount(): ApiResult<Unit> = api.deleteAccount()

    override suspend fun pushState(): ApiResult<PushState> = api.pushState().map { it.toDomain() }

    override suspend fun setPush(enabled: Boolean): ApiResult<PushState> =
        api.setPush(enabled).map { it.toDomain() }

    private fun PushStateDto.toDomain() = PushState(
        available = available,
        state = state,
        provider = provider,
        consent = consent,
        consentAt = consentAt,
        reason = reason,
    )

    private companion object {
        /** A hundred pages of fifty is a guard, not a ceiling a person can reach by blocking. */
        const val MAX_PAGES = 100
    }
}
