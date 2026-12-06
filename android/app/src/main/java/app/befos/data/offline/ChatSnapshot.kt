package app.befos.data.offline

import app.befos.domain.model.Message
import kotlinx.serialization.Serializable

/**
 * One conversation as this device last knew it: every line it has actually been shown, and the
 * moment the server said so.
 *
 * A snapshot, not a mirror. It holds what was read, in the order the conversation is read in, and
 * it says when it was written — which is what lets a screen open with the lights off still be
 * honest about whether it is showing the conversation or remembering it. It is never the source of
 * truth for the sequence: `seq` on the server is, and the reconnect cursor still comes from
 * there, so a snapshot that is behind cannot make the next sync skip a line.
 */
@Serializable
data class ChatSnapshot(val messages: List<Message>) {
    companion object {
        /**
         * How many lines a device keeps of one conversation.
         *
         * Deliberately a count and not a size: what a person can scroll back to offline is a
         * number of lines, and the number is chosen to be comfortably more than a screenful of a
         * busy evening without letting a conversation that has run for a year turn into a file
         * rewritten on every message. Lines past the cap are the ones the server answers for the
         * moment anybody wants them — they are re-read through the same cursor the app already
         * uses, so dropping them costs a page fetch rather than the words.
         */
        const val MAX_LINES = 500

        /**
         * Fold new lines into what is held, by id, and keep the conversation's own order.
         *
         * The rules are the screen's own merge rules, deliberately and not approximately: a cache
         * that settled a line differently from the list above it would make the same conversation
         * look different depending on whether the phone had a network when it was opened. A line the
         * device already holds keeps the newer word about it — a status only moves forward — and a
         * line it does not hold is added, so a re-read of a window cannot duplicate a bubble.
         */
        fun merge(held: List<Message>, incoming: List<Message>): List<Message> {
            if (incoming.isEmpty()) return trim(held)
            val byId = LinkedHashMap<String, Message>(held.size + incoming.size)
            for (line in held) if (!line.id.startsWith(LOCAL_PREFIX)) byId[line.id] = line
            for (line in incoming) {
                if (line.id.startsWith(LOCAL_PREFIX)) continue
                val old = byId[line.id]
                byId[line.id] = when {
                    old == null -> line
                    rank(line) < rank(old) && !line.isRead -> old
                    line.isRead && !old.isRead -> line
                    else -> old
                }
            }
            return trim(byId.values.toList())
        }

        private fun rank(line: Message): Int = when (line.status) {
            app.befos.domain.model.MessageStatus.READ -> 3
            app.befos.domain.model.MessageStatus.DELIVERED -> 2
            app.befos.domain.model.MessageStatus.SENT -> 1
            app.befos.domain.model.MessageStatus.QUEUED -> 0
            null -> if (line.isRead) 3 else 0
        }

        private fun trim(messages: List<Message>): List<Message> {
            val ordered = messages.sortedWith(ORDER)
            return if (ordered.size <= MAX_LINES) ordered else ordered.takeLast(MAX_LINES)
        }

        /**
         * Newest last. `seq` when the server named one — the pair's own position, and the only
         * order that survives two devices writing at once — and the clock only for a line from a
         * server that predates it, the same fallback the screen draws with.
         */
        private val ORDER = compareBy<Message>(
            { if (it.seq > 0) it.seq else Long.MAX_VALUE },
            { it.createdAt },
            { it.id },
        )

        /** Local echoes of lines still in the queue: a prefix no server id can ever have. */
        const val LOCAL_PREFIX = "local:"
    }
}
