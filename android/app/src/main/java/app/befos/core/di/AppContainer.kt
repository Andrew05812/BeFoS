package app.befos.core.di

import android.content.Context
import app.befos.core.network.NetworkMonitor
import app.befos.core.network.TokenStore
import app.befos.core.network.createHttpClient
import app.befos.data.offline.ApiOutboxExecutor
import app.befos.data.offline.OfflineStore
import app.befos.data.offline.Outbox
import app.befos.data.remote.ApiService
import app.befos.data.repository.AuthRepositoryImpl
import app.befos.data.repository.ChatRepositoryImpl
import app.befos.data.repository.DiscoveryRepositoryImpl
import app.befos.data.repository.MatchRepositoryImpl
import app.befos.data.repository.ModerationRepositoryImpl
import app.befos.data.repository.PlanRepositoryImpl
import app.befos.data.repository.ProfileRepositoryImpl
import app.befos.data.repository.ReferralRepositoryImpl
import app.befos.data.repository.SafetyRepositoryImpl
import app.befos.data.repository.TestRepositoryImpl
import app.befos.domain.repository.AuthRepository
import app.befos.domain.repository.ChatRepository
import app.befos.domain.repository.DiscoveryRepository
import app.befos.domain.repository.MatchRepository
import app.befos.domain.repository.ModerationRepository
import app.befos.domain.repository.PlanRepository
import app.befos.domain.repository.ProfileRepository
import app.befos.domain.repository.ReferralRepository
import app.befos.domain.repository.SafetyRepository
import app.befos.domain.repository.TestRepository
import app.befos.domain.safety.AnsweredUsers
import io.ktor.client.HttpClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch

class AppContainer(context: Context) {
    private val appContext: Context = context.applicationContext

    val appScope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    val tokenStore: TokenStore = TokenStore(appContext)

    /**
     * Whether anything can leave this device right now, for the whole process.
     *
     * One monitor rather than one per screen: the link is a fact about the phone, and a screen
     * that learned about it late would be the one screen still promising an answer the radio
     * cannot give. Started here, because it is the signal the queue waits on.
     */
    val networkMonitor: NetworkMonitor by lazy { NetworkMonitor(appContext).also { it.start() } }

    /**
     * The account's own last-known snapshots: matches, profile, conversations, and the queue of
     * things the person did that the server has not taken yet.
     */
    val offlineStore: OfflineStore by lazy {
        OfflineStore(OfflineStore.defaultRoot(appContext), tokenStore)
    }

    /**
     * Durable offline actions, drained whenever there is a network to drain them on.
     *
     * The subscription is the whole recovery story: an operation queued in a lift is sent when the
     * lift doors open, an operation queued with the app closed is sent when the app next opens,
     * and neither needs a screen to be alive to remember that it is owed.
     */
    val outbox: Outbox by lazy {
        val queue = Outbox(offlineStore, ApiOutboxExecutor(api), appScope)
        appScope.launch {
            networkMonitor.online.collect { online -> if (online) queue.scheduleDrain() }
        }
        queue
    }

    /**
     * Forget everything this device kept about the account that just left.
     *
     * Called the moment a session ends — a sign-out, or a refresh the server rejected — because
     * that is the moment a different person can pick up the phone. The snapshots are keyed by
     * account, so the next account could not have read them anyway; deleting them is about the
     * device not still holding the previous person's conversations after they are gone.
     */
    suspend fun forgetIdentityData() {
        offlineStore.wipeRememberedAccount()
    }

    // One instance for the whole process: the deck needs to hear that a person was answered
    // on the profile screen, which is a different route with a different ViewModel.
    val answeredUsers: AnsweredUsers = AnsweredUsers()

    // Building the HTTP stack costs well over a second (engine discovery, TLS
    // providers, coroutine dispatchers). Nothing is requested before the splash
    // frame, so keep it off Application.onCreate and pay it on first use.
    val httpClient: HttpClient by lazy { createHttpClient(tokenStore) }
    private val api: ApiService by lazy { ApiService(httpClient) }

    val authRepository: AuthRepository by lazy { AuthRepositoryImpl(api, tokenStore) }
    val profileRepository: ProfileRepository by lazy { ProfileRepositoryImpl(api) }
    val testRepository: TestRepository by lazy { TestRepositoryImpl(api) }
    val discoveryRepository: DiscoveryRepository by lazy { DiscoveryRepositoryImpl(api, offlineStore) }
    val referralRepository: ReferralRepository by lazy { ReferralRepositoryImpl(api) }

    /**
     * The invitation a deep link carried, until the registration form answers for it.
     *
     * It lives in process memory and not in storage on purpose: the link is opened to be spent by
     * *this* visit, and a code that outlived the visit would silently attach an unrelated future
     * account to a friend's name weeks later. The auth screen reads it, previews it without naming
     * anybody, and sends it with the registration; a success or an explicit «without an
     * invitation» clears it. The server still decides whether the code is live, spent or expired —
     * the client keeps the bearer secret, never the verdict about a person.
     */
    val registrationInviteCode = MutableStateFlow<String?>(null)

    fun openInvite(code: String?) {
        val cleaned = code?.trim().orEmpty()
        if (cleaned.isNotEmpty()) registrationInviteCode.value = cleaned
    }

    fun clearRegistrationInvite() {
        registrationInviteCode.value = null
    }

    val matchRepository: MatchRepository by lazy { MatchRepositoryImpl(api, offlineStore) }
    val planRepository: PlanRepository by lazy { PlanRepositoryImpl(api) }
    val safetyRepository: SafetyRepository by lazy { SafetyRepositoryImpl(api) }
    val moderationRepository: ModerationRepository by lazy { ModerationRepositoryImpl(api) }
    val chatRepository: ChatRepository by lazy {
        ChatRepositoryImpl(api, httpClient, tokenStore, appScope, offlineStore)
    }
}
