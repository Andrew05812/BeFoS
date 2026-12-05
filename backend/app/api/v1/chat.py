from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.core.database import get_session
from app.models import User
from app.schemas.schemas import MessageDeliveredIn, MessageIn, MessageOut, MessagePage
from app.services.chat_service import ChatService, message_frame
from app.services.delivery_service import note_framed
from app.websocket.manager import manager

router = APIRouter(prefix="/matches", tags=["chat"])


@router.get("/{match_id}/messages", response_model=MessagePage)
async def get_messages(
    match_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=100),
    before_id: uuid.UUID | None = Query(default=None),
    # Stage 133. A reconnect names where it stopped rather than a time: «everything after this
    # position of the conversation». Absent is the first open, which is the paged history.
    after_seq: int | None = Query(default=None, ge=0),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ChatService(session)
    if after_seq is not None:
        data = await service.sync(match_id, current_user.id, after_seq=after_seq, limit=limit)
        return MessagePage(
            messages=[MessageOut(**m) for m in data["messages"]],
            has_more=data["has_more"],
            next_seq=data["next_seq"],
        )
    data = await service.history(match_id, current_user.id, limit=limit, before_id=before_id)
    if data["marked_read"]:
        # The reader consumed the backlog by opening the chat, so the receipt has to go out
        # from here — the follow-up POST /read marks nothing new and stays silent. Same shape
        # and same exclusion as the explicit endpoint, so the reader's own socket is not told
        # to mark its own messages read.
        await manager.broadcast_to_match(
            match_id, {"type": "read", "user_id": str(current_user.id)},
            exclude_user=current_user.id,
        )
    return MessagePage(
        messages=[MessageOut(**m) for m in data["messages"]],
        has_more=data["has_more"],
        next_seq=data["next_seq"],
    )


@router.post("/{match_id}/messages", response_model=MessageOut, status_code=201)
async def send_message(
    match_id: uuid.UUID,
    payload: MessageIn,
    response: Response,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ChatService(session)
    msg, created = await service.send(
        match_id, current_user.id, payload.body, payload.client_msg_id
    )
    if not created:
        # The retry of a send that did land: the peer already has this message, so the
        # honest answer is the stored row with 200 and no second broadcast.
        response.status_code = 200
        return MessageOut(**msg)
    # REST sends must reach open sockets too, otherwise the peer only sees
    # the message after a history reload. The frame is the one the socket sends and the
    # accepted hour sends, so a pair reading a live line cannot tell doors apart. The queue
    # row is marked first: this request is the frame, and the sweep must not repeat it.
    await note_framed(match_id, uuid.UUID(msg["id"]))
    await manager.broadcast_to_match(match_id, message_frame(msg))
    return MessageOut(**msg)


@router.delete("/{match_id}/messages/{message_id}", status_code=204)
async def recall_message(
    match_id: uuid.UUID,
    message_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ChatService(session)
    await service.recall(match_id, current_user.id, message_id)
    # The line has to leave the screen that is already open, not only the page the next reload
    # brings. Both ends get the frame: the pair's other socket drops the sentence, and a second
    # device of the person who tapped finds the same empty place it just made.
    await manager.broadcast_to_match(
        match_id,
        {"type": "message_recalled", "match_id": str(match_id), "message_id": str(message_id)},
    )
    return None


@router.post("/{match_id}/messages/delivered", status_code=200)
async def mark_delivered(
    match_id: uuid.UUID,
    payload: MessageDeliveredIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """The recipient's device says it holds these lines.

    This is the only door to `delivered`: a frame written to a socket says nothing about whether a
    phone kept it, so the sender's «доставлено» waits for this answer from the other person's
    installation. It is idempotent — repeating the batch answers `delivered: 0` — and it is silent
    about ids that are not the caller's to acknowledge (their own line, a recalled one, one from
    another conversation), which is the same 404 the chat gives everywhere. The sender is told only
    about the ids this call actually moved.
    """
    service = ChatService(session)
    changed = await service.mark_delivered(match_id, current_user.id, payload.message_ids)
    if changed:
        await manager.broadcast_to_match(
            match_id,
            {
                "type": "delivered",
                "match_id": str(match_id),
                "user_id": str(current_user.id),
                "message_ids": changed,
            },
            exclude_user=current_user.id,
        )
    return {"delivered": len(changed)}


@router.post("/{match_id}/read", status_code=200)
async def mark_read(
    match_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ChatService(session)
    count = await service.mark_read(match_id, current_user.id)
    if count:
        await manager.broadcast_to_match(
            match_id, {"type": "read", "user_id": str(current_user.id)},
            exclude_user=current_user.id,
        )
    return {"marked_read": count}
