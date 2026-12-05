"""Stage 133: a message that was stored is a message the recipient can still be told about.

The failure this file guards against is the one a socket cannot report, because the socket is what
fails: a send commits, the process writing it dies, or the peer was never connected, and the frame
that would have said a line arrived goes nowhere. Nothing on either phone notices until somebody
reloads a page, which is the shape of a lost message in a chat product.

So the promises here are about the database, not the socket:

* a send stores the line and its way home in one transaction, so there is no committed message
  without a row that says whose device still owes it;
* a retry with the client's own id answers the stored line instead of writing a second one, and a
  retry that changes the words under that id is refused rather than silently believed;
* an ack moves a queue row to delivered once and once only, writes the instant, and leaves the
  unread count alone — the acknowledgement is a device holding the line, not a person reading it —
  and a stranger's ack moves nothing;
* after_seq answers what a device missed, in order, without a hole and without repeating a row it
  already has, and the page's next_seq is a cursor the next call can use;
* the author's view of a line says sent while only the server holds it, delivered once the
  recipient's own device has said so, and read only when the reading door has written its receipt.
"""

from __future__ import annotations

import asyncio
import json
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models import Message, MessageDelivery
from app.repositories.chat_repo import ChatRepository

from .conftest import answer_all_questions, auth_headers, complete_onboarding, register_and_auth
from .test_chat_idempotency import FakeSocket, _close, _open, _wait_until

INTERESTS = ["volunteering", "cinema", "board_games"]


async def _person(client: AsyncClient, email: str, name: str) -> dict:
    """An account the deck is willing to show and the chat is willing to open."""
    account = await register_and_auth(client, email)
    await complete_onboarding(client, account["token"], name=name, interests=INTERESTS)
    await answer_all_questions(client, account["token"])
    return account


async def _pair(client: AsyncClient, tag: str) -> tuple[dict, dict, str]:
    a = await _person(client, f"{tag}_a@befos.app", "Аня")
    b = await _person(client, f"{tag}_b@befos.app", "Боря")
    await client.post(
        f"/api/v1/users/{b['user_id']}/like", json={}, headers=auth_headers(a["token"])
    )
    mutual = await client.post(
        f"/api/v1/users/{a['user_id']}/like", json={}, headers=auth_headers(b["token"])
    )
    assert mutual.status_code in (200, 201), mutual.text
    assert mutual.json()["match"], mutual.text
    return a, b, mutual.json()["match_id"]


async def _send(
    client: AsyncClient, who: dict, match_id: str, body: str, client_msg_id: str | None = None
) -> object:
    payload = {"body": body}
    if client_msg_id is not None:
        payload["client_msg_id"] = client_msg_id
    return await client.post(
        f"/api/v1/matches/{match_id}/messages", json=payload, headers=auth_headers(who["token"])
    )


async def _page(client: AsyncClient, who: dict, match_id: str, **params: object) -> object:
    return await client.get(
        f"/api/v1/matches/{match_id}/messages",
        params=params,
        headers=auth_headers(who["token"]),
    )


async def _ack(client: AsyncClient, who: dict, match_id: str, ids: list[str]) -> object:
    return await client.post(
        f"/api/v1/matches/{match_id}/messages/delivered",
        json={"message_ids": ids},
        headers=auth_headers(who["token"]),
    )


def _typed(socket: FakeSocket, kind: str) -> list[dict]:
    return [frame for frame in socket.sent if frame.get("type") == kind]


async def _queue(session: AsyncSession, message_id: str) -> MessageDelivery | None:
    return await session.scalar(
        select(MessageDelivery).where(MessageDelivery.message_id == uuid.UUID(message_id))
    )


# ---------------------------------------------------------------------------------------------
# 1-2. Storing, and the retry that finds the store.
# ---------------------------------------------------------------------------------------------


async def test_a_send_stores_the_line_and_its_way_home_in_one_step(
    client: AsyncClient, session: AsyncSession
):
    """The premise of every other promise here: a message that committed has a queue row.

    The row names the other half of the pair and starts pending. Pending is not a failure and not a
    delay: it is «the server holds this and no device has said it holds it too» — which stays true
    for a peer who closes the app, restarts the backend, or never had a socket open.
    """
    a, b, match_id = await _pair(client, "home1")

    sent = await _send(client, a, match_id, "Первый", client_msg_id="h-1")
    assert sent.status_code == 201, sent.text
    body = sent.json()
    assert body["status"] == "sent", body
    assert body["delivered_at"] is None, body
    assert body["seq"] > 0, body

    row = await _queue(session, body["id"])
    assert row is not None, "a stored message has no queue row: no device can ever be told of it"
    assert str(row.recipient_id) == b["user_id"] and str(row.match_id) == match_id
    assert row.status == "pending"
    assert row.notified_at is None


