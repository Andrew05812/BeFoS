package app.befos.presentation.referrals

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import app.befos.core.network.ApiResult
import app.befos.core.network.BROKEN_PAGE_LINK_CODE
import app.befos.domain.model.Invite
import app.befos.domain.repository.ReferralRepository
import app.befos.presentation.common.PageWalk
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class ReferralsUiState(
    val loading: Boolean = true,
    val invites: List<Invite> = emptyList(),
    val acceptedTotal: Int = 0,
    val busy: Boolean = false,
    val error: String? = null,
    val notice: String? = null,
    /** The invitation whose «Отозвать» was tapped, waiting for the second tap. */
    val confirmRevokeId: String? = null,
    /** The server stopped at its page and said more doors stand behind what this screen holds. */
    val truncated: Boolean = false,
    /** The link the last answer handed out; null means the walk is over. */
    val nextCursor: String? = null,
    /** How many pages the reader has turned, counting the first one. */
    val pages: Int = 0,
    /** The next page is on the wire; the doors already listed stay listed. */
    val loadingMore: Boolean = false,
    /** A page behind the first failed — kept apart from [error], which would blank the screen. */
    val moreError: String? = null,
    /** The machine code behind [moreError]: a refused link is dropped, a failed page asked again. */
    val moreErrorCode: String = "",
) {
    val active: Invite? get() = invites.firstOrNull { it.isActive }
    val history: List<Invite> get() = invites.filterNot { it.isActive }

    /**
     * More doors exist, nothing is already asking for them, and the walk was not stopped by a
     * refusal — the same gate every paged list in the app closes on, because a list whose database
     * is down asks for its own second page over and over until somebody notices the spinner.
     */
    val canLoadMore: Boolean
        get() = nextCursor != null &&
            !loadingMore && !loading && !busy && error == null && moreError == null

    /** The same five facts every paged list hands the shared tail resolver. */
    fun walk(): PageWalk = PageWalk(
        loadingMore = loadingMore,
        moreError = moreError,
        moreErrorCode = moreErrorCode,
        truncated = truncated,
        nextCursor = nextCursor,
        pages = pages,
    )
}

/**
 * The account's own door and what became of it.
 *
 * The screen never invents a status: every read replaces the list with the server's rows, because a
 * link's life (active, spent, revoked, expired) is decided by clocks and by other people, and a card
 * that kept saying «действует» after somebody used it would be the product lying about a fact it
 * can see. The same is why a create reloads instead of appending: the server may have handed back the
 * door that was already open.
 */
class ReferralViewModel(private val referralRepository: ReferralRepository) : ViewModel() {

    private val _uiState = MutableStateFlow(ReferralsUiState())
    val uiState: StateFlow<ReferralsUiState> = _uiState.asStateFlow()

    init {
        load()
    }

    fun load() {
        _uiState.update { it.copy(loading = it.invites.isEmpty(), error = null) }
        viewModelScope.launch {
            when (val result = referralRepository.invites()) {
                is ApiResult.Success -> _uiState.update {
                    it.copy(
                        loading = false,
                        invites = result.data.invites,
                        acceptedTotal = result.data.acceptedTotal,
                        error = null,
                        truncated = result.data.hasMore,
                        nextCursor = result.data.nextCursor,
                        pages = 1,
                        loadingMore = false,
                        moreError = null,
                        moreErrorCode = "",
                    )
                }
                is ApiResult.Error -> _uiState.update {
                    it.copy(
                        loading = false,
                        error = result.message,
                        // A reload that failed takes the frontier with the page it could not
                        // re-read: a cursor left from an earlier walk would be a key into a list
                        // this screen has just stopped being able to describe.
                        nextCursor = null,
                        loadingMore = false,
                        moreError = null,
                        moreErrorCode = "",
                    )
                }
            }
        }
    }

