package app.befos.presentation.discovery

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Every reason the server can give an empty deck has to leave a person somewhere to go.
 *
 * The server names seven reasons; this screen is the only place that turns them into words and
 * doors. A reason added behind this screen's back would otherwise reach the reader as a blank pane,
 * and a reason that promises a date, or counts the accounts behind it, would be saying something
 * about people who agreed to nothing — so the two are checked as rules rather than as a screenshot.
 */
class DeckEmptyStateCopyTest {

    private val serverReasons = listOf(
        "email_unconfirmed",
        "onboarding_incomplete",
        "exhausted",
        "city_filter_empty",
        "filters_too_narrow",
        "audience_preparing",
        "no_one_yet",
    )

    private var refresh = 0
    private var filters = 0
    private var referrals = 0
    private var confirmEmail = 0
    private var finishOnboarding = 0

    private fun copy(
        reason: String?,
        someonePreparingHere: Boolean = false,
        canWidenFilters: Boolean = false,
        reviewedThisVisit: Boolean = false,
    ) = deckCopy(
        reason = reason,
        someonePreparingHere = someonePreparingHere,
        canWidenFilters = canWidenFilters,
        reviewedThisVisit = reviewedThisVisit,
        onRefresh = { refresh++ },
        onOpenFilters = { filters++ },
        onOpenReferrals = { referrals++ },
        onConfirmEmail = { confirmEmail++ },
        onFinishOnboarding = { finishOnboarding++ },
    )

    @Test
    fun `every reason the server can name leaves a title, a sentence and a door`() {
        for (reason in serverReasons) {
            val c = copy(reason)
            assertTrue("$reason: no title", c.title.isNotBlank())
            assertTrue("$reason: no sentence", c.message.isNotBlank())
            assertNotNull("$reason: the pane offers nothing to do", c.primary)

            // A pane that cannot be acted on is the failure this stage exists to prevent.
            val before = refresh + filters + referrals + confirmEmail + finishOnboarding
            c.primary!!.second.invoke()
            val after = refresh + filters + referrals + confirmEmail + finishOnboarding
            assertTrue("$reason: the primary door does nothing", after > before)
        }
    }

    @Test
    fun `no sentence counts the accounts behind an empty deck`() {
        val reasons = serverReasons + listOf(null)
        for (reason in reasons) {
            for (reviewed in listOf(false, true)) {
                val c = copy(reason, reviewedThisVisit = reviewed)
                val text = c.title + c.message + c.overline
                assertTrue(
                    "a count of people reached the pane for $reason: $text",
                    text.none { it.isDigit() },
                )
            }
        }
    }

    @Test
    fun `a gate on the reader's own account is the first door, not an invitation`() {
        val email = copy("email_unconfirmed")
        val before = referrals
        email.primary!!.second.invoke()
        assertEquals("the pane's first door must open the confirmation, not the referral sheet", 0, referrals - before)

        val onboarding = copy("onboarding_incomplete")
        val refBefore = referrals
        onboarding.primary!!.second.invoke()
        assertEquals("the questionnaire outranks an invitation", 0, referrals - refBefore)
    }

    @Test
    fun `a narrow filter offers the filter, and only then a friend`() {
        val c = copy("filters_too_narrow")
        c.primary!!.second.invoke()
        assertEquals("the door that would help is the filter screen", 1, filters)
        assertEquals("an invitation is the third door here", 0, referrals)
        c.secondary!!.second.invoke()
        assertEquals(1, refresh)
        c.tertiary!!.second.invoke()
        assertEquals(1, referrals)
    }

    @Test
    fun `the waitlist is offered only where waiting is the honest answer`() {
        // An account gate or a filter the person set is not a shortage of people, and a waiting list
        // there would be asking for an email the product has no reason to hold.
        assertTrue(copy("audience_preparing").offerWaitlist)
        assertTrue(copy("no_one_yet").offerWaitlist)
        for (reason in listOf("email_unconfirmed", "onboarding_incomplete", "exhausted", "city_filter_empty", "filters_too_narrow")) {
            assertFalse("$reason: the pane asks for a waitlist mark", copy(reason).offerWaitlist)
        }
        assertFalse(copy(null).offerWaitlist)
    }

    @Test
    fun `a deck the reader has walked to the end says so and still offers a refresh`() {
        val reviewed = copy(null, reviewedThisVisit = true)
        assertEquals("Вы посмотрели все анкеты", reviewed.title)
        reviewed.primary!!.second.invoke()
        assertEquals(1, refresh)

        // Without that fact the pane must not claim the reader saw everything: it cannot know.
        val unproven = copy(null, reviewedThisVisit = false)
        assertFalse(unproven.title.contains("все анкеты"))
        assertNull(unproven.tertiary)
    }

    @Test
    fun `a city can be widened only when the server says a wider city would help`() {
        val wide = copy("exhausted", canWidenFilters = true)
        assertNotNull("the server said the city could be widened", wide.tertiary)
        wide.tertiary!!.second.invoke()
        assertEquals(1, filters)

        val alreadyWide = copy("exhausted", canWidenFilters = false)
        assertNull("a door that opens a filter nobody can change", alreadyWide.tertiary)
    }
}
