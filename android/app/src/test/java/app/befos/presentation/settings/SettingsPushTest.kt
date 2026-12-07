package app.befos.presentation.settings

import app.befos.MainDispatcherRule
import app.befos.core.network.ApiResult
import app.befos.domain.model.Profile
import app.befos.domain.model.PushState
import app.befos.domain.model.SessionsPage
import app.befos.domain.repository.AuthRepository
import app.befos.domain.repository.ProfileRepository
import app.befos.domain.repository.SafetyRepository
import io.mockk.coEvery
import io.mockk.mockk
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test

/**
 * The notification row tells the truth about a channel this build does not have.
 *
 * Three ways it could lie, each guarded here: a deployment that cannot send showing a switch nobody
 * acts on, a read that failed being drawn as «notifications are off», and a stored wish that the
 * server refused to honour being painted as a switch that is on. None of them is visible to a
 * person who is not looking for it, which is exactly why they are tests.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class SettingsPushTest {

    @get:Rule
    val mainRule = MainDispatcherRule()

    private val safety: SafetyRepository = mockk()
    private val auth: AuthRepository = mockk {
        coEvery { sessions() } returns ApiResult.Success(SessionsPage())
    }
    private val profiles: ProfileRepository = mockk {
        coEvery { me() } returns ApiResult.Success(profile())
    }

    /** No provider on the deployment: the answer `GET /users/me/push` gives in this build. */
    private fun unavailable() = PushState(
        available = false,
        state = "push_unavailable",
        provider = null,
        consent = false,
        consentAt = null,
        reason = "No push provider is configured on this deployment.",
    )

    private fun profile() = Profile(
        userId = "me", name = "Анна", age = 29, city = "Москва", gender = "female",
        about = null, datingGoal = "relationship", photos = emptyList(),
        interests = emptyList(), lifestyle = emptyMap(), ageMin = 25, ageMax = 35,
        genderPreference = emptyList(), isHidden = false, isModerator = false,
    )

    @Test
    fun `a deployment with no provider answers the row instead of a switch`() = runTest {
        coEvery { safety.blockedUsers() } returns ApiResult.Success(emptyList())
        coEvery { safety.pushState() } returns ApiResult.Success(unavailable())

        val vm = SettingsViewModel(safety, auth, profiles)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        val push = vm.uiState.value.push
        assertNotNull(push)
        assertFalse(vm.uiState.value.pushUnknown)
        // The row is drawn from the first fact, and the second must not be invented to fill it:
        // nobody switched anything off, so `consent` stays false with the channel unavailable.
        assertFalse(push!!.available)
        assertFalse(push.consent)
        assertEquals("push_unavailable", push.state)
    }

    @Test
    fun `a read that never answered asks for a retry rather than saying notifications are off`() = runTest {
        coEvery { safety.blockedUsers() } returns ApiResult.Success(emptyList())
        coEvery { safety.pushState() } returns ApiResult.Error(-1, "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.")

        val vm = SettingsViewModel(safety, auth, profiles)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        // Null and the unknown flag together: the screen draws a retry, never the sentence about a
        // build with no provider, because this failure does not prove there is no provider.
        assertNull(vm.uiState.value.push)
        assertTrue(vm.uiState.value.pushUnknown)
    }

    @Test
    fun `a yes the deployment cannot act on does not leave a switch on`() = runTest {
        coEvery { safety.blockedUsers() } returns ApiResult.Success(emptyList())
        coEvery { safety.pushState() } returns ApiResult.Success(unavailable())
        // The write stores the wish on the account, and the answer still says nothing can send.
        coEvery { safety.setPush(true) } returns ApiResult.Success(unavailable())

        val vm = SettingsViewModel(safety, auth, profiles)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.setPush(true)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertFalse(vm.uiState.value.pushBusy)
        assertFalse(vm.uiState.value.pushUnknown)
        val push = vm.uiState.value.push
        assertFalse(push!!.available)
        assertFalse(push.consent)
        // The row offers no switch in this state, so an optimistic `true` here would be a control
        // the person could see was on and that nothing would ever act on.
        assertEquals("push_unavailable", push.state)
        assertEquals("Уведомления в этой сборке не подключены.", vm.uiState.value.message)
    }

    @Test
    fun `a provider that answers and a person who said yes turns the switch on`() = runTest {
        coEvery { safety.blockedUsers() } returns ApiResult.Success(emptyList())
        coEvery { safety.pushState() } returns ApiResult.Success(unavailable().copy(available = true, state = "available"))
        coEvery { safety.setPush(true) } returns ApiResult.Success(
            PushState(
                available = true,
                state = "available",
                provider = "none",
                consent = true,
                consentAt = "2026-12-07T09:00:00Z",
                reason = null,
            ),
        )

        val vm = SettingsViewModel(safety, auth, profiles)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        vm.setPush(true)
        mainRule.testDispatcher.scheduler.advanceUntilIdle()

        assertTrue(vm.uiState.value.push!!.consent)
        assertTrue(vm.uiState.value.push!!.available)
        assertEquals("Уведомления включены.", vm.uiState.value.message)
        assertFalse(vm.uiState.value.messageIsError)
    }
}