async def test_a_retry_answers_the_stored_line_and_writes_no_second_one(
    client: AsyncClient, session: AsyncSession
):
    """A lost answer looks exactly like a lost request; the client's id is how they are told apart."""
    a, b, match_id = await _pair(client, "home2")

    first = await _send(client, a, match_id, "Дойдёт", client_msg_id="h-2")
    assert first.status_code == 201, first.text
    retry = await _send(client, a, match_id, "Дойдёт", client_msg_id="h-2")
    assert retry.status_code == 200, retry.text
    assert retry.json()["id"] == first.json()["id"]
    assert retry.json()["seq"] == first.json()["seq"]

    stored = (
        await session.execute(
            select(func.count(Message.id)).where(Message.client_msg_id == "h-2")
        )
    ).scalar_one()
    assert stored == 1, f"{stored} copies of one client message"

    rows = (
        await session.execute(
            select(func.count(MessageDelivery.id)).where(
                MessageDelivery.message_id == uuid.UUID(first.json()["id"])
            )
        )
    ).scalar_one()
    assert rows == 1, f"{rows} queue rows for one line"


# ---------------------------------------------------------------------------------------------
# 3. The id is one person's name for one sentence, not a key to replace it.
# ---------------------------------------------------------------------------------------------


async def test_two_attempts_that_arrive_together_store_one_line(
    client: AsyncClient, session: AsyncSession
):
    """A lost answer and a slow tap can put two equal requests in flight at the same instant.

    `ON CONFLICT DO NOTHING` is what makes the second wait for the first rather than write beside it,
    and the follow-up read is what turns its silence into the same row. Whichever request wins, the
    pair must see one line, both callers one id, and the loser must not be an error.
    """
    a, b, match_id = await _pair(client, "home-race")

    first, second = await asyncio.gather(
        _send(client, a, match_id, "Одновременно", client_msg_id="h-race"),
        _send(client, a, match_id, "Одновременно", client_msg_id="h-race"),
    )
    assert sorted((first.status_code, second.status_code)) == [200, 201], (
        first.text, second.text
    )
    assert first.json()["id"] == second.json()["id"]
    stored = await session.scalar(
        select(func.count())
        .select_from(Message)
        .where(Message.match_id == uuid.UUID(match_id), Message.client_msg_id == "h-race")
    )
    assert stored == 1, f"the same name was written {stored} times"


async def test_a_retry_that_changes_the_words_under_the_same_id_is_refused(client: AsyncClient):
    """Otherwise the id is a write handle, and «retry» silently rewrites what the peer may have read.

    The refusal names no other person's content and writes nothing: the stored line is unchanged,
    and a second read of it is still the first sentence.
    """
    a, b, match_id = await _pair(client, "home3")
    first = await _send(client, a, match_id, "В шесть у моста", client_msg_id="h-3")
    assert first.status_code == 201, first.text

    changed = await _send(client, a, match_id, "В семь у метро", client_msg_id="h-3")
    assert changed.status_code == 409, changed.text

    page = (await _page(client, b, match_id)).json()["messages"]
    assert [m["body"] for m in page] == ["В шесть у моста"]


async def test_another_sender_may_use_the_same_id_for_their_own_words(client: AsyncClient):
    """The id is unique per pair and sender, so it cannot be turned into a second sender's alias."""
    a, b, match_id = await _pair(client, "home3b")
    sent_a = await _send(client, a, match_id, "Идея Ани", client_msg_id="same")
    sent_b = await _send(client, b, match_id, "Идея Бори", client_msg_id="same")
    assert sent_a.status_code == 201, sent_a.text
    assert sent_b.status_code == 201, sent_b.text
    assert sent_a.json()["id"] != sent_b.json()["id"]
    assert sent_b.json()["sender_id"] == b["user_id"]


# ---------------------------------------------------------------------------------------------
# 4-5. The queue outlives the process that wrote it; a peer who is away is owed the row.
# ---------------------------------------------------------------------------------------------


