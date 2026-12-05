from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from fastapi import WebSocket, status

from app.core import metrics
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class Connection:
    websocket: WebSocket
    user_id: uuid.UUID


class ConnectionManager:
    """Tracks active WebSocket connections grouped by match id."""

    def __init__(self) -> None:
        self._rooms: dict[uuid.UUID, list[Connection]] = {}

    async def connect(self, match_id: uuid.UUID, websocket: WebSocket, user_id: uuid.UUID) -> None:
        await websocket.accept()
        self._rooms.setdefault(match_id, []).append(Connection(websocket, user_id))
        metrics.add_gauge("befos_ws_connections_active", 1)
        metrics.inc("befos_ws_connections_total")
        logger.info("WS connected match=%s user=%s", match_id, user_id)

    def disconnect(self, match_id: uuid.UUID, websocket: WebSocket) -> None:
        room = self._rooms.get(match_id)
        if not room:
            return
        leaving = next((c for c in room if c.websocket is websocket), None)
        self._rooms[match_id] = [c for c in room if c.websocket is not websocket]
        if not self._rooms[match_id]:
            self._rooms.pop(match_id, None)
        if leaving is not None:
            metrics.add_gauge("befos_ws_connections_active", -1)
        logger.info(
            "WS disconnected match=%s user=%s watching_left=%d",
            match_id,
            getattr(leaving, "user_id", "unknown"),
            len(self._rooms.get(match_id, [])),
        )

    async def close_room(self, match_id: uuid.UUID) -> None:
        """End every socket for a pair that no longer exists.

        A block or a deletion removes the match row; the open sockets would otherwise
        keep reporting a live connection into a conversation that can no longer hold a
        message, and the client has no way to find that out.
        """
        closed = self._rooms.pop(match_id, [])
        for conn in closed:
            try:
                await conn.websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            except Exception:  # pragma: no cover - the socket is already going away
                logger.debug("WS close failed match=%s", match_id, exc_info=True)
        if closed:
            metrics.add_gauge("befos_ws_connections_active", -len(closed))
        logger.info("WS room closed match=%s", match_id)

    async def broadcast_to_match(
        self,
        match_id: uuid.UUID,
        payload: dict,
        *,
        exclude: WebSocket | None = None,
        exclude_user: uuid.UUID | None = None,
    ) -> None:
        """Fan out to a match room.

        `exclude` drops one socket (the actor's own WS connection); `exclude_user`
        drops every socket of a user, which is what a REST-triggered receipt needs —
        the actor's REST call has no socket identity, but their own client must not
        be told "read" about a read they just performed.
        """
        room = list(self._rooms.get(match_id, []))
        for conn in room:
            if exclude is not None and conn.websocket is exclude:
                continue
            if exclude_user is not None and conn.user_id == exclude_user:
                continue
            try:
                await conn.websocket.send_json(payload)
            except Exception:  # pragma: no cover - network hiccup
                metrics.inc("befos_ws_send_failures_total")
                logger.warning("WS send failed match=%s", match_id, exc_info=True)
                self.disconnect(match_id, conn.websocket)

    async def send_to_user(
        self, user_id: uuid.UUID, payload: dict, *, match_id: uuid.UUID | None = None
    ) -> int:
        """Deliver one frame to every socket a person holds here; answer how many it reached.

        The outbox worker has no socket of its own to speak down: it is told a recipient, and this is
        where that recipient is looked up. A person on a phone and a tablet holds two connections and
        is owed the frame on both — marking it delivered on one says nothing about the other. Zero is
        a normal answer, and means only «not here», never «not stored»: the line waits in the database
        for this person's next sync, which is why delivery does not depend on this call succeeding.
        """
        rooms = [match_id] if match_id is not None else list(self._rooms)
        sent = 0
        for room_id in rooms:
            for conn in list(self._rooms.get(room_id, [])):
                if conn.user_id != user_id:
                    continue
                try:
                    await conn.websocket.send_json(payload)
                    sent += 1
                except Exception as exc:  # pragma: no cover - network hiccup
                    metrics.inc("befos_ws_send_failures_total")
                    logger.warning("WS send failed match=%s", room_id, exc_info=True)
                    self.disconnect(room_id, conn.websocket)
        return sent

    def is_watching(self, match_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Whether this process holds a socket of this person in this pair, this instant.

        The queue row is written without asking this question, and must be: a frame is only ever how
        a waiting socket hears sooner. The question is asked here, by the worker, to choose between a
        frame now and a row for that person's next sync — never to decide whether to store anything.
        """
        return any(conn.user_id == user_id for conn in self._rooms.get(match_id, []))

    async def send_personal(self, websocket: WebSocket, payload: dict) -> None:
        try:
            await websocket.send_json(payload)
        except Exception:  # pragma: no cover
            metrics.inc("befos_ws_send_failures_total")
            logger.warning("WS personal send failed", exc_info=True)

    def presence(self, match_id: uuid.UUID) -> set[uuid.UUID]:
        return {c.user_id for c in self._rooms.get(match_id, [])}


manager = ConnectionManager()
