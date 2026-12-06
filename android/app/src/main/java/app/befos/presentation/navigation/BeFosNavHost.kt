package app.befos.presentation.navigation

import android.net.Uri
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import app.befos.core.di.appContainer
import app.befos.core.di.beFosViewModel
import app.befos.presentation.auth.AuthScreen
import app.befos.presentation.auth.ConsentAcceptScreen
import app.befos.presentation.auth.EmailConfirmationScreen
import app.befos.presentation.auth.PasswordResetCodeScreen
import app.befos.presentation.auth.PasswordResetRequestScreen
import app.befos.presentation.chat.ChatScreen
import app.befos.presentation.compatibility.CompatibilityScreen
import app.befos.presentation.discovery.LikedMeScreen
import app.befos.presentation.discovery.MyLikesScreen
import app.befos.presentation.discovery.PassedScreen
import app.befos.presentation.universe.UniverseScreen
import app.befos.presentation.editprofile.EditProfileScreen
import app.befos.presentation.main.MainScreen
import app.befos.presentation.moderation.ModerationScreen
import app.befos.presentation.onboarding.OnboardingScreen
import app.befos.presentation.pair.PairProfileScreen
import app.befos.presentation.plans.PlanHistoryScreen
import app.befos.presentation.plans.PlansScreen
import app.befos.presentation.profile.MyProfileScreen
import app.befos.presentation.publicprofile.PublicProfileScreen
import app.befos.presentation.recommendations.RecommendationsScreen
import app.befos.presentation.root.RootDestination
import app.befos.presentation.root.RootViewModel
import app.befos.presentation.root.SplashScreen
import app.befos.presentation.settings.SettingsScreen
import app.befos.presentation.test.TestScreen