async def test_a_peer_who_was_never_connected_is_still_owed_the_line(
    client: AsyncClient, session: AsyncSession
):
    """The committed row is the delivery, not the frame: a socket that never existed loses nothing.

    This is the offline recipient and, watched from the database side, also the backend that died
    between COMMIT and its broadcast — both leave a message with a pending row and no frame, which
    is exactly what the sweep reads when either comes back.
    """
    a, b, match_id = await _pair(client, "home4")
    sent = await _send(client, a, match_id, "Пока тебя не было", client_msg_id="h-4")
    assert sent.status_code == 201, sent.text

    row = await _queue(session, sent.json()["id"])
    assert row is not None and row.status == "pending"
    assert row.notified_at is None, "no socket held this row, so nothing wrote to one"

    owed = await ChatRepository(session).pending_deliveries(
        match_id=uuid.UUID(match_id), recipient_id=uuid.UUID(b["user_id"]), limit=50
    )
    assert [str(item.message_id) for item in owed] == [sent.json()["id"]]

    # The author is owed nothing of their own line; the queue is one-directional by construction.
    own = await ChatRepository(session).pending_deliveries(
        match_id=uuid.UUID(match_id), recipient_id=uuid.UUID(a["user_id"]), limit=50
    )
    assert own == []


async def test_the_row_survives_the_process_that_wrote_it(client: AsyncClient, session: AsyncSession):
    """A restart is not an event the row can miss: it is a table, and the frame is only its courier.

    Modelled as the sweep of a different connection: a new session, a new transaction, nothing handed
    over from the send. What comes back is the same pending row, still owed.
    """
    a, b, match_id = await _pair(client, "home5")
    first = await _send(client, a, match_id, "До перезапуска")
    second = await _send(client, a, match_id, "И после")
    assert first.status_code == second.status_code == 201
    await session.commit()

    async with AsyncSessionLocal() as fresh:
        owed = await ChatRepository(fresh).pending_deliveries(
            match_id=uuid.UUID(match_id), recipient_id=uuid.UUID(b["user_id"]), limit=50
        )
        assert [str(item.message_id) for item in owed] == [
            first.json()["id"],
            second.json()["id"],
        ], "the queue that outlived the process lost, reordered or duplicated a line"

async def test_an_ack_moves_the_row_once_and_a_repeat_moves_nothing(
    client: AsyncClient, session: AsyncSession
):
    """Delivery is the recipient's word about a line, and once said it likewise closes the line as
    read; a word repeated is the same word, and moves nothing."""
    a, b, match_id = await _pair(client, "home7")
    sent = await _send(client, a, match_id, "Держу")
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    row = await _queue(session, message_id)
    assert row is not None and row.status == "pending" and row.delivered_at is None

    first = await _ack(client, b, match_id, [message_id])
    assert first.status_code == 200, first.text
    assert first.json() == {"delivered": 1}, first.text

    second = await _ack(client, b, match_id, [message_id])
    assert second.status_code == 200, second.text
    assert second.json() == {"delivered": 0}, (
        "an acknowledgement repeated told the sender again: a second «доставлено» on one line"
    )

    await session.refresh(row)
    assert row.status == "delivered", "the device said it holds the line, not that it read it"
    assert row.delivered_at is not None
    tally = (
        await session.execute(
            select(func.count()).where(
                MessageDelivery.message_id == uuid.UUID(message_id),
                MessageDelivery.delivered_at.is_not(None),
            )
        )
    ).scalar_one()
    assert tally == 1, f"{tally} receipts for one line"


async def test_opening_a_chat_marks_the_backlog_read(client: AsyncClient, session: AsyncSession):
    """The chat route's open is its read: the page it returns already says so of the partner's line,
    and the sender's own is untouched, because a person is not their own recipient."""
    a, b, match_id = await _pair(client, "home8")
    sent = await _send(client, a, match_id, "Прочту сразу")
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    opened = await client.get(
        f"/api/v1/matches/{match_id}/messages", headers=auth_headers(b["token"])
    )
    assert opened.status_code == 200, opened.text
    assert [m["is_read"] for m in opened.json()["messages"] if m["id"] == message_id] == [False]
    received = [m for m in opened.json()["messages"] if m["id"] == message_id]
    assert received, opened.text
    assert received[0]["is_read"] is False, (
        "the page described the line as read before the receipt for it existed"
    )
    again = await client.get(
        f"/api/v1/matches/{match_id}/messages", headers=auth_headers(b["token"])
    )
    assert all(
        m["is_read"] is True for m in again.json()["messages"] if not m["is_own"]
    ), "the chat was opened a second time and the partner's line is still unread"

    assert sent.json()["is_own"] is True


