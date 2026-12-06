package app.befos.data.offline

import app.befos.domain.model.DiscoveryCard
import kotlinx.serialization.Serializable

/**
 * The page of the deck this device is holding: the cards the server handed over and the viewer has
 * not answered yet, in the order they arrived, plus the link the rest of the deck continues from.
 *
 * The deck hands a card out once — `deck_claim` marks it seen at the moment of delivery — so a
 * request that starts over (`cursor` null, which is what every process start sends) is answered with
 * the *next* page and the cards already in hand are gone from the server's side for good. Android
 * takes the process back between sessions, and without a memory of them each reopen burns a page:
 * three restarts and the deck answers «Анкеты закончились» to somebody who never answered a single
 * card. This file is that memory, and it holds cards for exactly as long as they stay unanswered —
 * a like or a pass takes the card out of it.
 *
 * It is not a copy of the deck and not an offline answer: it never grows a card the network did not
 * bring, every gesture still goes to the server first, and the moment the held cards run out the
 * next read asks the server the way any other page does. What it restores is the page the viewer was
 * already given — the server's own answer, delayed, not invented — and it lives in the account's own
 * directory, so signing out takes it with the rest of that account's snapshots.
 */
@Serializable
data class HeldDeck(
    val cards: List<DiscoveryCard>,
    /** Where the deck continues past the held cards; the server's link, never a position. */
    val nextCursor: String?,
    /** Whether the deck has anything after them, as the page that carried them said. */
    val hasMore: Boolean,
)