    /**
     * Turn the page. The doors already on screen stay there while the next page is on the wire, and
     * a page that does not come leaves them — one failed read of the older half does not unmake the
     * list the reader is holding, and the notice that follows is what says which part is missing.
     *
     * One request at a time: [ReferralsUiState.canLoadMore] is false while a page is out, so a
     * reader who reaches the end twice before the first answer lands gets one ask, not two.
     */
    fun loadMore() {
        val state = _uiState.value
        val cursor = state.nextCursor ?: return
        // Not `canLoadMore`: that gate also closes the automatic walk after a refusal, and here a
        // person is standing in front of a notice with «Повторить» in their hand.
        if (state.busy || state.loadingMore || state.loading || state.error != null) return
        _uiState.update { it.copy(loadingMore = true, moreError = null, moreErrorCode = "") }
        viewModelScope.launch {
            when (val result = referralRepository.invitesPage(cursor)) {
                is ApiResult.Success -> _uiState.update { current ->
                    val held = current.invites.mapTo(HashSet()) { it.id }
                    // A door the server names twice enters the list once: a revoke answered by a
                    // full re-read between two pages would otherwise put the same row in twice.
                    current.copy(
                        invites = current.invites + result.data.invites.filter { it.id !in held },
                        acceptedTotal = result.data.acceptedTotal,
                        truncated = result.data.hasMore,
                        nextCursor = result.data.nextCursor,
                        pages = current.pages + 1,
                        loadingMore = false,
                        moreError = null,
                        moreErrorCode = "",
                    )
                }
                is ApiResult.Error -> _uiState.update {
                    it.copy(
                        loadingMore = false,
                        moreError = result.message,
                        moreErrorCode = result.errorCode,
                    )
                }
            }
        }
    }

    /**
     * The verb on the notice under a failed page: ask again with the same key, unless the server
     * refused the key itself — then the only honest ask left is the newest page, because the
     * frontier that link names is not one this server will open any more.
     */
    fun retryMore() {
        if (_uiState.value.moreErrorCode == BROKEN_PAGE_LINK_CODE) load() else loadMore()
    }

    fun createInvite() {
        if (_uiState.value.busy) return
        _uiState.update { it.copy(busy = true, error = null) }
        viewModelScope.launch {
            when (val result = referralRepository.createInvite()) {
                is ApiResult.Success -> {
                    _uiState.update { state ->
                        val withoutIt = state.invites.filterNot { it.id == result.data.id }
                        state.copy(
                            busy = false,
                            invites = listOf(result.data) + withoutIt,
                            notice = "Ссылка готова — её можно передать одному человеку.",
                            error = null,
                        )
                    }
                    load()
                }
                is ApiResult.Error -> _uiState.update {
                    it.copy(busy = false, error = result.message)
                }
            }
        }
    }

    fun askRevoke(invitationId: String) =
        _uiState.update { it.copy(confirmRevokeId = invitationId) }

    fun cancelRevoke() = _uiState.update { it.copy(confirmRevokeId = null) }

    fun revoke() {
        val invitationId = _uiState.value.confirmRevokeId ?: return
        if (_uiState.value.busy) return
        _uiState.update { it.copy(busy = true, error = null) }
        viewModelScope.launch {
            when (val result = referralRepository.revokeInvite(invitationId)) {
                is ApiResult.Success -> {
                    _uiState.update {
                        it.copy(
                            busy = false,
                            confirmRevokeId = null,
                            notice = "Ссылка отозвана — открыть её больше нельзя.",
                        )
                    }
                    load()
                }
                is ApiResult.Error -> _uiState.update {
                    it.copy(busy = false, confirmRevokeId = null, error = result.message)
                }
            }
        }
    }

    fun clearNotice() = _uiState.update { it.copy(notice = null) }

    /** The words a share sheet carries: the link and what it is for, and no name of anybody. */
    fun shareText(invite: Invite): String =
        "Я в BeFoS — знакомства по совместимости. Вот моя личная ссылка: ${invite.url}"
}