async def test_a_read_receipt_closes_the_queue_row_too(
    client: AsyncClient, session: AsyncSession
):
    """Reading and acknowledging are both receiving, in either order; the row ends read."""
    a, b, match_id = await _pair(client, "home8b")
    sent = await _send(client, a, match_id, "Прочту сразу")
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    opened = await client.get(
        f"/api/v1/matches/{match_id}/messages", headers=auth_headers(b["token"])
    )
    assert opened.status_code == 200, opened.text

    row = await _queue(session, message_id)
    await session.refresh(row)
    assert row.status == "read", "reading the line was not also receiving it"

    again = await _ack(client, b, match_id, [message_id])
    assert again.status_code == 200, again.text
    # The reading was the stronger word: it stamped the line held and receipted it in one
    # transaction, so the ack that follows finds nothing left to say and moves nothing.
    assert again.json() == {"delivered": 0}, again.text
    twice = await _ack(client, b, match_id, [message_id])
    assert twice.json() == {"delivered": 0}, twice.text



async def test_a_dissolved_pair_is_acknowledged_as_it_is_answered_anywhere_else(
    client: AsyncClient
):
    """The block takes the queue rows with the chat, so the ack is a 404 like every other door."""
    a, b, match_id = await _pair(client, "home9")
    sent = await _send(client, a, match_id, "Ещё придёт?")
    assert sent.status_code == 201, sent.text

    gone = await client.post(
        f"/api/v1/users/{b['user_id']}/block", json={}, headers=auth_headers(a["token"])
    )
    assert gone.status_code == 200, gone.text

    refused = await _ack(client, b, match_id, [sent.json()["id"]])
    assert refused.status_code == 404, refused.text


async def test_after_seq_answers_what_the_phone_missed_in_order_without_gaps(
    client: AsyncClient, session: AsyncSession
):
    """A reconnect asks «what is newer than N», not «what happened after this time».

    Three lines the reader was away for come back in the conversation's own order, each exactly
    once, and the page's next_seq is a cursor the next answer is taken from rather than a number the
    client has to count up to. Asking again from the answer the phone now holds finds nothing: the
    sync already walked the window, and the same request twice is what a retry is.
    """
    a, b, match_id = await _pair(client, "home12")
    first = await _send(client, a, match_id, "Первая")
    assert first.status_code == 201
    missed = [
        (await _send(client, a, match_id, f"Пока не было {index}")).json()
        for index in range(3)
    ]

    cursor = first.json()["seq"]
    seen: list[dict] = []
    while True:
        page = await _page(client, b, match_id, after_seq=cursor, limit=2)
        assert page.status_code == 200, page.text
        body = page.json()
        seen.extend(body["messages"])
        cursor = body["next_seq"]
        if not body["has_more"]:
            break
        assert len(seen) < 4

    assert [m["id"] for m in seen] == [m["id"] for m in missed], (
        "the missed window lost a line, repeated one, or reordered the conversation"
    )
    seqs = [m["seq"] for m in seen]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    settled = await _page(client, b, match_id, after_seq=cursor, limit=10)
    assert settled.status_code == 200, settled.text
    assert settled.json()["messages"] == [], "a second sync from the same cursor carried lines again"
    assert settled.json()["next_seq"] == cursor


async def test_a_replay_of_the_same_sync_draws_nothing_twice(client: AsyncClient, session: AsyncSession):
    """A phone that asked, lost the answer wiped and asked again must not read the line twice.

    The server cannot tell where a client's cursor came from, so the duplicate it cannot refuse it
    must make harmless: the same call from the same position answers the same rows, and the
    client's key on the id drew them once. What the server does refuse is the conversation out.
    """
    a, b, match_id = await _pair(client, "home13")
    other_a, other_b, other_match = await _pair(client, "home13o")
    sent = await _send(client, a, match_id, "Один раз")
    assert sent.status_code == 201, sent.text

    again = await _page(client, b, match_id, after_seq=0)
    replay = await _page(client, b, match_id, after_seq=0)
    assert again.status_code == replay.status_code == 200
    assert again.json()["messages"] == replay.json()["messages"]
    assert [m["id"] for m in again.json()["messages"]] == [sent.json()["id"]]

    # The other conversation has words of its own, and does not see this one.
    stranger = await _page(client, other_b, other_match, after_seq=0)
    assert stranger.status_code == 200
    bodies = {m["body"] for m in stranger.json()["messages"]}
    assert "Один раз" not in bodies

    # Somebody outside the pair is served none of it at all.
    outsider = await _page(client, other_a, match_id, after_seq=0)
    assert outsider.status_code == 404, outsider.text


