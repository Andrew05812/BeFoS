"""Stage 137: the second live client — a real WebSocket peer for the message-status scenario.

Client A is the Android app on the AVD; this is client B: its own account, its own socket to the
same match, and the three REST doors its own installation uses (`delivered`, `read`, `messages`).
Every frame B receives is written to `stage137_ws_b.log` with a timestamp, so the question
"did the event even leave the server" has an answer that is not somebody's memory.

    python stage137_client_b.py listen         # hold the socket open, log frames (background)
    python stage137_client_b.py status          # what the server says about every line
    python stage137_client_b.py send <text>     # B writes a line
    python stage137_client_b.py delivered       # B acknowledges the lines it holds
    python stage137_client_b.py read           # B marks the conversation read
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import websockets

BASE = "http://127.0.0.1:8100/api/v1"
# The socket router is mounted without the /api/v1 prefix (main.py:71), unlike every REST route.
WS = "ws://127.0.0.1:8100/ws/chat/{match}?token={token}"
MATCH = "39ececeb-bcb2-4661-b45b-92bbfa17b5e5"
# The pair's account comes from the caller, not from this file: the repository is public, and the
# stage document names its two clients only as A and B. Same shape as E2E_BASE and friends.
B_ACCOUNT = {
    "email": os.environ.get("STAGE137_B_EMAIL", ""),
    "password": os.environ.get("STAGE137_B_PASSWORD", ""),
}
LOG = Path(__file__).resolve().parent / "stage137_ws_b.log"


def log(line: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} UTC | {line}\n")
    print(f"{stamp} | {line}")


def session() -> tuple[httpx.Client, dict]:
    if not B_ACCOUNT["email"] or not B_ACCOUNT["password"]:
        raise SystemExit(
            "STAGE137_B_EMAIL and STAGE137_B_PASSWORD name the second test account; "
            "set them to the pair's stand credentials before running a step."
        )
    client = httpx.Client(base_url=BASE, timeout=30)
    login = client.post("/auth/login", json=B_ACCOUNT)
    login.raise_for_status()
    return client, {"Authorization": "Bearer " + login.json()["tokens"]["access_token"]}


def own_view(client: httpx.Client, headers: dict) -> list[dict]:
    rows = client.get(f"/matches/{MATCH}/messages", headers=headers).json()["messages"]
    return rows


async def listen(token: str) -> None:
    url = WS.format(match=MATCH, token=token)
    log(f"B socket dialing {url.split('?')[0]}")
    while True:
        try:
            async with websockets.connect(url, open_timeout=10) as sock:
                log("B socket OPEN")
                async for frame in sock:
                    text = frame if isinstance(frame, str) else frame.decode("utf-8", "replace")
                    try:
                        payload = json.loads(text)
                        kind = payload.get("type", "?")
                        brief = {k: v for k, v in payload.items() if k != "type"}
                    except Exception:
                        kind, brief = "raw", text[:120]
                    log(f"B RECEIVED type={kind} {json.dumps(brief, ensure_ascii=False)[:300]}")
        except Exception as exc:  # the log is the point: a dropped socket must be visible
            log(f"B socket down: {type(exc).__name__}: {exc}")
            await asyncio.sleep(1.5)


def main() -> None:
    step = sys.argv[1] if len(sys.argv) > 1 else "status"
    client, headers = session()
    if step == "listen":
        token = headers["Authorization"].removeprefix("Bearer ")
        try:
            asyncio.run(listen(token))
        except KeyboardInterrupt:
            pass
        return

    if step == "status":
        for row in own_view(client, headers):
            print(
                f"{row['id'][:8]} own={row.get('is_own')} status={row.get('status')} "
                f"is_read={row.get('is_read')} body={row['body'][:24]!r}"
            )
        return

    if step == "send":
        text = " ".join(sys.argv[2:]) or "stage137 line"
        made = client.post(
            f"/matches/{MATCH}/messages",
            headers=headers,
            json={"body": text, "client_msg_id": f"b-{int(datetime.now().timestamp())}"},
        )
        print("send ->", made.status_code, made.text[:120])
        return

    if step == "delivered":
        # The lines B holds: the other person's, not B's own — the door refuses the rest.
        # Ids may be handed in: `GET /messages` marks the page read on the way past, so a bare
        # fetch here would emit `read` before `delivered` and invent an order nobody lived.
        ids = sys.argv[2:] or [row["id"] for row in own_view(client, headers) if not row.get("is_own")]
        ack = client.post(
            f"/matches/{MATCH}/messages/delivered", headers=headers, json={"message_ids": ids}
        )
        print(f"delivered({len(ids)} ids) ->", ack.status_code, ack.text[:120])
        return

    if step == "read":
        first = client.post(f"/matches/{MATCH}/read", headers=headers)
        print("read ->", first.status_code, first.text[:120])
        return

    print("unknown step:", step)


if __name__ == "__main__":
    main()
