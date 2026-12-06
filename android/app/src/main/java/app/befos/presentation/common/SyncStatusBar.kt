package app.befos.presentation.common

import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import app.befos.core.designsystem.InlineNotice
import app.befos.core.designsystem.Spacing
import app.befos.core.diagnostics.ClientDiagnostics
import app.befos.data.offline.OutboxState
import kotlinx.coroutines.delay

/**
 * What the app knows about its own link to the server, in five words a person can act on.
 *
 * Every value here is derived from something that was actually measured rather than from a phase
 * the app decided it must be in:
 *
 * * **OFFLINE** — the device has no network to send on. Known directly.
 * * **RECONNECTING** — the network came back at `cameBackAtMs` and the server has not answered
 *   since (`lastSuccessAtMs` is older than that). This is the difference the pair of timestamps
 *   exists for: «связь вернулась» and «сервер вернулся» are not the same claim, and only the
 *   second one is worth telling somebody who is waiting to send something.
 * * **SYNCING** — there are operations in the queue, so something is owed and is being carried.
 * * **SYNC_FAILED** — the queue has stopped trying on its own and needs the person's tap.
 * * **ONLINE** — nothing is wrong, and the strip says nothing at all.
 *
 * The last one matters as much as the rest. An app that announced every healthy moment would train
 * its reader to ignore the strip, and then nobody would see the line that matters.
 */
enum class LinkPhase {
    ONLINE,
    OFFLINE,
    RECONNECTING,
    SYNCING,
    SYNC_FAILED,
}

fun linkPhase(
    online: Boolean,
    cameBackAtMs: Long,
    lastSuccessAtMs: Long,
    outbox: OutboxState,
): LinkPhase = when {
    // A refusal the server actually made outranks the radio's own state: the person has something
    // specific to do about it, and telling them only «нет сети» would hide the verb.
    outbox.failed > 0 -> LinkPhase.SYNC_FAILED
    !online -> LinkPhase.OFFLINE
    outbox.hasWork -> LinkPhase.SYNCING
    cameBackAtMs > 0 && lastSuccessAtMs < cameBackAtMs -> LinkPhase.RECONNECTING
    else -> LinkPhase.ONLINE
}

/**
 * The one strip the whole app uses for its connection, drawn only while there is something to say.
 *
 * It sits above the tabs rather than inside any of them because the link is not a fact about a
 * screen: a person who lost the network in Discovery and opened Matches should read the same
 * sentence in the same place, not a different one written twice.
 */
@Composable
fun SyncStatusBar(
    phase: LinkPhase,
    outbox: OutboxState,
    onRetry: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val strip = modifier.padding(horizontal = Spacing.gutter, vertical = Spacing.xs)
    when (phase) {
        LinkPhase.ONLINE -> Unit

        LinkPhase.OFFLINE -> InlineNotice(
            // The claim is about what might be wrong with the rows, not about the radio: «нет
            // связи» is the cause, and a person reading yesterday's pairs needs the consequence.
            text = "Нет соединения с сервером. Данные могли устареть.",
            modifier = strip,
            isError = false,
        )

        LinkPhase.RECONNECTING -> InlineNotice(
            // Said only because it is checked: the link returned and nothing has come back from
            // the server since. A strip that guessed this would promise a probe it never ran.
            text = "Соединение восстанавливается…",
            modifier = strip,
            isError = false,
        )

        LinkPhase.SYNCING -> InlineNotice(
            // One number for both halves of the queue, because to the reader they are one thing
            // being carried: how much of what they did has not reached the server yet.
            text = "Отправляем сохранённое — ещё ${outbox.syncing + outbox.pending}.",
            modifier = strip,
            isError = false,
        )

        LinkPhase.SYNC_FAILED -> InlineNotice(
            // The verb the person can actually press. The queue has already stopped by itself —
            // eight attempts with a widening gap — so what is missing is their tap, not patience.
            text = "Не отправилось: ${outbox.failed}. Сообщения остались на устройстве.",
            modifier = strip,
            actionLabel = "Повторить",
            onAction = onRetry,
        )
    }
}

/**
 * The current phase, re-reading the server's last answer for as long as the answer could change.
 *
 * A value read once would freeze this strip on «восстанавливается» for as long as nobody happened
 * to recompose — which, on a screen the person is not touching, is forever. The poll stops the
 * moment the server has said anything since the link returned, so the only thing that keeps it
 * running is exactly the condition it is waiting to see end.
 */
@Composable
fun rememberLinkPhase(online: Boolean, cameBackAtMs: Long, outbox: OutboxState): LinkPhase {
    var lastSuccess by remember { mutableLongStateOf(ClientDiagnostics.lastSuccessAtMs()) }
    LaunchedEffect(online, cameBackAtMs) {
        while (online && cameBackAtMs > 0 && lastSuccess < cameBackAtMs) {
            delay(POLL_MS)
            lastSuccess = ClientDiagnostics.lastSuccessAtMs()
        }
        lastSuccess = ClientDiagnostics.lastSuccessAtMs()
    }
    return linkPhase(online, cameBackAtMs, lastSuccess, outbox)
}

private const val POLL_MS = 750L