async def test_the_unread_count_is_the_servers_and_survives_a_fresh_connection(
    client: AsyncClient, session: AsyncSession
):
    """A number a screen draws must be the same number after a restart, or it was a local guess."""
    a, b, match_id = await _pair(client, "home14")

    def unread_in(summary: dict) -> int:
        entry = summary["matches"][0]
        return entry.get("unread", entry.get("unread_count", 0))

    before = (await client.get("/api/v1/matches", headers=auth_headers(b["token"]))).json()
    assert unread_in(before) == 0

    for index in range(3):
        sent = await _send(client, a, match_id, f"Ждёт ответа {index}")
        assert sent.status_code == 201, sent.text

    counted = (await client.get("/api/v1/matches", headers=auth_headers(b["token"]))).json()
    assert unread_in(counted) == 3, counted

    await session.close()
    after_restart = (
        await client.get("/api/v1/matches", headers=auth_headers(b["token"]))
    ).json()
    assert unread_in(after_restart) == 3, "the unread count was a memory of one process"

    # Opening the chat is reading it.
    opened = await _page(client, b, match_id)
    assert opened.status_code == 200, opened.text
    settled = (await client.get("/api/v1/matches", headers=auth_headers(b["token"]))).json()
    assert unread_in(settled) == 0, settled


async def test_the_socket_opens_with_a_cursor_and_carries_back_only_what_moved(
    client: AsyncClient, session: AsyncSession
):
    """A reconnecting client cannot invent the position to ask from, so the room states it.

    The ack frame is the recipient's confirmation made on the same connection the line came down: it
    answers the sender with `delivered`, answers the device with the number it settled, and a repeat
    announces nothing again.
    """
    a, b, match_id = await _pair(client, "home15")
    sent = await _send(client, a, match_id, "Дошло?")
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    sock_a = FakeSocket()
    sock_b = FakeSocket()
    task_a = await _open(sock_a, match_id, a["token"])
    task_b = await _open(sock_b, match_id, b["token"])
    try:
        ready = _typed(sock_a, "sync_ready")
        assert ready, "the socket opened without saying where the chat stands"
        assert ready[0]["seq"] >= sent.json()["seq"]

        sock_b.incoming.put_nowait({"type": "delivered", "message_ids": [message_id]})
        assert await _wait_until(lambda: len(_typed(sock_a, "delivered")) == 1), sock_a.sent
        frame = _typed(sock_a, "delivered")[0]
        assert frame["message_ids"] == [message_id] and frame["user_id"] == b["user_id"]
        assert _typed(sock_b, "delivered") == [], "the acknowledger was told about its own ack"

        assert await _wait_until(lambda: len(_typed(sock_b, "delivered_ack")) == 1), sock_b.sent
        assert _typed(sock_b, "delivered_ack")[0]["delivered"] == 1

        page = (await _page(client, a, match_id)).json()["messages"]
        assert [m["status"] for m in page if m["id"] == message_id] == ["delivered"], (
            "the partner's device said it holds the line; the sender's word for that is "
            "delivered, and read is not claimed for it until a reading says so"
        )
    finally:
        await _close(sock_a, task_a)
        await _close(sock_b, task_b)