@Composable
fun BeFosNavHost(navController: NavHostController) {
    val container = appContainer()
    val rootVm: RootViewModel = beFosViewModel { RootViewModel(it.authRepository, it.profileRepository) }
    val destination by rootVm.destination.collectAsState()

    // When the access token expires and the refresh is rejected, the client clears the
    // session. That leaves every screen showing «Сессия истекла. Войдите снова.» above a
    // «Повторить» button that can never succeed — so the clear itself routes to login.
    LaunchedEffect(container) {
        container.tokenStore.signedOut.collect {
            // Before anything that can return early. The snapshots this device kept belong to the
            // account that just left, and a screen already sitting on the sign-in route is exactly
            // the case where the early return would have skipped the wipe — leaving the previous
            // person's conversations on a phone that a different person is now holding.
            container.forgetIdentityData()
            if (navController.currentDestination?.route == Routes.AUTH) return@collect
            navController.navigate(Routes.AUTH) {
                popUpTo(navController.graph.id) { inclusive = true }
                launchSingleTop = true
            }
        }
    }

    // Logging in must re-resolve the destination: a returning user who already
    // completed onboarding goes straight to MAIN, a fresh account to ONBOARDING — and one who
    // signed in before answering the letter or accepting the current text stops at that gate
    // first (stage 131). The gates are also the doors that re-resolve themselves: confirming the
    // address or accepting the text calls `rootVm.resolve()`, and the next answer lands here.
    LaunchedEffect(destination) {
        val target = when (destination) {
            RootDestination.MAIN -> Routes.MAIN
            RootDestination.ONBOARDING -> Routes.ONBOARDING
            RootDestination.CONSENT -> Routes.CONSENT
            RootDestination.EMAIL_CONFIRMATION -> Routes.EMAIL_CONFIRMATION
            else -> null
        } ?: return@LaunchedEffect
        val current = navController.currentDestination?.route ?: return@LaunchedEffect
        // A gate answer only moves a screen that is itself waiting at a gate. MAIN and ONBOARDING
        // resolve in the background when a write re-reads the profile, and a navigation fired from
        // that answer would pull the person off the screen they are standing on.
        if (current !in setOf(Routes.AUTH, Routes.CONSENT, Routes.EMAIL_CONFIRMATION)) return@LaunchedEffect
        if (current == target) return@LaunchedEffect
        navController.navigate(target) { popUpTo(current) { inclusive = true } }
    }

    NavHost(navController = navController, startDestination = Routes.SPLASH) {
        composable(Routes.SPLASH) {
            SplashScreen(
                vm = rootVm,
                onRoute = { destination ->
                    val target = when (destination) {
                        RootDestination.AUTH -> Routes.AUTH
                        RootDestination.CONSENT -> Routes.CONSENT
                        RootDestination.EMAIL_CONFIRMATION -> Routes.EMAIL_CONFIRMATION
                        RootDestination.ONBOARDING -> Routes.ONBOARDING
                        else -> Routes.MAIN
                    }
                    navController.navigate(target) {
                        popUpTo(Routes.SPLASH) { inclusive = true }
                    }
                },
            )
        }

        composable(Routes.AUTH) {
            AuthScreen(
                onAuthed = { rootVm.resolve() }, onForgotPassword = { navController.navigate(Routes.PASSWORD_RESET) { launchSingleTop = true } },
            )
        }

        composable(Routes.ONBOARDING) {
            OnboardingScreen(
                onDone = {
                    navController.navigate(Routes.test()) {
                        popUpTo(Routes.ONBOARDING) { inclusive = true }
                    }
                },
            )
        }

        composable(
            route = Routes.TEST,
            arguments = NavArguments.test(),
        ) { entry ->
            TestScreen(
                startSection = entry.arguments?.getString(Routes.SECTION_ARG),
                onOpenProfile = { navController.navigate(Routes.MY_PROFILE) { launchSingleTop = true } },
                onFinished = {
                    // Re-test from Profile: return to the existing MAIN instead of stacking a second one.
                    if (!navController.popBackStack(Routes.MAIN, false)) {
                        navController.navigate(Routes.MAIN) {
                            popUpTo(Routes.TEST) { inclusive = true }
                        }
                    }
                },
            )
        }

        composable(Routes.MY_PROFILE) {
            MyProfileScreen(
                // Back goes where the person came from — the profile tab, or the questionnaire they
                // just finished — and nothing else: the screen has no second copy of that content to
                // fall back on.
                onBack = { navController.popBackStack() },
                onOpenTest = { section ->
                    navController.navigate(Routes.test(section)) { launchSingleTop = true }
                },
            )
        }

        composable(Routes.MAIN) {
            MainScreen(
                onOpenChat = { matchId -> navController.navigate(Routes.chat(matchId)) { launchSingleTop = true } },
                onOpenPairProfile = { matchId -> navController.navigate(Routes.pair(matchId)) { launchSingleTop = true } },
                onOpenProfile = { userId -> navController.navigate(Routes.publicProfile(userId)) { launchSingleTop = true } },
                onEditProfile = { navController.navigate(Routes.EDIT_PROFILE) { launchSingleTop = true } },
                onOpenSettings = { navController.navigate(Routes.SETTINGS) { launchSingleTop = true } },
                onOpenTest = { navController.navigate(Routes.test()) { launchSingleTop = true } },
                onOpenMyProfile = { navController.navigate(Routes.MY_PROFILE) { launchSingleTop = true } },
                onOpenLikedMe = { navController.navigate(Routes.LIKED_ME) { launchSingleTop = true } },
                onOpenPassed = { navController.navigate(Routes.PASSED) { launchSingleTop = true } },
                onOpenMyLikes = { navController.navigate(Routes.MY_LIKES) { launchSingleTop = true } },
                onOpenReferrals = { navController.navigate(Routes.REFERRALS) { launchSingleTop = true } },
                onConfirmEmail = {
                    // The deck's gate replaces the deck rather than stacking a second MAIN behind
                    // it: after confirmation the start screen grows a fresh deck, and «назад» must
                    // not resurrect the one that could not load cards.
                    navController.navigate(Routes.EMAIL_CONFIRMATION) {
                        popUpTo(Routes.MAIN) { inclusive = true }
                        launchSingleTop = true
                    }
                },
                onFinishOnboarding = {
                    navController.navigate(Routes.ONBOARDING) {
                        popUpTo(Routes.MAIN) { inclusive = true }
                        launchSingleTop = true
                    }
                },
                onLoggedOut = {
                    navController.navigate(Routes.AUTH) {
                        popUpTo(Routes.MAIN) { inclusive = true }
                    }
                },
            )
        }

        composable(Routes.EDIT_PROFILE) {
            EditProfileScreen(onBack = { navController.popBackStack() })
        }

        composable(Routes.SETTINGS) {
            SettingsScreen(
                onBack = { navController.popBackStack() },
                onOpenModeration = { navController.navigate(Routes.MODERATION) { launchSingleTop = true } },
                onOpenReferrals = { navController.navigate(Routes.REFERRALS) { launchSingleTop = true } },
                onLoggedOut = {
                    navController.navigate(Routes.AUTH) {
                        // Drop SETTINGS *and* MAIN so back from AUTH cannot resurrect a logged-out stack.
                        popUpTo(Routes.MAIN) { inclusive = true }
                    }
                },
            )
        }

        composable(Routes.MODERATION) {
            ModerationScreen(onBack = { navController.popBackStack() })
        }

        composable(Routes.LIKED_ME) {
            LikedMeScreen(
                onBack = { navController.popBackStack() },
                // The row names a person, and the card that person is drawn from is the deck's own
                // route: opening it here is the same read, with the same filter the server applies.
                onOpenProfile = { userId -> navController.navigate(Routes.publicProfile(userId)) { launchSingleTop = true } },
                onOpenMatch = { matchId -> navController.navigate(Routes.chat(matchId)) { launchSingleTop = true } },
            )
        }

        composable(Routes.PASSED) {
            PassedScreen(
                onBack = { navController.popBackStack() },
                // The row names a person, and the only card this screen can honestly lead to is that
                // person's own: a released pass answers «Профиль недоступен» nowhere, because the
                // server filter it would hit («Скрыть из подбора») belongs to the profile tab, not here.
                onOpenProfile = { userId -> navController.navigate(Routes.publicProfile(userId)) { launchSingleTop = true } },
            )
        }

        composable(Routes.MY_LIKES) {
            MyLikesScreen(
                onBack = { navController.popBackStack() },
                // The row names a person the account reached for, and that person's own card is the
                // deck's route: the server filter there («Скрыть из подбора») is the reader's own
                // choice about being seen, not a consequence of this tap, so the card opens honestly.
                onOpenProfile = { userId -> navController.navigate(Routes.publicProfile(userId)) { launchSingleTop = true } },
            )
        }

        composable(
            route = Routes.PUBLIC_PROFILE,
            arguments = NavArguments.publicProfile(),
        ) { entry ->
            val userId = entry.arguments?.getString(Routes.USER_ARG).orEmpty()
            PublicProfileScreen(
                userId = userId,
                onBack = { navController.popBackStack() },
                // An empty band on someone else's card is explained by the reader's own counts, so the
                // card has to reach both places those counts live in: the section of the questionnaire
                // and the profile fields the interests and the goal come from.
                onOpenSection = { section ->
                    navController.navigate(Routes.test(section)) { launchSingleTop = true }
                },
                onEditProfile = { navController.navigate(Routes.EDIT_PROFILE) { launchSingleTop = true } },
                onOpenChat = { matchId ->
                    navController.navigate(Routes.chat(matchId)) { launchSingleTop = true }
                },
            )
        }

        composable(
            route = Routes.CHAT,
            arguments = NavArguments.chat(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            ChatScreen(
                matchId = matchId,
                initialDraft = entry.arguments?.getString(Routes.DRAFT_ARG),
                onBack = { navController.popBackStack() },
                onOpenCompatibility = { navController.navigate(Routes.compatibility(matchId)) { launchSingleTop = true } },
                onOpenRecommendations = { navController.navigate(Routes.recommendations(matchId)) { launchSingleTop = true } },
                onOpenPlans = { navController.navigate(Routes.plans(matchId)) { launchSingleTop = true } },
                onOpenPairProfile = { navController.navigate(Routes.pair(matchId)) { launchSingleTop = true } },
                // A plan line names the plan it was written about, and the pair tapping it wants that
                // row on the page that holds the pair's plans. A line that carries no plan id — one
                // the server wrote before the id existed — still leads somewhere: the pair's ideas.
                onOpenPlan = { planId, activityId ->
                    navController.navigate(
                        if (planId != null) {
                            Routes.plans(matchId, planId)
                        } else {
                            Routes.recommendations(matchId, activityId)
                        },
                    ) { launchSingleTop = true }
                },
                // Keyed by the pair, not by the person: the card of a partner who pressed
                // «Скрыть из подбора» answers here and 404s on the deck route.
                onOpenPartnerCard = { navController.navigate(Routes.partner(matchId)) { launchSingleTop = true } },
            )
        }

        composable(
            route = Routes.PARTNER,
            arguments = NavArguments.partner(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            PublicProfileScreen(
                userId = "",
                matchId = matchId,
                onBack = { navController.popBackStack() },
                // The partner's card opened from a chat is the same pair readout as the card opened
                // from Discovery, so it explains an empty band with the same words and offers the same
                // two ways out; a second copy of this screen with only one of them would drift.
                onOpenSection = { section ->
                    navController.navigate(Routes.test(section)) { launchSingleTop = true }
                },
                onEditProfile = { navController.navigate(Routes.EDIT_PROFILE) { launchSingleTop = true } },
                onOpenChat = { id -> navController.navigate(Routes.chat(id)) { launchSingleTop = true } },
            )
        }

        composable(
            route = Routes.COMPATIBILITY,
            arguments = NavArguments.compatibility(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            CompatibilityScreen(
                matchId = matchId,
                onBack = { navController.popBackStack() },
                onOpenUniverse = { navController.navigate(Routes.universe(matchId)) { launchSingleTop = true } },
                // The band names the section of the questionnaire that would have filled it, and the
                // tap opens the test at that section instead of at its beginning.
                onOpenSection = { section ->
                    navController.navigate(Routes.test(section)) { launchSingleTop = true }
                },
                onEditProfile = { navController.navigate(Routes.EDIT_PROFILE) { launchSingleTop = true } },
                // The bands on this screen are the reader's own answers averaged against someone
                // else's; the reading that belongs to her alone is the one screen the caption points
                // at, and it is already on this graph under its own route.
                onOpenMyProfile = { navController.navigate(Routes.MY_PROFILE) { launchSingleTop = true } },
                // The starter the engine offered travels to the composer as a draft, encoded: it is a whole
                // sentence and a route is a URI. The map hands its questions over the same way.
                onAskInChat = { draft ->
                    navController.navigate(Routes.chat(matchId, Uri.encode(draft))) {
                        launchSingleTop = true
                    }
                },
            )
        }

        composable(
            route = Routes.PAIR,
            arguments = NavArguments.pair(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            PairProfileScreen(
                matchId = matchId,
                onBack = { navController.popBackStack() },
                // The reading surface leads to the analysis it digests, to the plans it names an hour
                // for — with that hour's plan brought into view, the way a chat line brings it — and to
                // the thread where the pair can say what it just read.
                onOpenCompatibility = {
                    navController.navigate(Routes.compatibility(matchId)) { launchSingleTop = true }
                },
                onOpenPlans = { planId ->
                    navController.navigate(Routes.plans(matchId, planId)) { launchSingleTop = true }
                },
                // The starter sentence travels as text, encoded: it is a whole sentence, and a route
                // is a URI — the same hand-off the map of the pair uses to put a question in the field.
                onOpenChat = { draft ->
                    navController.navigate(
                        Routes.chat(matchId, draft?.let { Uri.encode(it) })
                    ) { launchSingleTop = true }
                },
            )
        }

        composable(
            route = Routes.UNIVERSE,
            arguments = NavArguments.universe(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            UniverseScreen(
                matchId = matchId,
                onBack = { navController.popBackStack() },
                // The draft travels as text, encoded: it is a whole sentence, and a route is a URI.
                onAskInChat = { draft ->
                    navController.navigate(Routes.chat(matchId, Uri.encode(draft))) {
                        launchSingleTop = true
                    }
                },
                onOpenRecommendations = {
                    navController.navigate(Routes.recommendations(matchId)) { launchSingleTop = true }
                },
            )
        }

        composable(
            route = Routes.RECOMMENDATIONS,
            arguments = NavArguments.recommendations(),
        ) { entry ->
            val matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty()
            RecommendationsScreen(
                matchId = matchId,
                // The idea a plan line in the chat was about, or null when the page was opened from
                // the top bar and has nothing to bring into view.
                focusActivityId = NavArguments.focusActivityId(
                    entry.arguments?.getString(Routes.ACTIVITY_ARG),
                ),
                onBack = { navController.popBackStack() },
            )
        }

        composable(
            route = Routes.PLANS,
            arguments = NavArguments.plans(),
        ) { entry ->
            PlansScreen(
                matchId = entry.arguments?.getString(Routes.CHAT_ARG).orEmpty(),
                // The plan a chat line named, or null when the page was opened from the top bar and
                // has nothing to bring into view.
                focusPlanId = entry.arguments?.getString(Routes.PLAN_ARG),
                onBack = { navController.popBackStack() },
                onOpenHistory = { planId ->
                    navController.navigate(Routes.planHistory(planId)) { launchSingleTop = true }
                },
            )
        }

        composable(
            route = Routes.PLAN_HISTORY,
            arguments = NavArguments.planHistory(),
        ) { entry ->
            PlanHistoryScreen(
                planId = entry.arguments?.getString(Routes.PLAN_ARG).orEmpty(),
                onBack = { navController.popBackStack() },
            )
        }

        // Appended after the pair-facing screens rather than tucked under AUTH, and the reason is
        // measurable: docs/USER_FLOWS.md «Карта экранов» cites the line each composable block opens
        // on, and an insertion above AUTH would silently stale nineteen of those rows.
        composable(Routes.PASSWORD_RESET) {
            PasswordResetRequestScreen(
                onBack = { navController.popBackStack() },
                onLetterSent = {
                    navController.navigate(Routes.PASSWORD_RESET_CODE) { launchSingleTop = true }
                },
            )
        }

        composable(Routes.PASSWORD_RESET_CODE) {
            PasswordResetCodeScreen(
                onBack = { navController.popBackStack() },
                // A recovered word ends every session the account held, this device included, so the
                // only honest place to put a person afterwards is the login door — with the stack
                // cleared, the same way sign-out does it, so «назад» cannot resurrect a session the
                // server already revoked.
                onDone = {
                    navController.navigate(Routes.AUTH) {
                        popUpTo(navController.graph.id) { inclusive = true }
                        launchSingleTop = true
                    }
                },
            )
        }

        // Stage 131. The two gates are appended here, below the recovery pair, for a measured reason:
        // docs/USER_FLOWS.md cites the line each block opens on, and an insertion above would stale a
        // row per screen below it. Reaching one of these screens is not a choice a person makes — the
        // start screen sends them and re-resolves on return.
        composable(Routes.EMAIL_CONFIRMATION) {
            EmailConfirmationScreen(onDone = { rootVm.resolve() })
        }

        composable(Routes.CONSENT) {
            ConsentAcceptScreen(onDone = { rootVm.resolve() })
        }

        // Stage 132. Appended for the same measured reason as the two gates above: the screen map
        // cites the line each block opens on, and an insertion higher up would stale a row per screen.
        composable(Routes.REFERRALS) {
            app.befos.presentation.referrals.ReferralsScreen(onBack = { navController.popBackStack() })
        }
    }
}