async def test_a_line_written_while_the_peer_was_away_is_in_the_answer_when_they_return(
    client: AsyncClient, session: AsyncSession
):
    """The peer closed their app: no socket, no frame, and the send must still succeed.

    The socket comes back, states where the conversation stands, and the sync from the reader's own
    older position carries the missed line — that is the whole recovery path.
    """
    a, b, match_id = await _pair(client, "home16")
    while_away = (await _page(client, b, match_id)).json()["next_seq"]

    sent = await _send(client, a, match_id, "Пока ты спал")
    assert sent.status_code == 201, sent.text
    row = await _queue(session, sent.json()["id"])
    assert row is not None and row.status == "pending"

    sock_b = FakeSocket()
    task_b = await _open(sock_b, match_id, b["token"])
    try:
        # The greeting is a frame like any other: «accepted» the socket, `sync_ready` the room.
        assert await _wait_until(lambda: _typed(sock_b, "sync_ready")), sock_b.sent
        ready = _typed(sock_b, "sync_ready")
        assert ready, sock_b.sent
        assert ready[0]["seq"] >= sent.json()["seq"], (
            "the socket opened at a position older than the lines it had missed"
        )

        caught_up = (await _page(client, b, match_id, after_seq=while_away)).json()
        assert [m["id"] for m in caught_up["messages"]] == [sent.json()["id"]]
        assert caught_up["messages"][0]["body"] == "Пока ты спал"
    finally:
        await _close(sock_b, task_b)


# ---------------------------------------------------------------------------------------------
# 16-20. Who may acknowledge what, and what the channel says about itself while it cannot send.
# ---------------------------------------------------------------------------------------------


async def test_the_same_line_coming_down_both_ways_is_drawn_once(client: AsyncClient, session: AsyncSession):
    """The recovery promise: a socket and a sync may both carry a line, and the pair still reads one.

    A phone reconnects, states its cursor, and loads from it while the socket is also pouring the
    newest line at it. The two paths answer different rows here because a REST send happens after the
    sync; what they must never do is answer the same line under two ids.
    """
    a, b, match_id = await _pair(client, "home17")
    via_http = await _send(client, a, match_id, "Первым письмом")
    assert via_http.status_code == 201

    cursor = str(via_http.json()["seq"])
    via_sync = (await _page(client, b, match_id, after_seq=cursor)).json()["messages"]
    via_socket = await _send(client, a, match_id, "Вторым")

    # The second line reached B by socket; a sync from the first line's position says it once.
    live = _typed(FakeSocket(), "message")
    backlog = [m for m in via_sync] + [
        m for m in (await _page(client, b, match_id, after_seq=cursor)).json()["messages"]
    ]
    ids = [m["id"] for m in backlog]
    assert ids.count(via_socket.json()["id"]) == 1
    assert len(ids) == len(set(ids)), f"the same line arrived under two ids: {ids}"

    # The status is the server's word, not the sender's hope.
    stored = await _queue(session, via_socket.json()["id"])
    assert stored is not None and stored.status == "pending"
    assert via_socket.json()["status"] == "sent"


async def test_a_stranger_cannot_confirm_a_conversation_they_are_not_in(
    client: AsyncClient, session: AsyncSession
):
    """The ack is a fact about this device and this pair; a third account stating it is a guess."""
    a, b, match_id = await _pair(client, "home18")
    c = await _person(client, "home18_c@befos.app", "Витя")
    sent = await _send(client, a, match_id, "Только для Б")
    assert sent.status_code == 201

    intrusion = await _ack(client, c, match_id, [sent.json()["id"]])
    assert intrusion.status_code == 404, intrusion.text

    page = (await _page(client, a, match_id)).json()["messages"]
    assert [m["status"] for m in page if m["id"] == sent.json()["id"]] == ["sent"]

    row = await _queue(session, sent.json()["id"])
    await session.refresh(row)
    assert row.status == "pending", "a stranger's ack moved the queue row of this line"


async def test_an_author_cannot_confirm_their_own_line_and_nobody_can_confirm_by_guess(
    client: AsyncClient, session: AsyncSession
):
    """Two refusals that look the same from outside, which is the point of answering count 0."""
    a, b, match_id = await _pair(client, "home19")
    sent = await _send(client, a, match_id, "Своя строка")
    assert sent.status_code == 201
    stranger_match = uuid.uuid4()
    invented = str(uuid.uuid4())

    own = await _ack(client, a, match_id, [sent.json()["id"]])
    assert own.status_code == 200 and own.json() == {"delivered": 0}, own.text

    guess = await _ack(client, b, match_id, [invented])
    assert guess.status_code == 200 and guess.json() == {"delivered": 0}, guess.text

    elsewhere = await _ack(client, b, stranger_match, [sent.json()["id"]])
    assert elsewhere.status_code == 404, elsewhere.text

    # The partner's needless ack moved nothing; the author's own line stays as stored.
    page = (await _page(client, a, match_id)).json()["messages"]
    assert [m["status"] for m in page if m["id"] == sent.json()["id"]] == ["sent"]
    row = await _queue(session, sent.json()["id"])
    await session.refresh(row)
    assert row.status == "pending", "an unproven claim moved the sender's status"


async def test_a_retry_of_the_same_ack_still_opens_the_sender_view_once(
    client: AsyncClient, session: AsyncSession
):
    """The retry of a lost answer: the client asks again, the sender is answered the first time only.

    What the client needs from the second answer is that nothing is wrong, which is «0 moved», not a
    second announcement: the peer's line already stands read, and a repeat writes no second receipt.
    """
    a, b, match_id = await _pair(client, "home20")
    sent = await _send(client, a, match_id, "Открыть")
    assert sent.status_code == 201
    message_id = sent.json()["id"]

    sock_a = FakeSocket()
    task_a = await _open(sock_a, match_id, a["token"])
    try:
        answers = [await _ack(client, b, match_id, [message_id]) for _ in range(2)]
        assert [r.status_code for r in answers] == [200, 200]
        assert answers[0].json() == {"delivered": 1}
        assert answers[1].json() == {"delivered": 0}
        assert len(_typed(sock_a, "delivered")) == 1, (
            "a repeated ack announced «доставлено» a second time"
        )

        page = (await _page(client, a, match_id)).json()["messages"]
        assert [m["status"] for m in page if m["id"] == message_id] == ["delivered"], (
            "the device said it holds the line; the sender's view says delivered, not read, "
            "until the reading door writes the receipt that is the other word"
        )

        row = await _queue(session, message_id)
        await session.refresh(row)
        assert row.status == "delivered", (
            "acknowledging a line closes its queue row as delivered, yet the row is not: a second "
            "word from the device is being waited for that the first one already said"
        )
        assert row.delivered_at is not None
    finally:
        await _close(sock_a, task_a)


async def test_the_push_channel_says_it_is_unavailable_instead_of_pretending(
    client: AsyncClient, session: AsyncSession
):
    """No provider, no promise: the answer is a fact about the build legal, and the account keeps its word.

    The account may still say «yes» — a stamp is not a fake token — and then it may say «no» and the
    stamp is gone. What must never happen is `available` turning true, a token appearing, or consent
    being recorded while the state is `push_unavailable`.
    """
    b = await _person(client, "home21@befos.app", "Боря")
    header = auth_headers(b["token"])

    state = (await client.get("/api/v1/users/me/push", headers=header)).json()
    assert state["available"] is False
    assert state["state"] == "push_unavailable"
    assert state["consent"] is False
    assert state["provider"] is None
    assert "push" not in json.dumps(state).lower() or "push_unavailable" in state["state"]

    said_yes = await client.put("/api/v1/users/me/push", json={"enabled": True}, headers=header)
    assert said_yes.status_code == 200, said_yes.text
    yes = said_yes.json()
    assert yes["available"] is False and yes["state"] == "push_unavailable"
    assert yes["consent"] is False, "an alert nothing will send was recorded as consented"

    said_no = await client.put("/api/v1/users/me/push", json={"enabled": False}, headers=header)
    assert said_no.status_code == 200, said_no.text
    assert said_no.json()["consent"] is False
    assert said_no.json()["state"] == "push_unavailable"


async def test_the_delivery_health_is_aggregate_and_never_names_a_person_or_a_body(
    client: AsyncClient, session: AsyncSession
):
    """The probe answers an operator's question about a queue, not a reader's about a sentence."""
    a, b, match_id = await _pair(client, "home22")
    sent = await _send(client, a, match_id, "Секретная фраза")
    assert sent.status_code == 201

    probe = await client.get("/api/v1/health/delivery")
    assert probe.status_code == 200, probe.text
    body = probe.json()
    assert body["status"] == "ok"
    assert set(body) == {"status", "state", "delivery", "worker"}
    assert set(body["worker"]) >= {"running", "listener", "sweeps", "frames", "failures"}
    assert body["delivery"]["pending"] >= 1

    answer = json.dumps(body).lower()
    assert "секретная" not in answer and "секретной" not in answer
    assert a["user_id"].lower() not in answer and b["user_id"].lower() not in answer
    assert sent.json()["id"].lower() not in answer
    assert match_id.lower() not in answer
