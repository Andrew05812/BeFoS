"""Real end-to-end journey against the running Docker backend (localhost:8000).

Exercises the full BeFoS value chain with two fresh users who mutually like each
other so a real match + chat + recommendations flow is produced. A third account is
created, given the moderator role the way the operator does it, and used to walk one
complaint from the tap that writes it to the decision that closes it. One of the two also
replaces its own word on the live server, so the erasure of the sessions that word opened is
measured rather than assumed. Every step asserts on live backend data; nothing is mocked or
hardcoded. All three accounts are
deleted at the end, so a run leaves no probe rows in the development database.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
import websockets  # comes with uvicorn[standard], the same server that answers here

# The compose stand is the default; E2E_BASE/E2E_WS_BASE/E2E_ROOT let the same journey point at a
# local uvicorn when the published port belongs to another project (the journey never touches that
# project's containers).
ROOT = os.environ.get("E2E_ROOT", "http://localhost:8000").rstrip("/")
BASE = os.environ.get("E2E_BASE", f"{ROOT}/api/v1").rstrip("/")
WS_BASE = os.environ.get("E2E_WS_BASE", "ws://localhost:8000").rstrip("/")
results: list[tuple[bool, str]] = []

# The four words the map splits its sections on, and the two units a node's sentence can be written
# in. A scale value («0.90») in an explanation the canvas prints as a percent is the defect stage 75
# found on the live pair, so the journey reads the document with the same eyes the screen does.
_CONNECTIONS = {"harmony", "complementarity", "discussion", "unknown"}
_SCALE_VALUE = re.compile(r"\d+[.,]\d+")

# Stage 131: the letters the product writes, and the mailbox they land in. The stack is the compose
# one, so the outbox volume is read out of its backend container; a deployment that mounts a host
# directory names it in E2E_OUTBOX_DIR and this pull steps aside.
CONFIRM_SUBJECT = "Подтверждение адреса BeFoS"
RESET_SUBJECT = "Код восстановления BeFoS"
_CODE_IN_LETTER = re.compile(r"\b[0-9A-HJ-NP-Z]{4}(?:-[0-9A-HJ-NP-Z]{4}){2}\b")
CONSENT_VERSION = "1"
MAILBOX = Path(
    os.environ.get("E2E_OUTBOX_DIR", str(Path(__file__).resolve().parent / "outbox"))
)
COMPOSE_FILE = Path(
    os.environ.get("E2E_COMPOSE_FILE", str(Path(__file__).resolve().parent.parent / "docker-compose.yml"))
)


def _pull_mailbox() -> None:
    if os.environ.get("E2E_OUTBOX_DIR"):
        return
    MAILBOX.mkdir(parents=True, exist_ok=True)
    try:
        ident = subprocess.check_output(
            ["docker", "compose", "-f", str(COMPOSE_FILE), "ps", "-q", "backend"],
            text=True,
            timeout=30,
        ).strip()
        if ident:
            subprocess.run(
                ["docker", "cp", f"{ident}:/app/outbox/.", str(MAILBOX)],
                check=False,
                capture_output=True,
                timeout=30,
            )
    except (OSError, subprocess.SubprocessError):
        pass


def letter_code(address: str, subject: str) -> str:
    """The code printed in the newest letter of this kind to this mailbox."""
    _pull_mailbox()
    letters = sorted(
        MAILBOX.glob("*.eml"), key=lambda path: path.stat().st_mtime_ns, reverse=True
    )
    for letter in letters:
        body = letter.read_text(encoding="utf-8")
        if subject in body and f"to: {address}".lower() in body.lower():
            found = _CODE_IN_LETTER.search(body)
            if found:
                return found.group(0).replace("-", "")
    raise AssertionError(f"no {subject!r} letter for {address} in {MAILBOX}")


def letter_count(address: str, subject: str) -> int:
    _pull_mailbox()
    total = 0
    for letter in MAILBOX.glob("*.eml"):
        body = letter.read_text(encoding="utf-8").lower()
        if subject.lower() in body and f"to: {address}".lower() in body:
            total += 1
    return total


def pace(seconds: float = 60.0) -> None:
    """Let the product's own window pass before the next stretch of the walk.

    The limiter counts a minute per address — stage 46 measured whose address it takes — and one
    script is one address doing a whole tour in a few seconds, a density nobody on a phone produces.
    The walk waits rather than asking the container to lift the rule it is meant to keep, so a 429
    in these logs stays a defect and never an artefact of the harness.
    """
    time.sleep(seconds)


def check(ok: bool, label: str, extra: str = "") -> None:
    results.append((ok, label))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {label}{(' :: ' + extra) if extra else ''}")
    if not ok:
        # keep going to surface all failures, but remember we failed
        pass


class Peer:
    """One end of the chat as the app sees it: a socket plus frames nobody asked for yet.

    Realtime delivers presence, typing and receipts in no order the test can predict, so
    a frame that is not the one being waited for is parked instead of dropped — dropping
    it would make the next check fail for the wrong reason.
    """

    def __init__(self, ws) -> None:
        self.ws = ws
        self.parked: list[dict] = []

    async def next(self, kind: str, timeout: float = 2.0, **wanted) -> dict | None:
        for index, frame in enumerate(self.parked):
            if frame.get("type") == kind and all(frame.get(k) == v for k, v in wanted.items()):
                return self.parked.pop(index)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                raw = await asyncio.wait_for(self.ws.recv(), remaining)
            except (asyncio.TimeoutError, TimeoutError):
                return None
            except websockets.exceptions.ConnectionClosed:
                # The room ending is an answer to the question "did this frame arrive";
                # it must fail the check, not the whole journey.
                return None
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            if frame.get("type") == kind and all(frame.get(k) == v for k, v in wanted.items()):
                return frame
            self.parked.append(frame)

    async def nothing(self, kind: str, seconds: float = 1.0, **wanted) -> bool:
        return await self.next(kind, seconds, **wanted) is None


async def _refusal(uri: str) -> str:
    """Why this socket did not open, or 'accepted' when it did."""
    try:
        async with websockets.connect(uri, open_timeout=5):
            return "accepted"
    except websockets.exceptions.InvalidStatus as exc:
        return f"handshake {exc.response.status_code}"
    except websockets.exceptions.ConnectionClosed as exc:
        return f"closed {getattr(exc.rcvd, 'code', 'unknown')}"


def socket_refused(uri: str) -> str:
    return asyncio.run(_refusal(uri))


def realtime(match_id: str, uid_a: str, uid_b: str, tok_a: str, tok_b: str, stranger_tok: str, c: httpx.Client) -> None:
    """Ask the live socket what the REST history already confirmed.

    REST proves the row exists. Only a socket proves that the second client is told about
    it without refetching, that a retried send does not appear twice, and that a token
    whose owner no longer belongs to the pair gets no room.
    """
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    async def drive() -> None:
        uri_a = f"{WS_BASE}/ws/chat/{match_id}?token={tok_a}"
        uri_b = f"{WS_BASE}/ws/chat/{match_id}?token={tok_b}"
        async with websockets.connect(uri_a, open_timeout=5) as ws_a, websockets.connect(uri_b, open_timeout=5) as ws_b:
            a, b = Peer(ws_a), Peer(ws_b)

            seen = await b.next("presence", user_id=uid_a)
            check(seen is not None and seen.get("online") is True, "B is told A came online", str(seen))
            seen = await a.next("presence", user_id=uid_b)
            check(seen is not None and seen.get("online") is True, "A is told B came online", str(seen))

            reuse = "e2e-retry-1"
            body = "Привет по сокету."
            frame = {"type": "message", "body": body, "client_msg_id": reuse}
            await ws_a.send(json.dumps(frame))
            inbound = await b.next("message", body=body)
            check(inbound is not None, "a socket send reaches the peer without a reload", str(inbound))
            ack = await a.next("message", body=body)
            same_id = inbound is not None and ack is not None and ack.get("id") == inbound.get("id")
            check(same_id, "the sender is answered with the stored id", str(ack))

            await ws_a.send(json.dumps(frame))
            replayed = await a.next("message", id=(inbound or {}).get("id"))
            check(replayed is not None, "a retried send is answered under the same id", str(replayed))
            quiet = await b.nothing("message")
            check(quiet, "a retried send is not shown to the peer twice")

            await ws_a.send("this is not json")
            err = await a.next("error")
            check(err is not None, "a malformed frame is answered, not fatal", str(err))

            await ws_a.send(json.dumps({"type": "typing", "typing": True}))
            typing = await b.next("typing", user_id=uid_a, typing=True)
            check(typing is not None and await a.nothing("error", 0.6) is True,
                  "the socket survives it and relays typing", str(typing))

            rest = c.post(f"{BASE}/matches/{match_id}/messages", headers=hb,
                          json={"body": "Отправлено по REST."})
            delivered = await a.next("message", body="Отправлено по REST.")
            check(rest.status_code in (200, 201) and delivered is not None,
                  "a REST send is relayed into the open room", str(delivered))

            await ws_b.send(json.dumps({"type": "read"}))
            receipt = await a.next("read", user_id=uid_b)
            read_back = [m for m in c.get(f"{BASE}/matches/{match_id}/messages", headers=ha,
                                          params={"limit": 50}).json()["messages"] if m["is_own"]]
            check(receipt is not None and all(m["is_read"] for m in read_back),
                  "a socket read is both shown and stored", str(receipt))

        refused = await _refusal(f"{WS_BASE}/ws/chat/{match_id}?token={stranger_tok}")
        check(refused != "accepted", "a stranger holding a valid token gets no room", refused)
        refused = await _refusal(f"{WS_BASE}/ws/chat/{match_id}?token=not-a-token")
        check(refused != "accepted", "a token that does not verify gets no room", refused)

    try:
        asyncio.run(drive())
    except Exception as exc:  # a socket that will not open is a failure, not a traceback
        check(False, "both members hold a socket on the pair", f"{type(exc).__name__}: {exc}")


def a_typed_line_is_taken_back(match_id: str, uid_a: str, uid_b: str,
                               tok_a: str, tok_b: str, c: httpx.Client) -> None:
    """Ask the live pair whether a sentence can be unsaid, and by whom.

    REST answers for the row and the history answers for the page, but neither proves what the
    second phone sees at the moment the words disappear from it. So both halves sit open on a socket
    while the walk erases a line, and every step is read back from both histories: a line that comes
    back on a reload, an erasure that reaches only the device that asked for it, and a refusal that
    quietly took the row anyway all fail here rather than on a phone.

    The authorisation is the part a client cannot be trusted with. The route says the same sentence
    for a line that is not the caller's own and an id that never was, so the walk presses on that
    sameness from the partner's side and checks the line it refused is still there in both reads — a
    refusal that erased is exactly the bug that looks like a success on the screen that asked.
    """
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    def lines(headers: dict) -> list[dict]:
        return c.get(f"{BASE}/matches/{match_id}/messages", headers=headers).json()["messages"]

    async def drive() -> None:
        uri_a = f"{WS_BASE}/ws/chat/{match_id}?token={tok_a}"
        uri_b = f"{WS_BASE}/ws/chat/{match_id}?token={tok_b}"
        async with websockets.connect(uri_a, open_timeout=5) as ws_a, websockets.connect(uri_b, open_timeout=5) as ws_b:
            a, b = Peer(ws_a), Peer(ws_b)

            sent = c.post(f"{BASE}/matches/{match_id}/messages", headers=ha,
                          json={"body": "Это я напишу и заберу."})
            check(sent.status_code in (200, 201), "A types a line", str(sent.status_code))
            line_id = sent.json().get("id")
            seen_by_b = await b.next("message", id=line_id)
            check(seen_by_b is not None, "the partner's open screen has the line", str(seen_by_b))

            partner_lines = [m for m in lines(hb) if m["is_own"]]
            check(bool(partner_lines), "the partner has a line of their own for this to be about",
                  str(len(partner_lines)))
            foreign = c.delete(f"{BASE}/matches/{match_id}/messages/"
                               f"{partner_lines[-1]['id'] if partner_lines else 'no-line'}", headers=ha)
            check(foreign.status_code == 404,
                  "a line is not taken back by the half who did not type it", str(foreign.status_code))
            check(line_id in [m["id"] for m in lines(ha)], "the refusal left the row alone", str(line_id))
            check(await b.nothing("message_recalled", 0.6) is True,
                  "and said nothing about it to the open screen")

            erased = c.delete(f"{BASE}/matches/{match_id}/messages/{line_id}", headers=ha)
            check(erased.status_code == 204 and erased.content == b"",
                  "A takes its own line back", str(erased.status_code))

            frame = await b.next("message_recalled", message_id=line_id)
            check(frame is not None, "the other device is told without a reload", str(frame))

            after = [m["id"] for m in lines(ha)], [m["id"] for m in lines(hb)]
            check(all(line_id not in ids for ids in after), "neither history carries the line any more",
                  str([len(ids) for ids in after]))
            again = c.delete(f"{BASE}/matches/{match_id}/messages/{line_id}", headers=ha)
            check(again.status_code == 404, "the second erasure is a refusal, not a second removal",
                  str(again.status_code))

            still_there = c.post(f"{BASE}/matches/{match_id}/messages", headers=ha,
                                 json={"body": "Эта строка остаётся."})
            kept_id = still_there.json().get("id")
            check(still_there.status_code in (200, 201) and kept_id in [m["id"] for m in lines(hb)],
                  "the thread the erasure went through still writes and reads",
                  f"{still_there.status_code}/{len(lines(hb))}")

    try:
        asyncio.run(drive())
    except Exception as exc:  # a socket that will not open is a failure, not a traceback
        check(False, "both members hold a socket while the line is erased", f"{type(exc).__name__}: {exc}")


def agreed_hour_reaches_the_chat(match_id: str, tok_a: str, tok_b: str, activity_id: int,
                                 title: str, first: str, moved: str, c: httpx.Client) -> None:
    """Ask the live pair whether the hour they land on is said in their conversation.

    A card answers the tap and a stored row answers the page reload; only a second client proves the
    conversation itself carries the plan. So the half that names the hour and the half that agrees
    are driven over REST while the other screen sits open on a socket, and every step is read back
    from both histories: a proposal that speaks too early, an agreement that arrives twice, a promise
    that moved without the chat being told about it, and an old hour that keeps posing as current all
    fail here rather than on a phone.

    The last two checks ask the question the plan entity exists to answer: the line in the chat and
    the row in each half's list of plans have to be the same arrangement, named by the same id. Two
    screens that each kept their own copy of a pair's plan would pass every check above.

    Stage 106 added the second half of that question, so this walk asks it too: the pair's own two
    words — where they meet and what they wrote about it — leave the card over PATCH /plans/{id} and
    have to reach the same three places the hour reaches. The live server answers them one at a time,
    so the walk is where the rule «a field left out is a field left alone», the erasure flag, the
    silent no-op and the two refusals are seen as behaviour rather than as a schema. A place that only
    ever lived in the phone that typed it fails here.

    Stage 107 asks whose word each of those answers is, and a stored row cannot answer that on its
    own: the pair's plan is read by two screens and written by two people, so the walk has both halves
    stand behind the arrangement, push it away, and take that back, reading both cards and the open
    chat after every tap. A server that let one confirmation carry the other person's answer, that
    answered for the partner, that wrote the same refusal twice into the conversation, or that let a
    stranger tap the plan's door, fails here rather than in one test per method.

    Stage 108 asks the same question of the rest of the plan's life, and asks it over one connection
    that is then closed: which of the two halves may put a called-off plan back on its feet, what
    happens to the hour and to both answers when either of them moves it, how a meeting becomes
    «состоялось» with no process watching the clock, what the plan's history is read as, and whether a
    half who was not connected when the change happened can still find it. Nothing here fakes a
    timestamp — the passed hour is reached by the route's own rule that a meeting may still be
    arranged for a few minutes ago, so every state the walk asserts is one an ordinary client can put
    a pair into.
    """
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}
    time_url = f"{BASE}/matches/{match_id}/recommendations/{activity_id}/time"
    accept_url = f"{time_url}/accept"

    def plan_lines(headers: dict) -> list[dict]:
        history = c.get(f"{BASE}/matches/{match_id}/messages", headers=headers).json()["messages"]
        return [m for m in history if m.get("kind") != "text"
                and (m.get("plan") or {}).get("activity_id") == activity_id]

    def plan_ids(headers: dict) -> list[str]:
        """The same history as the ids of its lines, which is what a «did the chat move» check needs.

        `history` reads its rows before it settles the reader's receipts, so the first page after the
        partner writes reports that line unread and the next one reports it read. Comparing whole rows
        therefore makes the walk fail on its own reading of a conversation nobody added a line to;
        the ids answer the question the check actually asks.
        """
        return [m["id"] for m in plan_lines(headers)]

    async def drive() -> None:
        uri_b = f"{WS_BASE}/ws/chat/{match_id}?token={tok_b}"
        async with websockets.connect(uri_b, open_timeout=5) as ws_b:
            b = Peer(ws_b)
            opened = plan_lines(ha)
            check([m["kind"] for m in opened] == ["plan_proposed"],
                  "A putting the idea to the pair is said in the conversation", str(opened)[:140])

            # Stage 107's first question, before either half has an hour to agree on: the idea went
            # into the pair's chat from one person, so the other half is the one the plan is being
            # asked of. A server that counted one confirmation as the pair's, or that reported
            # «ждёт подтверждения» about the person who already answered, fails on this one read —
            # both screens answer from the same row set, so each half's own word and the partner's
            # are on it together.
            asked_b = await asyncio.to_thread(
                c.get, f"{BASE}/matches/{match_id}/plans", headers=hb)
            row_b = asked_b.json()["plans"][0]
            check(row_b["my_decision"] == "pending"
                  and row_b["partner_decision"] == "joined"
                  and row_b["needs_my_answer"] is True and row_b["status"] == "proposed",
                  "one half's confirmation is read as one half's, and asks the other",
                  f"B={row_b['my_decision']}/{row_b['needs_my_answer']} "
                  f"partner={row_b['partner_decision']}")

            proposed = await asyncio.to_thread(c.put, time_url, headers=ha, json={"when": first})
            check(proposed.status_code == 204, "A names an hour for the card", str(proposed.status_code))
            lines = plan_lines(ha)
            check(await b.nothing("message", 1.0)
                  and [m["id"] for m in lines] == [m["id"] for m in opened],
                  "one half naming an hour says nothing in the conversation yet", str(lines)[:140])

            agreed = await asyncio.to_thread(c.post, accept_url, headers=hb, json={"when": first})
            check(agreed.status_code == 204, "B agrees to the hour", str(agreed.status_code))
            frame = await b.next("message", 3.0)
            check(frame is not None and frame.get("kind") == "plan_agreed"
                  and (frame.get("plan") or {}).get("is_latest") is True,
                  "an open chat hears the agreement without a reload", str(frame)[:140])

            lines_a, lines_b = plan_lines(ha), plan_lines(hb)
            check([m["kind"] for m in lines_a] == ["plan_proposed", "plan_agreed"]
                  and [m["kind"] for m in lines_b] == ["plan_proposed", "plan_agreed"]
                  and lines_a[-1]["id"] == lines_b[-1]["id"],
                  "both screens read the same one agreement line",
                  f"{[m['kind'] for m in lines_a]}")
            plan = lines_a[-1]["plan"]
            check(plan.get("activity_title") == title and "19:00" in str(plan.get("when"))
                  and "UTC" in lines_a[-1]["body"],
                  "the line names the idea, the hour and the clock it is named in", str(plan)[:140])

            retapped = await asyncio.to_thread(c.post, accept_url, headers=hb, json={"when": first})
            check(retapped.status_code == 204 and len(plan_lines(ha)) == 2,
                  "a second agreement on the same hour says nothing twice", str(len(plan_lines(ha))))

            moved_up = await asyncio.to_thread(c.put, time_url, headers=ha, json={"when": moved})
            check(moved_up.status_code == 204, "A moves the agreed hour", str(moved_up.status_code))
            ended = await b.next("message", 3.0)
            check(ended is not None and ended.get("kind") == "plan_voided",
                  "the chat is told the promise ended", str(ended)[:140])
            asked = await b.next("message", 3.0)
            check(asked is not None and asked.get("kind") == "plan_rescheduled"
                  and "21:00" in str((asked.get("plan") or {}).get("when")),
                  "the moved hour is said as a question the other half answers", str(asked)[:140])

            landing = await asyncio.to_thread(c.post, accept_url, headers=hb, json={"when": moved})
            check(landing.status_code == 204, "B agrees to the moved hour", str(landing.status_code))
            # Read here rather than leave it: the socket answers its own half's tap, and a frame that
            # nobody takes out now is the frame the checks below would meet as «the chat moved».
            relanded = await b.next("message", 3.0)
            check(relanded is not None and relanded.get("kind") == "plan_agreed"
                  and "21:00" in str((relanded.get("plan") or {}).get("when")),
                  "the second agreement on the moved hour reaches the open chat too",
                  str(relanded)[:140])
            lines_a = plan_lines(ha)
            newest = [m for m in lines_a if (m.get("plan") or {}).get("is_latest")]
            check(len(newest) == 1 and newest[0]["kind"] == "plan_agreed"
                  and "21:00" in str(newest[0]["plan"]["when"])
                  and all(m["plan"]["is_latest"] is False for m in lines_a if m is not newest[0]),
                  "the hour they moved off stops posing as current", str(newest)[:140])

            # The chat, the card and the pair's list of plans are three screens over one arrangement,
            # so the line the chat carries has to name the plan the list answers with.
            listed = await asyncio.to_thread(
                c.get, f"{BASE}/matches/{match_id}/plans", headers=ha)
            plans = listed.json().get("plans", []) if listed.status_code == 200 else []
            check(listed.status_code == 200 and len(plans) == 1
                  and plans[0]["id"] == newest[0]["plan"]["plan_id"]
                  and plans[0]["status"] == "planned"
                  and "21:00" in str(plans[0]["starts_at"]),
                  "the arrangement the chat names is the arrangement the plan list carries",
                  str(plans)[:160])

            # The pair's profile is the fourth screen over this one arrangement, and it is the one
            # a person opens to remember what they agreed. Naming a different plan, or none, is a
            # pair told they have nothing planned while their own list says otherwise.
            prof_after = (await asyncio.to_thread(
                c.get, f"{BASE}/matches/{match_id}/profile", headers=ha)).json()
            check(prof_after["plans_total"] == 1
                  and prof_after["plan"] is not None
                  and prof_after["plan"]["plan_id"] == newest[0]["plan"]["plan_id"]
                  and prof_after["plan"]["status"] == "planned",
                  "the pair's profile names the hour they agreed", str(prof_after.get("plan"))[:140])
            mine = await asyncio.to_thread(c.get, f"{BASE}/plans", headers=hb)
            check(mine.status_code == 200
                  and [p["id"] for p in mine.json().get("plans", [])] == [plans[0]["id"]],
                  "the other half's screen of plans reaches the same one plan",
                  str(mine.json())[:160])

            # Stage 106 gave this card two words of its own. The hour above travelled over the route,
            # into the open chat and back out of the list read; the place and the note have to travel
            # exactly as far, or the pair arranges a meeting whose address lives in one phone only.
            plan_id = plans[0]["id"]
            words_url = f"{BASE}/plans/{plan_id}"
            # Stage 124 asks the question the screen of plans was built on: an arrangement the read
            # itself discovered has to stay the pair's, under one name. Before this the reader built
            # the row inside its own transaction and lost it at close, so three calls to `/plans`
            # printed three different ids for one plan and every verb carrying a printed name was
            # refused as `Plan not found` — a card the person can look at and cannot answer.
            visits = [
                (await asyncio.to_thread(
                    c.get, f"{BASE}/plans", headers=ha)).json()["plans"]
                for _ in range(2)
            ]
            opened = await asyncio.to_thread(c.get, words_url, headers=ha)
            check(len(visits[0]) == len(visits[1]) == 1
                  and visits[0][0]["id"] == visits[1][0]["id"] == plan_id
                  and opened.status_code == 200,
                  "one arrangement keeps one name across visits, and the name printed can be opened",
                  f"{[p['id'] for p in visits[0]]} detail={opened.status_code}")
            written = await asyncio.to_thread(
                c.patch, words_url, headers=ha,
                json={"place": "Кофейня у парка", "note": "Возьму зонт"},
            )
            check(written.status_code == 200
                  and written.json()["place"] == "Кофейня у парка"
                  and written.json()["note"] == "Возьму зонт",
                  "A writes the place and the note and the route answers with both",
                  str(written.text)[:160])
            said = await b.next("message", 3.0)
            check(said is not None and said.get("kind") == "plan_changed"
                  and (said.get("plan") or {}).get("plan_id") == plan_id,
                  "an open chat hears the pair's words change without a reload", str(said)[:140])
            read_by_b = await asyncio.to_thread(c.get, f"{BASE}/matches/{match_id}/plans", headers=hb)
            rows_b = read_by_b.json().get("plans", []) if read_by_b.status_code == 200 else []
            check(len(rows_b) == 1 and rows_b[0]["place"] == "Кофейня у парка"
                  and rows_b[0]["note"] == "Возьму зонт",
                  "the half that typed nothing reads the same two words", str(rows_b)[:160])

            # One field moves, the other stays: this is the rule the card's prefill depends on, and a
            # server that rewrote the untouched word would put an address in the pair's evening that
            # nobody named any more.
            one_word = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"note": "Билеты у кассы"},
            )
            check(one_word.status_code == 200
                  and one_word.json()["place"] == "Кофейня у парка"
                  and one_word.json()["note"] == "Билеты у кассы",
                  "a save that named only the note left the place where the pair put it",
                  str(one_word.text)[:160])
            # Read from the socket before moving on: a frame left parked here would answer the next
            # check's «did the chat stay silent», which is a question this pair has not asked yet.
            told = await b.next("message", 3.0)
            check(told is not None and told.get("kind") == "plan_changed",
                  "the conversation is told which word moved", str(told)[:140])

            erased = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"clear_place": True},
            )
            check(erased.status_code == 200 and erased.json()["place"] is None
                  and erased.json()["note"] == "Билеты у кассы",
                  "rubbing one word clean reaches only that word", str(erased.text)[:160])
            gone_frame = await b.next("message", 3.0)
            check(gone_frame is not None and gone_frame.get("kind") == "plan_changed",
                  "an erasure is said in the chat too, not only written to the row",
                  str(gone_frame)[:140])

            # Stage 124 gives a person one word about the plan that the pair does not share. The field
            # and its route have been in the API since stage 95 and the phone carried neither the read
            # nor the verb, so a reminder somebody wanted to keep for themselves — «взять билеты» — had
            # no door in the product. What the walk checks is the part a screen cannot fake: whose eyes
            # the word reaches, what the empty body the client builds actually does, and that a private
            # field stays out of the record both halves read.
            note_url = f"{words_url}/note"
            lines_before_note = plan_lines(ha)
            kept_word = await asyncio.to_thread(
                c.put, note_url, headers=ha, json={"note": "взять билеты у кассы"},
            )
            seen_by_a = await asyncio.to_thread(c.get, words_url, headers=ha)
            seen_by_b = await asyncio.to_thread(c.get, words_url, headers=hb)
            check(kept_word.status_code == 204
                  and seen_by_a.json()["my_note"] == "взять билеты у кассы"
                  and seen_by_b.json()["my_note"] is None
                  and seen_by_b.json()["plan"]["note"] == "Билеты у кассы"
                  and await b.nothing("message", 1.0),
                  "one half's own word is read by its author alone and said to nobody in the chat",
                  f"B={seen_by_b.json()['my_note']} shared={seen_by_b.json()['plan']['note']}")

            # The phone sends an emptied field as an absent one, because its serializer drops nulls;
            # the route has to read that shape as the erasure the person meant rather than as a field
            # left alone, or rubbing the word clean would leave it standing.
            cleared = await asyncio.to_thread(c.put, note_url, headers=ha, json={})
            after_clear = await asyncio.to_thread(c.get, words_url, headers=ha)
            check(cleared.status_code == 204 and after_clear.json()["my_note"] is None
                  and plan_lines(ha) == lines_before_note,
                  "the empty body the phone builds for an erasure erases the word and writes no line",
                  str(after_clear.json()["my_note"]))

            # A word written twice is one word: the route replaces its field, and neither the pair's
            # history nor their conversation gains anything from the retry of a lost response.
            again_word = await asyncio.to_thread(
                c.put, note_url, headers=ha, json={"note": "взять билеты у кассы"},
            )
            twice_word = await asyncio.to_thread(
                c.put, note_url, headers=ha, json={"note": "взять билеты у кассы"},
            )
            settled = await asyncio.to_thread(c.get, words_url, headers=ha)
            check(again_word.status_code == 204 and twice_word.status_code == 204
                  and settled.json()["my_note"] == "взять билеты у кассы"
                  and plan_lines(ha) == lines_before_note,
                  "the same private word written twice is one word and no new line",
                  str(settled.json()["my_note"]))
            # The ceiling the page warns at is the ceiling the route holds; a hand-built request past it
            # is refused where the client would have been stopped, and refuses without moving the plan.
            too_long = await asyncio.to_thread(
                c.put, note_url, headers=ha, json={"note": "а" * 501},
            )
            held = await asyncio.to_thread(c.get, words_url, headers=ha)
            check(too_long.status_code == 422
                  and held.json()["my_note"] == "взять билеты у кассы"
                  and plan_lines(ha) == lines_before_note,
                  "a private word past the ceiling is refused and changes nothing the plan held",
                  f"{too_long.status_code} {str(too_long.text)[:100]}")

            # A tap that moved nothing is not a write: the pair's history keeps its length and the open
            # chat stays silent, which is how a lost response being retried does not read as a change.
            before_noop = plan_lines(ha)
            again = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"note": "Билеты у кассы"},
            )
            check(again.status_code == 200 and plan_lines(ha) == before_noop
                  and await b.nothing("message", 1.0),
                  "a save that changed nothing adds no line to the conversation",
                  f"{len(before_noop)} lines")

            # The two refusals the card can meet on a live server: a word that has to be a word, and a
            # plan the pair has closed. Both answer without writing, so the row keeps what it held.
            blank = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"place": "   "},
            )
            kept = await asyncio.to_thread(
                c.get, f"{BASE}/matches/{match_id}/plans", headers=ha,
            )
            row = kept.json()["plans"][0]
            check(blank.status_code == 422 and row["place"] is None
                  and row["note"] == "Билеты у кассы",
                  "a blank place is refused and changes nothing the pair wrote",
                  f"{blank.status_code} {str(row)[:120]}")
            # Stage 107 asks the question the plan screen exists to answer, over one live server and
            # through both halves: whose word is whose. A stored row and a status column can both read
            # «подтверждена обоими» while one of the two has said they are not coming, so the walk
            # stands the second half behind the arrangement, takes that stand back away, and reads
            # both screens after every tap — the one who owes an answer, the one who gave it, and the
            # conversation in between.
            async def my_row(headers: dict) -> dict:
                page = (await asyncio.to_thread(c.get, f"{BASE}/plans", headers=headers)
                        ).json().get("plans", [])
                return next(p for p in page if p["id"] == plan_id)

            async def pair_row(headers: dict) -> dict:
                page = await asyncio.to_thread(
                    c.get, f"{BASE}/matches/{match_id}/plans", headers=headers)
                return page.json()["plans"][0]

            joined = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/accept", headers=hb
            )
            check(joined.status_code == 204
                  and (await pair_row(ha))["partner_decision"] == "joined"
                  and plan_ids(ha) == [m["id"] for m in before_noop]
                  and await b.nothing("message", 1.0),
                  "the second half standing behind the plan is read by both screens, and says "
                  "nothing the pair has not already been told", str(joined.status_code))

            refused_off = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/decline", headers=hb
            )
            said_no = await b.next("message", 3.0)
            a_still = await pair_row(ha)
            check(refused_off.status_code == 204
                  and said_no is not None and said_no.get("kind") == "plan_declined"
                  and a_still["status"] == "declined"
                  and a_still["partner_decision"] == "declined"
                  and a_still["my_decision"] == "joined"
                  and a_still["needs_my_answer"] is False,
                  "the half that confirmed can say no, and the other half's answer stays theirs",
                  str(a_still)[:160])
            ids_after_refusal = plan_ids(ha)

            repeated = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/decline", headers=hb
            )
            check(repeated.status_code == 204 and plan_ids(ha) == ids_after_refusal
                  and await b.nothing("message", 1.0),
                  "the same refusal sent twice is one answer and one line",
                  f"{len(ids_after_refusal)} lines")

            # The two doors of one person's own answer, then the same tap from the other half: a
            # refusal taken back has to return this person's word and nobody else's, and a second
            # person refusing has to leave the first one's refusal standing. Read from B's card,
            # which carries both halves, so one row answers for the pair's two screens.
            own_no = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/decline", headers=ha
            )
            both_silent = await my_row(hb)
            own_back = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/decline", headers=ha
            )
            moved_frame = await b.next("message", 3.0)
            after_back = await my_row(hb)
            check(own_no.status_code == 204
                  and both_silent["my_decision"] == both_silent["partner_decision"] == "declined"
                  and own_back.status_code == 204
                  and moved_frame is not None and moved_frame.get("kind") == "plan_changed"
                  and after_back["my_decision"] == "declined"
                  and after_back["partner_decision"] == "joined",
                  "each half moves only their own answer, and the partner's refusal outlives it",
                  f"A={after_back['partner_decision']} B={after_back['my_decision']}")

            back_on = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/decline", headers=hb
            )
            came_back = await b.next("message", 3.0)
            standing = await pair_row(ha)
            check(back_on.status_code == 204
                  and came_back is not None and came_back.get("kind") == "plan_changed"
                  and standing["status"] == "planned"
                  and standing["my_decision"] == standing["partner_decision"] == "joined"
                  and "21:00" in str(standing["starts_at"]),
                  "a refusal taken back returns the pair to the hour they stood on",
                  str(standing)[:160])

            # Nobody outside the pair holds a door into their answers. The plan id is a uuid, and a
            # stranger who guesses or steals one still gets the same answer the pair's own routes
            # give to a person who is not in the match.
            fresh = await asyncio.to_thread(
                c.post, f"{BASE}/auth/register",
                json={"email": f"e2e.answerer.{time.time_ns()}@befosmail.com",
                      "password": "Str0ngPass!23", "password_confirm": "Str0ngPass!23",
                      "consent_version": CONSENT_VERSION},
            )
            hd = {"Authorization": f"Bearer {fresh.json()['tokens']['access_token']}"}
            stranger_no = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/decline", headers=hd
            )
            stranger_yes = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/accept", headers=hd
            )
            # The chronology is the read this stage's screen exists for, and it sits behind the same
            # door as the taps: a stranger who cannot decline a plan must not be able to read what the
            # pair wrote into it.
            stranger_history = await asyncio.to_thread(
                c.get, f"{BASE}/plans/{plan_id}", headers=hd
            )
            dropped = await asyncio.to_thread(c.delete, f"{BASE}/users/me", headers=hd)
            check(stranger_no.status_code == 404 and stranger_yes.status_code == 404
                  and stranger_history.status_code == 404 and dropped.status_code == 200,
                  "a stranger has no answer to give this plan and no history to read",
                  f"{stranger_no.status_code}/{stranger_yes.status_code}/{stranger_history.status_code}")

            closed = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/cancel", headers=ha
            )
            refused = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"note": "После отмены"},
            )
            check(closed.status_code == 204 and refused.status_code == 409
                  and "closed" in refused.text,
                  "a closed plan takes no new words", str(refused.text)[:120])

            # The answer doors close on the same two states the pair's screen divides on, and the
            # refusal is the one door left open: the tap that pushed a plan away stays available over
            # a called-off plan, because closing it would leave the author holding an idea they can
            # no longer move on their own page.
            off_frame = await b.next("message", 3.0)
            check(off_frame is not None and off_frame.get("kind") == "plan_cancelled",
                  "the chat is told the plan is called off", str(off_frame)[:140])
            ids_off = plan_ids(ha)
            accept_closed = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/accept", headers=hb
            )
            restore_closed = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/decline", headers=hb
            )
            check(accept_closed.status_code == 409 and restore_closed.status_code == 409
                  and "closed" in accept_closed.text and "closed" in restore_closed.text
                  and plan_ids(ha) == ids_off and await b.nothing("message", 1.0),
                  "a closed plan takes no new answer and no refusal taken back",
                  f"{accept_closed.status_code}/{restore_closed.status_code}")

            # Stage 108 asks the other half of the lifecycle: who may put a called-off plan back on its
            # feet, what the hour does meanwhile, and how the plan becomes «состоялось» when nobody is
            # watching a background process. A cancellation belongs to the person who wrote it — the
            # other half's tap would reopen an arrangement the first one just ended and leave them
            # answering a question nobody asked them — so the walk knocks on that door from the wrong
            # hand, retries the right one, and only then takes the plan back.
            off_row = await pair_row(ha)
            wrong_hand = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/cancel", headers=hb
            )
            check(wrong_hand.status_code == 409
                  and "Only the person who called this plan off" in wrong_hand.text
                  and (await pair_row(ha))["cancelled_at"] == off_row["cancelled_at"]
                  and await b.nothing("message", 1.0),
                  "the partner cannot take back a cancellation that is not theirs",
                  str(wrong_hand.text)[:120])

            retried = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/cancel", headers=ha
            )
            check(retried.status_code == 204 and plan_ids(ha) == ids_off
                  and await b.nothing("message", 1.0),
                  "a cancellation retried is one end, not two lines", f"{len(ids_off)} lines")

            back_up = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/cancel", headers=ha
            )
            revived = await b.next("message", 3.0)
            standing_again = await pair_row(ha)
            check(back_up.status_code == 204
                  and revived is not None and revived.get("kind") == "plan_agreed"
                  and len(plan_ids(ha)) == len(ids_off) + 1
                  and standing_again["status"] == "planned"
                  and standing_again["cancelled_at"] is None
                  and "21:00" in str(standing_again["starts_at"])
                  and standing_again["my_decision"] == standing_again["partner_decision"] == "joined"
                  and standing_again["can_cancel"] is True,
                  "the half who called the plan off puts it back, and the hour comes with it",
                  str(standing_again)[:170])

            # The hour has two doors, and until this stage only the half who named an evening could walk
            # through one of them: the half who had agreed to it could not move the moment they were
            # standing on, because their own stale acceptance kept the old instant agreed. Moving the
            # hour must also cost the pair neither of their answers — they arrange a different evening,
            # they do not stop wanting the idea — so the walk moves it from the agreeing half and reads
            # both cards before the new hour is answered.
            third = moved[:11] + "22:00:00+00:00"
            mover = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/hour", headers=hb, json={"when": third}
            )
            ended_hour = await b.next("message", 3.0)
            new_question = await b.next("message", 3.0)
            asked_card = await my_row(ha)
            mover_card = await my_row(hb)
            check(mover.status_code == 204
                  and ended_hour is not None and ended_hour.get("kind") == "plan_voided"
                  and new_question is not None and new_question.get("kind") == "plan_rescheduled"
                  and asked_card["status"] == "rescheduled"
                  and asked_card["starts_at"] is None
                  and "22:00" in str(asked_card["pending_hour"])
                  and asked_card["needs_my_answer"] is True
                  and asked_card["my_decision"] == asked_card["partner_decision"] == "joined"
                  and mover_card["needs_my_answer"] is False,
                  "the half who only agreed moves the evening, and neither answer is lost",
                  "http=%s frames=%s A=%s/%s/%s/ask=%s/%s/%s B_ask=%s" % (
                      mover.status_code,
                      [frame and frame.get("kind") for frame in (ended_hour, new_question)],
                      asked_card["status"], asked_card["starts_at"], asked_card["pending_hour"],
                      asked_card["needs_my_answer"], asked_card["my_decision"],
                      asked_card["partner_decision"], mover_card["needs_my_answer"]))

            lands = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/hour/confirm", headers=ha, json={"when": third}
            )
            landed_frame = await b.next("message", 3.0)
            landed = await pair_row(ha)
            check(lands.status_code == 204
                  and landed_frame is not None and landed_frame.get("kind") == "plan_agreed"
                  and landed["status"] == "planned"
                  and "22:00" in str(landed["starts_at"]) and landed["pending_hour"] is None
                  and landed["needs_my_answer"] is False,
                  "the other half answers a moved hour from their own card", str(landed)[:160])

            # The chronology this stage's screen exists for is asked in the pair's own words: a place
            # written for the first time has to be said as a move *from* nothing, and the history the
            # plan hands back must be the conversation itself rather than a second journal that agrees
            # with it. Two readers, one list of lines, and whose word each line is differs between them.
            wrote_place = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"place": "У главного входа"},
            )
            place_frame = await b.next("message", 3.0)
            check(wrote_place.status_code == 200
                  and wrote_place.json()["place"] == "У главного входа"
                  and place_frame is not None and place_frame.get("kind") == "plan_changed"
                  and "место" in str(place_frame.get("body"))
                  and "не было" in str(place_frame.get("body"))
                  and "У главного входа" in str(place_frame.get("body")),
                  "a place named for the first time is said as a move from nothing",
                  "http=%s kind=%s names_field=%s names_both_edges=%s" % (
                      wrote_place.status_code, place_frame and place_frame.get("kind"),
                      "место" in str(place_frame and place_frame.get("body")),
                      "не было" in str(place_frame and place_frame.get("body"))
                      and "У главного входа" in str(place_frame and place_frame.get("body"))))

            as_a = (await asyncio.to_thread(c.get, words_url, headers=ha)).json()
            as_b = (await asyncio.to_thread(c.get, words_url, headers=hb)).json()
            chat = plan_lines(ha)
            check([e["id"] for e in as_a["events"]] == [m["id"] for m in chat]
                  and [e["kind"] for e in as_a["events"]] == [m["kind"] for m in chat]
                  and len([e for e in as_a["events"] if e["plan"]["is_latest"]]) == 1
                  and as_a["events"][-1]["plan"]["is_latest"] is True
                  and all(left["is_own"] != right["is_own"]
                          for left, right in zip(as_a["events"], as_b["events"]))
                  and any("место: не было" in str(e["body"]) and "У главного входа" in str(e["body"])
                          for e in as_a["events"]),
                  "the plan's history is the pair's conversation, read by both halves",
                  f"{len(as_a['events'])} events")

            # A meeting becomes «состоялось» without a process that watches the clock: an hour the clock
            # has left is derived when the row is read, and the plan is completed only once both halves
            # have said so. The walk therefore needs an hour that has already gone by, and the route
            # answers one — a pair may still arrange a meeting for fifteen minutes ago.
            past = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 120))
            to_the_past = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/hour", headers=ha, json={"when": past}
            )
            voided_again = await b.next("message", 3.0)
            asked_again = await b.next("message", 3.0)
            check(to_the_past.status_code == 204
                  and voided_again is not None and voided_again.get("kind") == "plan_voided"
                  and asked_again is not None and asked_again.get("kind") == "plan_rescheduled",
                  "the evening is moved onto an hour the clock has already left",
                  str(asked_again)[:140])
            confirm_past = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/hour/confirm", headers=hb, json={"when": past}
            )
            stood = await b.next("message", 3.0)
            out_of_time = await pair_row(ha)
            check(confirm_past.status_code == 204
                  and stood is not None and stood.get("kind") == "plan_agreed"
                  and out_of_time["status"] == "planned"
                  and out_of_time["hour_passed"] is True
                  and out_of_time["i_attended"] is False,
                  "a passed hour is named by the read, not by a process nobody ran",
                  str(out_of_time)[:170])

            first_mark = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/complete", headers=ha
            )
            half_word = await pair_row(hb)
            check(first_mark.status_code == 204 and half_word["status"] == "planned"
                  and half_word["i_attended"] is False and half_word["partner_attended"] is True
                  and await b.nothing("message", 1.0),
                  "one half's word that the meeting happened completes nobody's plan",
                  str(half_word)[:170])

            second_mark = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/complete", headers=hb
            )
            done_frame = await b.next("message", 3.0)
            meeting = await pair_row(ha)
            ids_done = plan_ids(ha)
            marked_again = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/complete", headers=ha
            )
            hour_again = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/hour", headers=ha, json={"when": third}
            )
            words_again = await asyncio.to_thread(
                c.patch, words_url, headers=ha, json={"note": "После встречи"},
            )
            answer_again = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/accept", headers=hb
            )
            cancel_again = await asyncio.to_thread(
                c.post, f"{BASE}/plans/{plan_id}/cancel", headers=ha
            )
            check(second_mark.status_code == 204
                  and done_frame is not None and done_frame.get("kind") == "plan_completed"
                  and meeting["status"] == "completed" and meeting["can_cancel"] is False
                  and marked_again.status_code == 204
                  and hour_again.status_code == 409 and "no hour left to arrange" in hour_again.text
                  and words_again.status_code == 409 and "closed" in words_again.text
                  and answer_again.status_code == 409 and "closed" in answer_again.text
                  and cancel_again.status_code == 409 and "not a plan to cancel" in cancel_again.text
                  and plan_ids(ha) == ids_done and await b.nothing("message", 1.0),
                  "a meeting both halves reported keeps its record against every door",
                  f"{hour_again.status_code}/{words_again.status_code}/{cancel_again.status_code}")

            # Taking the word back is not a second ending: the pair still stands on the moment they
            # arranged and has simply stopped claiming it happened, so the line is a change and the
            # other half's word is left alone.
            took_word = await asyncio.to_thread(
                c.delete, f"{BASE}/plans/{plan_id}/complete", headers=hb
            )
            unword = await b.next("message", 3.0)
            open_plan = await pair_row(ha)
            check(took_word.status_code == 204
                  and unword is not None and unword.get("kind") == "plan_changed"
                  and open_plan["status"] == "planned"
                  and open_plan["i_attended"] is True
                  and open_plan["partner_attended"] is False,
                  "a word taken back reopens the plan and leaves the partner's word standing",
                  str(open_plan)[:170])

        # §7's last question is asked with the socket shut. B's screen has been open on one connection
        # for the whole walk, so the walk closes it and asks whether an ordinary read of the pair's rows
        # answers the same thing the frame that was never delivered would have said.
        moved_note = await asyncio.to_thread(
            c.patch, words_url, headers=ha, json={"note": "Ждём у входа"},
        )
        quiet_row = await pair_row(hb)
        quiet_chat = plan_lines(hb)
        check(moved_note.status_code == 200
              and quiet_row["note"] == "Ждём у входа"
              and quiet_row["place"] == "У главного входа"
              and quiet_chat[-1]["kind"] == "plan_changed"
              and "Ждём у входа" in str(quiet_chat[-1]["body"])
              and "Билеты у кассы" in str(quiet_chat[-1]["body"]),
              "a half who missed the frame reads the same change from the API",
              "http=%s kind=%s old_word=%s new_word=%s place=%s" % (
                  moved_note.status_code, quiet_chat[-1]["kind"],
                  "Билеты у кассы" in str(quiet_chat[-1]["body"]),
                  "Ждём у входа" in str(quiet_chat[-1]["body"]), quiet_row["place"]))

    try:
        asyncio.run(drive())
    except Exception as exc:  # a socket that will not open is a failure, not a traceback
        check(False, "the pair's agreement is said in their conversation", f"{type(exc).__name__}: {exc}")


def restart_backend() -> bool:
    """Stop and start the process the walk is talking to, if it was told how.

    A committed line must outlive the process that wrote it: this kill is the only honest way to
    show that what a peer later reads comes from PostgreSQL and not from a worker's memory. The
    command is the operator's (``E2E_RESTART_CMD``), because how a stack restarts is its own — a
    compose file, a service manager, a shell script. Unset means the step is named as not run.
    """
    command = os.environ.get("E2E_RESTART_CMD", "").strip()
    if not command:
        print("[SKIP] 133: backend restart — E2E_RESTART_CMD is not set")
        return False
    done = subprocess.run(command, shell=True, capture_output=True, text=True)
    if done.returncode != 0:
        check(False, "133: the backend stops and starts again",
              (done.stderr or done.stdout).strip()[:200])
        return False
    for _ in range(120):
        try:
            probe = httpx.get(f"{BASE}/health", timeout=2.0)
            if probe.status_code == 200:
                check(True, "133: the backend stops and starts again")
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    check(False, "133: the backend stops and starts again", "no health answer after 120 s")
    return False


def delivery_journey(c: httpx.Client, ha: dict, hb: dict, match_id: str, stamp: str) -> None:
    """Stage 133: a stored line is owed to its recipient until that device says it holds it.

    The walk sends while the peer has no socket in the room, restarts the process that stored it,
    and then asks from the peer's own older cursor. The cursor and the statuses are the product's
    words for what happened; the walk is allowed to know nothing else.
    """
    path = f"{BASE}/matches/{match_id}/messages"
    client_id = f"e2e-133-{stamp}"
    # B's own older position, taken before A writes: the point is that a line arriving while the
    # app was closed is still carried by this cursor when the peer comes back, not a page read
    # afterwards that would naturally contain it.
    before = c.get(path, headers=hb, params={"limit": 100}).json()
    cursor = before["next_seq"]
    sent = c.post(path, headers=ha,
                  json={"body": "133: пока тебя не было", "client_msg_id": client_id})
    check(sent.status_code == 201, "133: a line is stored under the sender's own name",
          str(sent.status_code))
    line = sent.json() if sent.status_code == 201 else {}
    check(line.get("status") == "sent" and line.get("delivered_at") is None
          and line.get("seq", 0) > 0,
          "133: storage alone is not delivery — the sender's word is sent, and a position exists",
          f"status={line.get('status')} seq={line.get('seq')}")
    message_id = line.get("id")
    seq = line.get("seq", -1)

    retry = c.post(path, headers=ha,
                   json={"body": "133: пока тебя не было", "client_msg_id": client_id})
    check(retry.status_code == 200 and retry.json().get("id") == message_id
          and retry.json().get("seq") == seq,
          "133: the retry answers the stored line, not a second one",
          f"{retry.status_code} {retry.json().get('id')}")

    changed = c.post(path, headers=ha,
                     json={"body": "133: другие слова", "client_msg_id": client_id})
    check(changed.status_code == 409,
          "133: the same name under different words is refused", str(changed.status_code))

    # The page from B's own older position: what a client asks for after its socket comes back.
    missed = c.get(path, headers=hb, params={"after_seq": cursor, "limit": 100}).json()
    got = [m for m in missed["messages"] if m["id"] == message_id]
    check(bool(got) and missed["next_seq"] >= seq,
          "133: the peer's cursor carries the line that arrived while the app was closed",
          f"cursor={cursor} next={missed['next_seq']}")

    replay = c.get(path, headers=hb, params={"after_seq": missed["next_seq"], "limit": 100}).json()
    check(replay["messages"] == [] and replay["next_seq"] == missed["next_seq"],
          "133: the same sync repeated re-reads nothing", f"{len(replay['messages'])} lines")

    # Sync delivered it to the device; opening the page is the person reading it. Only this
    # second read writes the receipt.
    opened = c.get(path, headers=hb, params={"limit": 100})
    check(opened.status_code == 200,
        "133: the peer opens the page the sync brought home", str(opened.status_code))

    # Opening the page is reading it: the author's next view says read, with the instant the
    # recipient's device was answered.
    author = c.get(path, headers=ha,
                   params={"after_seq": max(seq - 1, 0), "limit": 100}).json()
    state = next((m for m in author["messages"] if m["id"] == message_id), None)
    check(state is not None and state["status"] == "read" and state["delivered_at"],
          "133: the sender's word moves sent -> read only on the reader's own page",
          f"{None if state is None else state.get('status')}")

    # A fresh line, so the ack itself can be seen moving; a repeat of the same ack moves nothing.
    second = c.post(path, headers=ha,
                    json={"body": "133: второй", "client_msg_id": client_id + "-b"})
    check(second.status_code == 201, "133: a second line is stored", str(second.status_code))
    second_id = second.json()["id"] if second.status_code == 201 else str(uuid.uuid4())
    ack_url = f"{BASE}/matches/{match_id}/messages/delivered"
    ack_one = c.post(ack_url, headers=hb, json={"message_ids": [second_id]})
    ack_two = c.post(ack_url, headers=hb, json={"message_ids": [second_id]})
    check(ack_one.status_code == 200 and ack_one.json().get("delivered") == 1,
          "133: the recipient's device can say it holds the line", ack_one.text[:120])
    check(ack_two.status_code == 200 and ack_two.json().get("delivered") == 0,
          "133: the same word said twice moves nothing the second time", ack_two.text[:120])
    author_two = c.get(path, headers=ha,
                       params={"after_seq": max(second.json().get("seq", 0) - 1, 0),
                               "limit": 100}).json()
    state_two = next((m for m in author_two["messages"] if m["id"] == second_id), None)
    check(state_two is not None and state_two["status"] == "delivered",
          "133: the sender's bubble says delivered, not read, after the ack alone",
          f"{None if state_two is None else state_two.get('status')}")

    own = c.post(ack_url, headers=ha, json={"message_ids": [second_id]})
    check(own.status_code == 200 and own.json().get("delivered") == 0,
          "133: an author cannot confirm their own line", own.text[:120])

    health = c.get(f"{BASE}/health/delivery")
    aggregate = health.json().get("delivery") if health.status_code == 200 else None
    check(isinstance(aggregate, dict) and "pending" in aggregate,
          "133: delivery state is aggregate", health.text[:120])
    body_text = health.text
    check(client_id not in body_text and "133:" not in body_text,
          "133: the health answer carries no message text or client id", body_text[:80])

    if restart_backend():
        survivor = c.get(path, headers=ha,
                        params={"after_seq": max(seq - 1, 0), "limit": 100})
        check(survivor.status_code == 200
              and any(m["id"] == message_id for m in survivor.json()["messages"]),
              "133: a committed line survives the process that wrote it",
              str(survivor.status_code))
        after = c.get(path, headers=hb, params={"after_seq": cursor, "limit": 100}).json()
        check(any(m["id"] == message_id for m in after["messages"]),
              "133: the peer's cursor still finds it after the restart", f"{len(after['messages'])}")
        worker = c.get(f"{BASE}/health/delivery").json()
        check("worker" in worker and worker["worker"].get("sweeps") is not None,
              "133: the restarted worker reads its own queue", str(worker)[:120])


def _grant_moderator(user_id: str) -> str:
    """Run the operator's own promotion step, on the container this journey is already talking to.

    The product has no route that hands the role out — a public way to register a moderator would
    be the front door of the queue it is meant to guard — so the walk follows the documented step
    and sets the flag with SQL on one probe account that the run deletes again at the end. The text
    psql answers with is checked rather than trusted, because a statement that updated nobody would
    otherwise look like a moderator who simply had nothing to read.
    """
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", user_id):
        return "refused: not a user id"
    sql = f"UPDATE users SET is_moderator = true WHERE id = '{user_id}'"
    # The compose stand reaches its database through the container. A stand whose PostgreSQL is a
    # local process (the Windows cluster this repository is measured on) names its own client in
    # E2E_PSQL_CMD instead: `psql -h 127.0.0.1 -p 5433 -U postgres -d befos_e2e`, with PGPASSWORD.
    local_client = os.environ.get("E2E_PSQL_CMD", "").strip()
    if local_client:
        command = [*shlex.split(local_client), "-tA", "-c", sql]
    else:
        command = [
            "docker", "exec", "befos_postgres", "psql", "-U", "befos", "-d", "befos", "-tA",
            "-c", sql,
        ]
    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    return (done.stdout + done.stderr).strip()


def complaint_reaches_a_moderator(c, ha: dict, hb: dict, uid_a: str, uid_b: str,
                                  email_d: str, pw: str) -> dict:
    """Walk one complaint from the tap that writes it to the hand that is allowed to close it.

    REST says the row exists; only this walk says who may read it. The ordinary account that wrote
    the complaint is turned away from the queue before and after the decision, the moderator's card
    is read for what it must not carry, and every move leaves a history row behind it.
    """
    written = c.post(f"{BASE}/users/{uid_b}/report", headers=ha,
                     json={"reason": "harassment", "details": "E2E: one sentence that was not a question."})
    check(written.status_code == 200 and written.json() == {"reported": True, "reason": "harassment"},
          "a complaint is written", f"{written.status_code} {str(written.json())[:80]}")

    twice = c.post(f"{BASE}/users/{uid_b}/report", headers=ha, json={"reason": "harassment"})
    check(twice.status_code == 409 and "already reported" in twice.json()["error"]["message"],
          "the same tap twice writes no second complaint", str(twice.status_code))

    invented = c.post(f"{BASE}/users/{uid_b}/report", headers=ha, json={"reason": "villainy"})
    refused_reason = invented.json().get("error", {}).get("message", "")
    check(invented.status_code == 422 and "Invalid report reason" in refused_reason,
          "a reason the server does not know is refused by naming its list", refused_reason[:120])

    about_self = c.post(f"{BASE}/users/{uid_a}/report", headers=ha, json={"reason": "spam"})
    check(about_self.status_code == 422, "a complaint about yourself is not a complaint", str(about_self.status_code))

    queue_for_a = c.get(f"{BASE}/reports", headers=ha)
    check(queue_for_a.status_code == 403, "the person who complained is not shown the queue",
          str(queue_for_a.status_code))
    anon_queue = c.get(f"{BASE}/reports")
    check(anon_queue.status_code == 401, "the queue is not open to an anonymous reader", str(anon_queue.status_code))
    # A number that belongs to nobody is answered 403, not 404: the door is closed before the
    # number is looked at, so the moderation surface cannot be used to ask which complaints exist.
    invented_id = str(uuid.uuid4())
    review_for_a = c.post(f"{BASE}/reports/{invented_id}/review", headers=ha,
                          json={"status": "resolved", "comment": "E2E: an ordinary account deciding."})
    check(review_for_a.status_code == 403, "an ordinary account decides nothing, named number or not",
          str(review_for_a.status_code))

    rd = c.post(f"{BASE}/auth/register", json={"email": email_d, "password": pw,
                                               "password_confirm": pw, "consent_version": CONSENT_VERSION})
    uid_d = rd.json()["user"]["id"]
    hd = {"Authorization": f"Bearer {rd.json()['tokens']['access_token']}"}
    # Stage 103 draws the queue's door from one field of the account's own read, so the walk checks
    # both sides of the operator's step: False before it, True after, on the same token. A flag that
    # only the queue could see would leave the settings screen hiding the door from a moderator.
    before = c.get(f"{BASE}/users/me", headers=hd)
    check(before.status_code == 200 and before.json().get("is_moderator") is False,
          "a freshly registered account says it is not a moderator",
          f"{before.status_code} {str(before.json())[:80]}")
    granted = _grant_moderator(uid_d)
    check(granted == "UPDATE 1", "the operator's step makes one account a moderator, and only one", granted[:80])
    after = c.get(f"{BASE}/users/me", headers=hd)
    check(after.status_code == 200 and after.json().get("is_moderator") is True,
          "the operator's step shows in the account's own read, which is what paints the door",
          f"{after.status_code} {str(after.json())[:80]}")

    # The token above was minted before the flag was set and still opens the queue: the role is read
    # off the row per request, which is also how taking it away stops a stolen token at once.
    page = c.get(f"{BASE}/reports", params={"status": "open"}, headers=hd)
    cards = page.json().get("reports", []) if page.status_code == 200 else []
    card = next((r for r in cards
                 if r["reported"]["user_id"] == uid_b and r["reporter"]["user_id"] == uid_a), None)
    check(page.status_code == 200 and card is not None,
          "the queue a token from before the role reads names both halves of it", f"{len(cards)} open")
    if card is None:
        return {"uid_d": uid_d, "hd": hd, "report_id": None}

    shown = json.dumps(card, ensure_ascii=False)
    check(set(card["reported"]) == {"user_id", "name", "age", "city", "is_deleted", "is_hidden", "is_moderator"},
          "the card names the account, not the life behind it", str(sorted(card["reported"]))[:120])
    check(not re.search(r'"(email|about|birth_date|photo|phone)"', shown),
          "nothing on the card reaches past what a decision needs", shown[:120])

    rid = card["id"]
    rushed = c.post(f"{BASE}/reports/{rid}/review", headers=hd, json={"status": "resolved"})
    check(rushed.status_code == 422 and "needs a comment" in rushed.json()["error"]["message"],
          "a complaint cannot be closed without saying why", str(rushed.status_code))
    untouched = c.get(f"{BASE}/reports/{rid}", headers=hd).json()
    check(untouched.get("status") == "open" and untouched.get("reviews") == [],
          "a refused decision moved nothing and wrote no history", str([untouched.get("status"),
                                                                        len(untouched.get("reviews", []))]))

    moved = c.post(f"{BASE}/reports/{rid}/review", headers=hd,
                   json={"status": "reviewed", "comment": "E2E: read by the moderator."})
    check(moved.status_code == 200 and moved.json()["status"] == "reviewed",
          "open becomes reviewed", f"{moved.status_code} {str(moved.json())[:60]}")
    closed = c.post(f"{BASE}/reports/{rid}/review", headers=hd,
                    json={"status": "resolved", "comment": "E2E: the account was warned."})
    check(closed.status_code == 200 and closed.json()["status"] == "resolved",
          "reviewed becomes resolved", f"{closed.status_code} {str(closed.json())[:60]}")

    again = c.post(f"{BASE}/reports/{rid}/review", headers=hd,
                   json={"status": "resolved", "comment": "E2E: a second closing."})
    check(again.status_code == 409, "a closed complaint does not close twice", str(again.status_code))
    back = c.post(f"{BASE}/reports/{rid}/review", headers=hd,
                  json={"status": "open", "comment": "E2E: take the decision back."})
    check(back.status_code == 422, "a decision the history already records is not rewritten",
          str(back.json())[:100])

    detail = c.get(f"{BASE}/reports/{rid}", headers=hd).json()
    chain = [(r["from_status"], r["to_status"]) for r in detail["reviews"]]
    check(chain == [("open", "reviewed"), ("reviewed", "resolved")],
          "the history is the moves, in the order they happened", str(chain))
    check(all(r["moderator_id"] == uid_d and r["comment"] for r in detail["reviews"]),
          "every row of the history names the hand and says what it thought", str(len(detail["reviews"])))

    about_d = c.post(f"{BASE}/users/{uid_d}/report", headers=hb,
                     json={"reason": "other", "details": "E2E: a complaint about the moderator."})
    check(about_d.status_code == 200, "another account can complain about a moderator", str(about_d.status_code))
    d_cards = [r for r in c.get(f"{BASE}/reports", params={"status": "open"}, headers=hd).json().get("reports", [])
               if r["reported"]["user_id"] == uid_d]
    decided = c.post(f"{BASE}/reports/{d_cards[0]['id']}/review", headers=hd,
                     json={"status": "dismissed", "comment": "E2E: deciding about myself."}) if d_cards else None
    check(bool(d_cards) and decided.status_code == 403,
          "a moderator cannot close a complaint about their own account",
          str(decided.json())[:100] if decided else "no complaint about the moderator in the queue")

    after = c.get(f"{BASE}/reports", headers=ha)
    check(after.status_code == 403,
          "the person who complained is still not told what became of it", str(after.status_code))
    return {"uid_d": uid_d, "hd": hd, "report_id": rid}


def onboard_payload(name: str, gender: str, pref: list[str], interests: list[str]) -> dict:
    return {
        "name": name,
        "birth_date": "1995-04-12",
        "city": "Москва",
        "gender": gender,
        "about": f"E2E profile for {name}.",
        "dating_goal": "relationship",
        "interests": interests,
        "lifestyle": {"smoking": "never", "activity_level": "active"},
        "age_min": 22,
        "age_max": 45,
        "gender_preference": pref,
    }


def register_account(c: httpx.Client, email: str, invite: str | None = None) -> dict:
    body = {
        "email": email,
        "password": "Str0ngPass!23",
        "password_confirm": "Str0ngPass!23",
        "consent_version": CONSENT_VERSION,
    }
    if invite:
        body["invite_code"] = invite
    created = c.post(f"{BASE}/auth/register", json=body)
    check(created.status_code == 201, f"live registration of {email}", str(created.status_code))
    return created.json()


def confirm_account(c: httpx.Client, email: str, token: str) -> None:
    confirmed = c.post(
        f"{BASE}/auth/email-confirmation/confirm",
        json={"code": letter_code(email, CONFIRM_SUBJECT)},
    )
    check(confirmed.status_code == 204, f"{email} answers its confirmation letter",
          str(confirmed.status_code))


def ready_account(
    c: httpx.Client, account: dict, *, name: str, gender: str, pref: list[str],
    city: str, interests: list[str], tag: str,
) -> dict:
    """Onboarding, a home city of its own and the questionnaire — a body the deck could serve."""
    headers = {"Authorization": f"Bearer {account['tokens']['access_token']}"}
    onboarded = c.post(f"{BASE}/users/me/onboarding", headers=headers,
                       json=onboard_payload(name, gender, pref, interests))
    check(onboarded.status_code == 200, f"{tag} finishes onboarding", str(onboarded.status_code))
    moved = c.patch(f"{BASE}/users/me", headers=headers, json={"city": city})
    check(moved.status_code == 200, f"{tag} gets a city of its own", str(moved.status_code))
    catalogue = c.get(f"{BASE}/tests", headers=headers).json()
    answers = [
        {"question_id": question["id"], "option_id": question["options"][0]["id"]}
        for question in catalogue["questions"] if question["options"]
    ]
    saved = c.post(f"{BASE}/tests/answers", headers=headers, json={"answers": answers})
    finished = c.post(f"{BASE}/tests/complete", headers=headers)
    check(saved.status_code == 200 and finished.status_code == 200, f"{tag} finishes the questionnaire",
          f"{saved.status_code}/{finished.status_code}")
    return c.get(f"{BASE}/users/me", headers=headers).json()


def observability_journey(c: httpx.Client, tok_a: str, uid_a: str, stamp: str) -> None:
    """Stage 134. The operator's doors answer with numbers, not with bodies.

    The development stand has no METRICS_TOKEN, so the routes are open here. A production
    deployment would answer 404 without a token; the journey deliberately checks the development
    shape and never pretends to have authenticated as an operator.
    """
    ready = c.get(f"{BASE}/health/ready")
    body = ready.json() if ready.headers.get("content-type", "").startswith("application/json") else {}
    check(ready.status_code == 200 and body.get("state") == "healthy",
          "134: readiness names a healthy database", f"{ready.status_code} {body.get('state')}")

    delivery = c.get(f"{BASE}/health/delivery")
    dbody = delivery.json() if delivery.status_code == 200 else {}
    check(delivery.status_code == 200
          and dbody.get("state") in {"healthy", "degraded"}
          and isinstance(dbody.get("delivery", {}).get("pending"), int),
          "134: delivery health names a state and a queue", f"{delivery.status_code} {dbody.get('state')}")

    metrics = c.get(f"{ROOT}/metrics")
    text = metrics.text
    check(metrics.status_code == 200 and "befos_http_requests_total" in text
          and "befos_db_up 1" in text and "befos_delivery_pending" in text,
          "134: metrics expose HTTP, PostgreSQL and the delivery queue", str(metrics.status_code))
    check(tok_a not in text and uid_a not in text and f"e2e.a.{stamp}@befosmail.com" not in text,
          "134: the metrics page carries no token, account id or address")

    analytics = c.get(f"{BASE}/health/analytics", params={"days": 1})
    abody = analytics.json() if analytics.status_code == 200 else {}
    events = {row.get("event"): row.get("count") for row in abody.get("events", [])}
    check(analytics.status_code == 200 and events.get("registration_completed", 0) >= 1,
          "134: the day counts registrations without naming an account",
          f"{analytics.status_code} {events.get('registration_completed')}")
    check(f"e2e.a.{stamp}@befosmail.com" not in analytics.text,
          "134: the analytics page names no address")


def pagination_journey(c: httpx.Client, ha: dict, stamp: str) -> None:
    """Stage 135. A list that only grows is turned through a page at a time.

    Two things are measured here against the live server rather than against a handler: that the
    block list — which used to answer every row the account had ever written — now answers a page
    and names the page behind it, and that the link naming that page is *sealed* to the account
    that was issued it and to the door that minted it. The second half is the part a unit test
    cannot show, because it is a property of two requests made by two different callers.
    """
    probes: list[tuple[str, str, dict]] = []
    for slot in (1, 2):
        email = f"e2e.page.{slot}.{stamp}@befosmail.com"
        account = register_account(c, email)
        token = account["tokens"]["access_token"]
        confirm_account(c, email, token)
        probes.append((email, account["user"]["id"], {"Authorization": f"Bearer {token}"}))

    for email, uid, _probe_headers in probes:
        blocked = c.post(f"{BASE}/users/{uid}/block", headers=ha)
        check(blocked.status_code == 200, f"135: the reader blocks {email}", str(blocked.status_code))

    first = c.get(f"{BASE}/users/me/blocks", params={"limit": 1}, headers=ha)
    body = first.json() if first.status_code == 200 else {}
    check(first.status_code == 200 and len(body.get("blocked", [])) == 1
          and body.get("has_more") is True and bool(body.get("next_cursor")),
          "135: one row of the block list is a page, and it names the page behind it",
          f"{first.status_code} {str(body)[:180]}")
    link = body.get("next_cursor")

    second = c.get(f"{BASE}/users/me/blocks", params={"limit": 1, "cursor": link},
                   headers=ha) if link else first
    sbody = second.json() if second.status_code == 200 else {}
    check(second.status_code == 200 and len(sbody.get("blocked", [])) == 1
          and sbody.get("has_more") is False and sbody.get("next_cursor") is None,
          "135: the second page ends the list and is handed no link to turn",
          f"{second.status_code} {str(sbody)[:180]}")

    served = [row["user_id"] for row in body.get("blocked", []) + sbody.get("blocked", [])]
    check(sorted(served) == sorted(uid for _e, uid, _h in probes),
          "135: two pages of one row each reach both accounts exactly once, with no repeat and no gap",
          str(len(set(served))) + " of " + str(len(served)))

    # A link is a place in one reader's history under one door's name. Carried to another account
    # or to another list, it is refused with the same sentence a mangled one gets — a refusal that
    # named the half which failed would be a probe for the signing rule.
    wrong_reader = c.get(f"{BASE}/users/me/blocks", params={"limit": 1, "cursor": link},
                         headers=probes[0][2])
    wrong_door = c.get(f"{BASE}/referrals", params={"limit": 1, "cursor": link}, headers=ha)
    for label, response in (("the account it was not issued to", wrong_reader),
                            ("the list it was not minted for", wrong_door)):
        payload = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        check(response.status_code == 422
              and payload.get("error", {}).get("code") == "broken_page_link",
              f"135: a page link is refused for {label}", f"{response.status_code} {str(payload)[:140]}")

    for limit in (0, -1, 500):
        refused = c.get(f"{BASE}/users/me/blocks", params={"limit": limit}, headers=ha)
        check(refused.status_code == 422, f"135: a page size of {limit} is refused as input",
              str(refused.status_code))

    # The invitation list used to stop at fifty rows with nothing in the body to say so.
    invites = c.get(f"{BASE}/referrals", params={"limit": 1}, headers=ha)
    ibody = invites.json() if invites.status_code == 200 else {}
    check(invites.status_code == 200 and "has_more" in ibody and "next_cursor" in ibody
          and (ibody.get("has_more") is False) == (ibody.get("next_cursor") is None),
          "135: the invitation page says whether doors stand behind it, and never in half a voice",
          f"{invites.status_code} {str(ibody)[:180]}")

    # And the answer is the account's own: a stranger reads its own empty block list.
    stranger = c.get(f"{BASE}/users/me/blocks", headers=probes[0][2])
    check(stranger.status_code == 200 and stranger.json().get("blocked") == [],
          "135: the block page answers only with the reader's own rows",
          str(stranger.status_code) + " " + str(stranger.json())[:120])

    # Unblock what was blocked, so the stand is left as it was found.
    for _email, uid, _probe_headers in probes:
        c.delete(f"{BASE}/users/{uid}/block", headers=ha)
    for email, _uid, probe_headers in probes:
        gone = c.delete(f"{BASE}/users/me", headers=probe_headers)
        check(gone.status_code == 200, f"the page probe {email} is deleted", str(gone.status_code))


def main() -> int:
    c = httpx.Client(timeout=30.0, trust_env=False)
    stamp = int(time.time())
    email_a = f"e2e.a.{stamp}@befosmail.com"
    email_b = f"e2e.b.{stamp}@befosmail.com"
    pw = "Str0ngPass!23"

    # 0. the consent text, before there is an account to read it with. Registration has to name the
    # version it showed; a body that names nothing is a client that showed nothing, and it is refused.
    consent = c.get(f"{BASE}/auth/consent")
    check(consent.status_code == 200 and len(consent.json().get("text", "")) > 400
          and bool(consent.json().get("version")),
          "the consent text is readable without a session",
          f"version {consent.json().get('version')}")
    global CONSENT_VERSION
    CONSENT_VERSION = consent.json()["version"]
    nameless = c.post(f"{BASE}/auth/register",
                      json={"email": f"e2e.consent.{stamp}@befosmail.com",
                            "password": pw, "password_confirm": pw})
    check(nameless.status_code == 422, "registration refuses a body that names no text",
          str(nameless.status_code))

    # 0b. health
    h = c.get(f"{BASE}/health").json()
    check(h.get("status") == "ok", "health", str(h))
    hdb = c.get(f"{BASE}/health/db").json()
    check(hdb.get("database") == "connected", "health/db", str(hdb))

    # interests catalog (real slugs)
    interests = c.get(f"{BASE}/users/interests").json()["interests"]
    slugs = [i["slug"] for i in interests][:6]
    check(len(slugs) >= 3, "interests catalog", f"{len(interests)} interests")
    shared = slugs[:4]

    # 1. register A + B
    ra = c.post(f"{BASE}/auth/register", json={"email": email_a, "password": pw,
                                               "password_confirm": pw, "consent_version": CONSENT_VERSION})
    check(ra.status_code in (200, 201) and "tokens" in ra.json(), "register A", str(ra.status_code))
    rb = c.post(f"{BASE}/auth/register", json={"email": email_b, "password": pw,
                                               "password_confirm": pw, "consent_version": CONSENT_VERSION})
    check(rb.status_code in (200, 201) and "tokens" in rb.json(), "register B", str(rb.status_code))
    tok_a = ra.json()["tokens"]["access_token"]
    tok_b = rb.json()["tokens"]["access_token"]
    ref_a = ra.json()["tokens"]["refresh_token"]
    uid_a = ra.json()["user"]["id"]
    uid_b = rb.json()["user"]["id"]
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    # 1b. the address proves itself. A is answered now; B stays unconfirmed on purpose, so the deck
    # gate below is measured on a person who is otherwise ready to be shown.
    me_a = c.get(f"{BASE}/users/me", headers=ha).json()
    check(me_a.get("email_verified") is False and me_a.get("consent_up_to_date") is True,
          "registration names an unconfirmed address and the text it accepted",
          f"verified={me_a.get('email_verified')} consent={me_a.get('consent_up_to_date')}")
    answered = c.post(f"{BASE}/auth/email-confirmation/confirm",
                      json={"code": letter_code(email_a, CONFIRM_SUBJECT)})
    check(answered.status_code == 204 and answered.content == b"",
          "A answers the letter and the address is confirmed", str(answered.status_code))
    check(c.get(f"{BASE}/users/me", headers=ha).json().get("email_verified") is True,
          "the account's own read says the address is confirmed")
    silent = c.post(f"{BASE}/auth/email-confirmation/resend", headers=ha)
    check(silent.status_code == 204, "a confirmed address asks for a letter and gets silence",
          str(silent.status_code))
    letters_b = letter_count(email_b, CONFIRM_SUBJECT)
    again_b = c.post(f"{BASE}/auth/email-confirmation/resend", headers=hb)
    check(again_b.status_code == 204 and letter_count(email_b, CONFIRM_SUBJECT) == letters_b,
          "a live letter is not sent twice", str(letters_b))

    # duplicate register rejected
    dup = c.post(f"{BASE}/auth/register", json={"email": email_a, "password": pw,
                                                "password_confirm": pw, "consent_version": CONSENT_VERSION})
    check(dup.status_code >= 400, "duplicate register rejected", str(dup.status_code))

    # 2. login A
    la = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw})
    check(la.status_code == 200 and "tokens" in la.json(), "login A", str(la.status_code))
    bad = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": "wrongpass1"})
    check(bad.status_code >= 400, "bad password rejected", str(bad.status_code))

    # 3. onboarding both. B names two interests A never picked, on purpose: a pair whose answers
    # overlap only partly is the ordinary case, and it is the only way this live path can show the
    # map's fourth word — an answer one person never gave is an absence, not a difference.
    oa = c.post(f"{BASE}/users/me/onboarding", headers=ha, json=onboard_payload("Анна", "female", ["male"], shared))
    check(oa.status_code == 200, "onboarding A", str(oa.status_code))
    ob = c.post(f"{BASE}/users/me/onboarding", headers=hb,
                json=onboard_payload("Борис", "male", ["female"], shared + slugs[4:6]))
    check(ob.status_code == 200, "onboarding B", str(ob.status_code))

    me = c.get(f"{BASE}/users/me", headers=ha).json()
    check(me.get("name") == "Анна" and me.get("age", 0) > 0, "profile me A", f"{me.get('name')}/{me.get('age')}")

    # 4. tests
    tests = c.get(f"{BASE}/tests", headers=ha).json()
    qs = tests["questions"]
    check(tests["total"] > 0 and len(qs) == tests["total"], "tests list", f"{tests['total']} questions")
    answers = [{"question_id": q["id"], "option_id": q["options"][0]["id"]} for q in qs if q["options"]]
    sa = c.post(f"{BASE}/tests/answers", headers=ha, json={"answers": answers})
    check(sa.status_code == 200, "submit answers A", str(sa.status_code))
    prog = c.get(f"{BASE}/tests/progress", headers=ha).json()
    check(prog["answered"] == prog["total"] and prog["completed"] is True, "progress A complete", str(prog))
    ca = c.post(f"{BASE}/tests/complete", headers=ha)
    cats = ca.json()["categories"]
    check(ca.status_code == 200 and len(cats) >= 5, "complete test A -> categories", f"{len(cats)} categories")

    # 4b. The profile outlives the evening it was made. This is the whole point of stage 89: a person
    # finishes the questionnaire, closes the app, and comes back days later to read the same result.
    # The route carries no identifier, so the read-back has to be the completion's own numbers —
    # bands and axes both, because the screen under the band opens exactly those axes.
    prof = c.get(f"{BASE}/tests/profile", headers=ha)
    body = prof.json()
    check(prof.status_code == 200 and body.get("categories") == cats,
          "profile reads back after the completion", f"{len(body.get('categories', []))} categories")
    check(body.get("axes") == ca.json().get("axes"),
          "read-back names the axes the completion printed", f"{len(body.get('axes', []))} axes")
    check(bool(body.get("updated_at")), "read-back dates the profile", str(body.get("updated_at"))[:19])
    anon = c.get(f"{BASE}/tests/profile")
    check(anon.status_code == 401, "profile refuses an anonymous reader", str(anon.status_code))

    # B takes test too (needed for compatibility)
    ansb = [{"question_id": q["id"], "option_id": q["options"][-1]["id"]} for q in qs if q["options"]]
    c.post(f"{BASE}/tests/answers", headers=hb, json={"answers": ansb})
    c.post(f"{BASE}/tests/complete", headers=hb)

    # Both halves of the pair read the same pathless route and get their own numbers: A answered the
    # first option of every question, B the last, so an identical read-back would mean one token read
    # another person's results.
    prof_b = c.get(f"{BASE}/tests/profile", headers=hb).json()
    check(prof_b.get("categories") != cats and prof_b.get("axes") != body.get("axes"),
          "each reader gets their own profile, not the other's",
          f"A {cats[0]['score']}% vs B {prof_b['categories'][0]['score']}%")

    # 5a. the deck gate: B is onboarded and has answered the questionnaire, and is still not a person
    # anybody may be shown until the letter goes back with its code. The gate is in the candidate
    # predicate, so the tap on B's own id is refused by the same read that leaves it out of the deck.
    def _cards(headers: dict) -> list[dict]:
        found: list[dict] = []
        page_cursor = None
        while True:
            params: dict = {"limit": 50}
            if page_cursor:
                params["cursor"] = page_cursor
            page = c.get(f"{BASE}/discover", headers=headers, params=params).json()
            batch = page.get("items", [])
            found.extend(batch)
            if not page.get("has_more") or not batch:
                return found
            page_cursor = page.get("next_cursor")

    before_confirmation = _cards(ha)
    check(all(it["user_id"] != uid_b for it in before_confirmation),
          "an unconfirmed address stays out of the deck", f"{len(before_confirmation)} cards")
    refused_tap = c.post(f"{BASE}/users/{uid_b}/like", headers=ha)
    check(refused_tap.status_code == 404, "and cannot be reached by a tap on its id",
          str(refused_tap.status_code))
    confirmed_b = c.post(f"{BASE}/auth/email-confirmation/confirm",
                         json={"code": letter_code(email_b, CONFIRM_SUBJECT)})
    check(confirmed_b.status_code == 204, "B answers the letter", str(confirmed_b.status_code))
    check(c.get(f"{BASE}/users/me", headers=hb).json().get("email_verified") is True,
          "B's account now says the address is confirmed")

    # 5. discovery (page by cursor; endpoint caps limit at 50)
    items: list[dict] = []
    cursor = None
    seen_ids: set[str] = set()
    while True:
        params: dict = {"limit": 50}
        if cursor:
            params["cursor"] = cursor
        page = c.get(f"{BASE}/discover", headers=ha, params=params).json()
        batch = page.get("items", [])
        items.extend(batch)
        seen_ids.update(it["user_id"] for it in batch)
        if not page.get("has_more") or not batch:
            break
        cursor = page.get("next_cursor")
    check(len(items) > 0, "discovery returns candidates", f"{len(items)} cards")
    check(len(items) == len(seen_ids), "no card is served twice across pages", f"{len(items)} cards")
    b_in_disc = any(it["user_id"] == uid_b for it in items)
    check(b_in_disc, "B appears in A discovery", f"{len(items)} cards scanned")
    card = next((it for it in items if it["user_id"] == uid_b), items[0])
    hl = card.get("highlight")
    check(isinstance(hl, str) and len(hl) > 0, "discovery card has data-derived highlight", str(hl)[:60])
    check(0 <= card["compatibility"] <= 100, "card compatibility is real %", str(card["compatibility"]))

    # 5b. the search city a person can name. Until stage 104 the deck could already be filtered by
    # `city_preference` and no route in the product could write it — the column was the read's promise
    # and nobody's answer. This walk is the first time the filter arrives through the front door:
    # named, read back by the profile itself, obeyed by the deck, erased, and obeyed no more.
    def deck(headers: dict) -> list[dict]:
        cards: list[dict] = []
        page_cursor = None
        while True:
            params: dict = {"limit": 50}
            if page_cursor:
                params["cursor"] = page_cursor
            page = c.get(f"{BASE}/discover", headers=headers, params=params).json()
            batch = page.get("items", [])
            cards.extend(batch)
            if not page.get("has_more") or not batch:
                return cards
            page_cursor = page.get("next_cursor")

    own = c.get(f"{BASE}/users/me", headers=ha).json()
    check(own.get("city_preference") is None,
          "an account that never named a search city reads none", str(own.get("city_preference")))

    # A deck remembers whom it has already shown, so the narrowing cannot be demonstrated on the
    # reader who just paged through the whole wide deck — it gets a fresh one.
    rc = c.post(f"{BASE}/auth/register", json={"email": f"e2e.city.{stamp}@befosmail.com", "password": pw,
                                               "password_confirm": pw, "consent_version": CONSENT_VERSION})
    tok_c = rc.json()["tokens"]["access_token"]
    hc = {"Authorization": f"Bearer {tok_c}"}
    check(c.post(f"{BASE}/auth/email-confirmation/confirm",
                 json={"code": letter_code(rc.json()["user"]["email"], CONFIRM_SUBJECT)}).status_code == 204,
          "the fresh reader confirms its address before it is shown anybody")
    oc = c.post(f"{BASE}/users/me/onboarding", headers=hc,
                json=onboard_payload("Вера", "other", ["female", "male"], shared))
    c.post(f"{BASE}/tests/answers", headers=hc,
           json={"answers": [{"question_id": q["id"], "option_id": q["options"][0]["id"]} for q in qs if q["options"]]})
    cc = c.post(f"{BASE}/tests/complete", headers=hc)
    check(oc.status_code == 200 and cc.status_code == 200, "the search city step gets its own fresh reader",
          f"onboarding {oc.status_code}, test {cc.status_code}")

    chosen = me["city"]  # A's own city, so the narrowed deck cannot be asked to conjure candidates
    named = c.patch(f"{BASE}/users/me", headers=hc, json={"city_preference": chosen})
    check(named.status_code == 200 and named.json().get("city_preference") == chosen,
          "the named city is read back by the profile itself", str(named.json().get("city_preference")))
    narrowed = deck(hc)
    check(len(narrowed) > 0 and all(it["city"].lower() == chosen.lower() for it in narrowed),
          "the deck answers to the named city and serves nobody else",
          f"{len(narrowed)} cards, all «{chosen}»")
    n_ids = {it["user_id"] for it in narrowed}
    check(uid_a in n_ids and uid_b in n_ids,
          "both halves of the pair live in the city the reader named and are served under the filter",
          f"{len(narrowed)} cards scanned")

    # The invented city and the erase are read through B, whose deck nobody has paged through:
    # a viewer shown the whole wide deck honestly answers empty to every later filter, shown-once
    # stays shown, and that truth would prove nothing about the filter.
    invented = c.patch(f"{BASE}/users/me", headers=hb, json={"city_preference": f"Город {stamp}"})
    check(invented.status_code == 200, "a city nobody lives in is still an answer", str(invented.status_code))
    empty = deck(hb)
    check(len(empty) == 0, "the deck says empty rather than widening behind the filter's back",
          str(len(empty)))

    erased = c.patch(f"{BASE}/users/me", headers=hb, json={"city_preference": ""})
    check(erased.status_code == 200 and erased.json().get("city_preference") is None,
          "the empty string is the answer «снимите фильтр», and the read says none",
          str(erased.json().get("city_preference")))
    widened = deck(hb)
    check(len(widened) > 0 and any(it["user_id"] == uid_a for it in widened),
          "the wide deck comes back when the filter goes", f"{len(widened)} cards")

    others_card = c.get(f"{BASE}/users/{uid_b}", headers=ha).json()
    check("city_preference" not in others_card,
          "a card of somebody else does not say where they search", str(sorted(others_card)[:8]))

    # 5c. an answer the deck can take back. Until this stage a pass was written and never readable: the
    # deck spoke of it by silence — the person simply stopped coming — and the row sat in the table with
    # no door back.
    #
    # The reader is a fresh one, and the order of the steps is the claim: she dismisses the person BEFORE
    # anybody has read her deck, so the two deck reads below bracket the answer instead of restating the
    # queue. A deck remembers whom it has shown — the rule stage 104 wrote into this walk — so a reader
    # whose whole narrowed deck has just been paged answers «0 cards» to every later read, and the
    # dismissed person would be missing from her whether the pass had been written or not. That is
    # exactly how the first journey shoot of this stage failed: the step asked C, whose 57-card narrowed
    # deck this very walk had just paged, to still be holding the card
    # (`the person about to be dismissed is in this reader's deck :: 0 cards`, `s114_journey.log`,
    # 243/244). The false premise was the walk's, not the product's: the product answered emptiness
    # correctly, and the read two lines after the release proves it by putting that same person back.
    rp = c.post(f"{BASE}/auth/register", json={"email": f"e2e.pass.{stamp}@befosmail.com",
                                               "password": pw, "password_confirm": pw,
                                               "consent_version": CONSENT_VERSION})
    tok_p = rp.json()["tokens"]["access_token"]
    uid_p = rp.json()["user"]["id"]
    hp = {"Authorization": f"Bearer {tok_p}"}
    check(c.post(f"{BASE}/auth/email-confirmation/confirm",
                 json={"code": letter_code(rp.json()["user"]["email"], CONFIRM_SUBJECT)}).status_code == 204,
          "the pass row's reader confirms its address")
    op = c.post(f"{BASE}/users/me/onboarding", headers=hp,
                json=onboard_payload("Галина", "other", ["female", "male"], shared))
    ap = c.post(f"{BASE}/tests/answers", headers=hp,
                json={"answers": [{"question_id": q["id"], "option_id": q["options"][0]["id"]}
                                  for q in qs if q["options"]]})
    cp = c.post(f"{BASE}/tests/complete", headers=hp)
    check(op.status_code == 200 and ap.status_code == 200 and cp.status_code == 200,
          "the pass row gets its own reader, shown nothing yet",
          f"onboarding {op.status_code}, answers {ap.status_code}, test {cp.status_code}")

    swiped = c.post(f"{BASE}/users/{uid_b}/pass", headers=hp)
    check(swiped.status_code == 200 and swiped.json()["passed"] is True,
          "the reader passes the card", str(swiped.status_code))

    hidden = deck(hp)
    check(all(it["user_id"] != uid_b for it in hidden),
          "the dismissed person is out of the deck", f"{len(hidden)} cards")
    # Absence proves nothing coming from an empty answer, so the same read names the crowd it serves.
    check(len(hidden) > 0,
          "the deck serves the rest of the crowd while it hides the dismissed one",
          f"{len(hidden)} cards")

    page = c.get(f"{BASE}/discover/passed", headers=hp)
    check(page.status_code == 200, "the reader can name whom she dismissed", str(page.status_code))
    rows = page.json()["passed"]
    row = next((it for it in rows if it["user_id"] == uid_b), None)
    check(row is not None, "the pass is on the page", f"{len(rows)} rows")
    check(row is not None and row["passed_at"] != "",
          "the row says when the card was swiped past", str(row and row["passed_at"]))
    # A pass carries no score: the gesture refused the person, and inventing a percent about them would
    # be a number about nothing.
    check(row is not None and "compatibility" not in row,
          "a pass row carries no percent", str(row and sorted(row)))

    # The list belongs to an account, and nobody reads it without one: the rows carry names and
    # photographs, so an anonymous answer here would hand somebody's dismissals to the street.
    anon = c.get(f"{BASE}/discover/passed")
    check(anon.status_code == 401, "the list of passes has no reader without an account",
          str(anon.status_code))

    released = c.delete(f"{BASE}/users/{uid_b}/pass", headers=hp)
    check(released.status_code == 200 and all(it["user_id"] != uid_b for it in released.json()["passed"]),
          "taking the answer back answers with the list that survives", str(released.status_code))
    # The same door that hid the person now serves her again: taking the answer back re-queues her past
    # the shown-once rule, so this read is the release's own footprint on the deck.
    check(uid_b in [it["user_id"] for it in deck(hp)],
          "the released person stands in the deck again", "read through the door that hid them")

    # The second release meets the same 404 a stranger's id does, so the route cannot be used to ask
    # whether some other pair holds an answer.
    twice = c.delete(f"{BASE}/users/{uid_b}/pass", headers=hp)
    check(twice.status_code == 404, "the second release is a refusal, not a second removal",
          str(twice.status_code))

    # 5d. the other half of the same gesture. A pass row says whom the reader refused, and until this
    # stage nothing in the product said whom she chose: the like wrote its row through the deck's button
    # and had no door at all — no list named those rows back to their author, and no route took one
    # away, so the only way to undo a tap was to leave it lying there.
    #
    # The reader is the same fresh account the pass window needed, and here she stands on both ends of
    # one line: she has just taken back her refusal of Борис, so the walk writes the opposite answer on
    # the same pair and reads it from the author's side and from the addressed side before erasing it.
    # Ending with an erase matters — a tap this walk leaves behind would be standing in Борис's inbox
    # for every check after it.
    tap = c.post(f"{BASE}/users/{uid_b}/like", headers=hp)
    tap_body = tap.json()
    check(tap.status_code == 200 and tap_body.get("liked") is True and tap_body.get("match") is False,
          "the reader taps the card whose refusal she took back",
          f"{tap.status_code} {tap_body.get('liked')}/{tap_body.get('match')}")

    own_taps = c.get(f"{BASE}/discover/liked", headers=hp)
    check(own_taps.status_code == 200, "the account can name whom it tapped", str(own_taps.status_code))
    tap_rows = own_taps.json()["likes"]
    tap_row = next((it for it in tap_rows if it["user_id"] == uid_b), None)
    check(tap_row is not None, "the tap is on its author's page", f"{len(tap_rows)} rows")
    # The mirror of the pass row two reads above, and the difference between them is the point: a
    # refusal carries no percent, because the gesture closed the person off; a choice carries the number
    # the tap was made with, taken out of the row rather than scored again on the way out.
    check(tap_row is not None and tap_row.get("compatibility") == tap_body.get("compatibility"),
          "a tap row carries the percent the tap was made carrying",
          f"row={tap_row and tap_row.get('compatibility')} tap={tap_body.get('compatibility')}")
    check(tap_row is not None and tap_row["liked_at"] != "",
          "the row says when the tap was written", str(tap_row and tap_row["liked_at"]))

    # 5d-2. and the list is a page, not the whole of the account's history. Until this stage the door
    # answered fifty rows, admitted more stood behind them, and gave the reader nothing to ask with —
    # `has_more` was a confession. The walk below is what the confession was worth: a second tap, a page
    # of one, and the link the first page handed over opening the row the first page did not carry.
    second_tap = c.post(f"{BASE}/users/{uid_a}/like", headers=hp)
    check(second_tap.status_code == 200, "the reader taps a second card to have a page to turn",
          str(second_tap.status_code))

    narrow = c.get(f"{BASE}/discover/liked", headers=hp, params={"limit": 1})
    narrow_body = narrow.json()
    check(narrow.status_code == 200 and len(narrow_body["likes"]) == 1,
          "a page can be asked for smaller than the cap", f"{len(narrow_body.get('likes', []))} rows")
    check(narrow_body["has_more"] is True and narrow_body.get("next_cursor"),
          "the page that stopped hands over the way past itself",
          f"has_more={narrow_body.get('has_more')} cursor={bool(narrow_body.get('next_cursor'))}")

    turned = c.get(f"{BASE}/discover/liked", headers=hp,
                   params={"limit": 1, "cursor": narrow_body["next_cursor"]})
    turned_body = turned.json()
    turned_ids = [it["user_id"] for it in turned_body["likes"]]
    check(turned.status_code == 200 and len(turned_ids) == 1,
          "the link opens the row the first page did not carry", str(turned_ids))
    check(turned_ids[0] != narrow_body["likes"][0]["user_id"],
          "the two pages name different people", f"{narrow_body['likes'][0]['user_id']} / {turned_ids}")
    check(turned_ids[0] in (uid_a, uid_b) and turned_body["has_more"] is False
          and turned_body["next_cursor"] is None,
          "the walk ends where the taps end, and says so without leaving a link out",
          str(turned_body["next_cursor"]))

    # A cursor the reader did not get from this door is a bad input, not an empty page: an answer of
    # `{"likes": []}` would read as the end of the list and quietly hide every tap behind it.
    broken = c.get(f"{BASE}/discover/liked", headers=hp, params={"cursor": "bm90LWEtY3Vyc29y"})
    check(broken.status_code == 422 and "link to the next page" in broken.text,
          "a cursor this door did not hand out is refused as a broken link",
          f"{broken.status_code} {broken.text[:80]}")
    zero = c.get(f"{BASE}/discover/liked", headers=hp, params={"limit": 0})
    check(zero.status_code == 422, "a page of no rows is refused rather than answered",
          str(zero.status_code))

    # A link is a place in the list, not a counter that moves when it is read. The reader who loses a
    # response presses the same word and the server answers the same page: a cursor that carried a row
    # number and advanced on being used would turn one scroll into two, and the row it stepped over is a
    # person this account liked.
    replay = c.get(f"{BASE}/discover/liked", headers=hp,
                   params={"limit": 1, "cursor": narrow_body["next_cursor"]})
    check(replay.status_code == 200 and replay.json() == turned_body,
          "the same link turned twice answers the same page", str(replay.json())[:80])

    # Newest first, across the seam: the walk that orders one page and loses the order between two would
    # still show every tap, and the reader would read them in a sequence the account never lived.
    first_moment = datetime.fromisoformat(narrow_body["likes"][0]["liked_at"])
    second_moment = datetime.fromisoformat(turned_body["likes"][0]["liked_at"])
    check(first_moment >= second_moment,
          "the page behind the link is older than the page before it",
          f"{narrow_body['likes'][0]['liked_at']} / {turned_body['likes'][0]['liked_at']}")

    whole = c.get(f"{BASE}/discover/liked", headers=hp)
    check(len(whole.json()["likes"]) == 2 and whole.json()["next_cursor"] is None,
          "a list shorter than the cap answers its own size and no link",
          f"{len(whole.json()['likes'])} rows")

    # The walk wrote nothing of its own, and the two taps it read leave as they came: Анна's inbox loses
    # the row the walk put there, or every check after this one is reading a tap nobody made.
    inbox_before = [it["user_id"] for it in c.get(f"{BASE}/discover/liked-me", headers=ha).json()["likes"]]
    check(uid_p in inbox_before, "the second tap reached the account it pointed at",
          str(inbox_before))
    second_back = c.delete(f"{BASE}/users/{uid_a}/like", headers=hp)
    check(second_back.status_code == 200
          and uid_p not in [it["user_id"] for it in c.get(f"{BASE}/discover/liked-me", headers=ha).json()["likes"]],
          "the walk leaves nothing behind: the second tap is taken back and her inbox says so",
          str(second_back.status_code))

    # The line has two ends, and the walk reads the far one before it erases either: a tap only its
    # author could see would be a secret, and one only the addressed account could see would be a rumour.
    addressed = c.get(f"{BASE}/discover/liked-me", headers=hb)
    check(addressed.status_code == 200 and uid_p in [it["user_id"] for it in addressed.json()["likes"]],
          "the same tap reaches the account it pointed at", str(addressed.status_code))

    # An account, and only its own: the rows carry names and photographs of the people this reader chose,
    # so an anonymous answer here would hand somebody's shortlist to the street.
    anon_taps = c.get(f"{BASE}/discover/liked")
    check(anon_taps.status_code == 401, "the list of one's own taps has no reader without an account",
          str(anon_taps.status_code))

    took_back = c.delete(f"{BASE}/users/{uid_b}/like", headers=hp)
    check(took_back.status_code == 200
          and all(it["user_id"] != uid_b for it in took_back.json()["likes"]),
          "taking the tap back answers with the list that survives", str(took_back.status_code))

    # The write's own answer is not trusted as the state of the table: both ends are read again through
    # their doors, because a withdrawal that cleared only the author's list would leave Борис answering
    # a tap that no longer exists.
    after_taps = c.get(f"{BASE}/discover/liked", headers=hp)
    check(all(it["user_id"] != uid_b for it in after_taps.json()["likes"]),
          "the tapper no longer names the person", f"{len(after_taps.json()['likes'])} rows")

    # The bargain between this door and the screen, on every answer the walk collected: a page that
    # promises more rows names the link that reaches them, and a page that names none promises none.
    # `has_more` without a cursor is the defect this stage closed — the device reads it as «за ними ждут
    # другие» and has nothing to press — and a cursor with `has_more: false` would invite a page the
    # server has just said does not exist.
    promised = [narrow_body, turned_body, whole.json(), after_taps.json()]
    check(all(bool(b["has_more"]) == bool(b.get("next_cursor")) for b in promised),
          "no answer of this door promises rows it does not hand the way to",
          str([(b["has_more"], bool(b.get("next_cursor"))) for b in promised]))

    after_inbox = c.get(f"{BASE}/discover/liked-me", headers=hb)
    check(uid_p not in [it["user_id"] for it in after_inbox.json()["likes"]],
          "the person tapped no longer names the tapper", f"{len(after_inbox.json()['likes'])} rows")

    # And the same refusal the second release of a pass met: one answer for a tap that is not there and
    # for an id this account never touched, so the route is not a place to ask about other pairs.
    twice_tap = c.delete(f"{BASE}/users/{uid_b}/like", headers=hp)
    check(twice_tap.status_code == 404, "the second withdrawal is a refusal, not a second removal",
          str(twice_tap.status_code))

    # 5d-3. the same three sentences about the two doors this stage opened, and about the seal on a
    # link. Stage 123 taught one door to page; stage 126 taught the other three the same thing and
    # stopped believing the string the client brings back. The live path is where those two decisions
    # meet a real account: the inbox walk reaches the tap the first page left behind, a link from
    # another account or from another door is refused with the one sentence, and the sentence carries a
    # machine code a screen can act on — the device that hears `broken_page_link` drops its key and
    # re-reads the newest page, which is the only ask that can still reach the rows behind it.
    pace()
    from_a = c.post(f"{BASE}/users/{uid_p}/like", headers=ha)
    from_b = c.post(f"{BASE}/users/{uid_p}/like", headers=hb)
    check(from_a.status_code == 200 and from_b.status_code == 200,
          "two accounts tap the reader, so her inbox has a page to turn",
          f"{from_a.status_code}/{from_b.status_code}")

    inbox_head = c.get(f"{BASE}/discover/liked-me", headers=hp, params={"limit": 1}).json()
    check(len(inbox_head["likes"]) == 1 and inbox_head["has_more"] is True and inbox_head["next_cursor"],
          "the inbox answers a page and hands the way past it",
          f"{len(inbox_head['likes'])} rows, cursor={bool(inbox_head.get('next_cursor'))}")
    inbox_turned = c.get(f"{BASE}/discover/liked-me", headers=hp,
                         params={"limit": 1, "cursor": inbox_head["next_cursor"]}).json()
    first_in, second_in = inbox_head["likes"][0]["user_id"], inbox_turned["likes"][0]["user_id"]
    check(first_in != second_in and {first_in, second_in} == {uid_a, uid_b},
          "the link opens the tap the first page did not carry", f"{first_in} / {second_in}")
    check(inbox_turned["has_more"] is False and inbox_turned["next_cursor"] is None,
          "the inbox walk ends without leaving a link out", str(inbox_turned["next_cursor"]))

    # The seal's two bindings, on the wire rather than in a unit: a link is a place in one reader's
    # walk through one door. Борис's token carrying Галина's frontier would read his taps at her
    # boundary, and the inbox's link opened by the tap list would read the wrong half of the same
    # table — both used to be possible with a string nobody issued.
    stolen = c.get(f"{BASE}/discover/liked-me", headers=ha,
                   params={"limit": 1, "cursor": inbox_head["next_cursor"]})
    other_door = c.get(f"{BASE}/discover/liked", headers=hp,
                       params={"limit": 1, "cursor": inbox_head["next_cursor"]})
    typed = c.get(f"{BASE}/discover/liked-me", headers=hp, params={"cursor": "aGVsbG8gd29ybGQ"})
    bodies = {}
    for name, answer in (("foreign account", stolen), ("another door", other_door), ("hand-typed", typed)):
        check(answer.status_code == 422, f"a link from {name} is refused at the inbox",
              str(answer.status_code))
        bodies[name] = answer.json()["error"]
    check({b["code"] for b in bodies.values()} == {"broken_page_link"},
          "and all three refusals carry the one machine code a screen can act on",
          str({n: b["code"] for n, b in bodies.items()}))
    check({b["message"] for b in bodies.values()} == {"The link to the next page is broken."},
          "the refusal is one sentence whoever broke the link", str(sorted(b["message"] for b in bodies.values())))
    leaked = " ".join(json.dumps(b, ensure_ascii=False) for b in bodies.values()).lower()
    check(not any(word in leaked for word in
                  ("hmac", "signature", "sign", "kid", "secret", "expir", "version", "cursor", "key")),
          "and it names no part of the seal", leaked[:160])

    # The ceiling is the server's, so a device cannot ask a page wider than the door answers, and a
    # page of nothing is a refusal rather than an empty list that reads as the end of the walk.
    wide = c.get(f"{BASE}/discover/liked-me", headers=hp, params={"limit": 51})
    empty_page = c.get(f"{BASE}/discover/passed", headers=hp, params={"limit": 0})
    check(wide.status_code == 422 and empty_page.status_code == 422,
          "a page wider than the cap and a page of no rows are both refused",
          f"{wide.status_code}/{empty_page.status_code}")

    # A pass is the reader's own answer, and the door walks the same way: two people put back into her
    # list, one page of them, and the link that reaches the second. The second dismissal is seeded
    # here, not implied by the release below — a walk that reads one row and then releases two is a
    # walk that never crossed a page boundary at all.
    pass_a = c.post(f"{BASE}/users/{uid_a}/pass", headers=hp)
    pass_b = c.post(f"{BASE}/users/{uid_b}/pass", headers=hp)
    check(pass_a.status_code == 200 and pass_b.status_code == 200,
          "the reader dismisses two people, so her list has a page to turn",
          f"{pass_a.status_code}/{pass_b.status_code}")
    pass_head = c.get(f"{BASE}/discover/passed", headers=hp, params={"limit": 1}).json()
    check(len(pass_head["passed"]) == 1 and pass_head["has_more"] and pass_head["next_cursor"],
          "the pass list hands a page and the link behind it",
          f"{len(pass_head['passed'])} rows, cursor={bool(pass_head.get('next_cursor'))}")
    pass_turned = c.get(f"{BASE}/discover/passed", headers=hp,
                        params={"limit": 1, "cursor": pass_head["next_cursor"]}).json()
    check(len(pass_turned["passed"]) == 1
          and pass_turned["passed"][0]["user_id"] != pass_head["passed"][0]["user_id"],
          "and the walk names the second dismissal behind the link",
          str([it["user_id"] for it in pass_turned["passed"]]))
    check(pass_turned["has_more"] is False and pass_turned["next_cursor"] is None,
          "the pass walk ends without leaving a link out", str(pass_turned["next_cursor"]))

    # Nothing above is allowed to leave a row behind: the taps it read came from two accounts that
    # take them back, the passes it read are released, and every section after this one reads the same
    # inboxes expecting the state this walk found. The detail names all four answers and both lists,
    # because a walk that fails here has to say which door it failed to close.
    back_a = c.delete(f"{BASE}/users/{uid_p}/like", headers=ha)
    back_b = c.delete(f"{BASE}/users/{uid_p}/like", headers=hb)
    release_a = c.delete(f"{BASE}/users/{uid_a}/pass", headers=hp)
    release_b = c.delete(f"{BASE}/users/{uid_b}/pass", headers=hp)
    after_doors = c.get(f"{BASE}/discover/liked-me", headers=hp).json()
    after_passes = c.get(f"{BASE}/discover/passed", headers=hp).json()
    check(back_a.status_code == 200 and back_b.status_code == 200
          and release_a.status_code == 200 and release_b.status_code == 200
          and after_doors["likes"] == [] and after_doors["next_cursor"] is None
          and after_passes["passed"] == [] and after_passes["next_cursor"] is None,
          "the walk leaves both doors exactly as it found them",
          f"withdrawals {back_a.status_code}/{back_b.status_code}, releases "
          f"{release_a.status_code}/{release_b.status_code}, "
          f"{len(after_doors['likes'])} taps and {len(after_passes['passed'])} passes left")

    # 6. open public profile
    pub = c.get(f"{BASE}/users/{uid_b}", headers=ha)
    check(pub.status_code == 200 and pub.json().get("name") == "Борис", "public profile B", str(pub.status_code))

    # 7. like (one-directional -> no match yet)
    like1 = c.post(f"{BASE}/users/{uid_b}/like", headers=ha).json()
    check(like1["liked"] is True and like1["match"] is False, "A likes B (no match yet)", str(like1))

    # 7a. the tap reaches the account it pointed at. Before this route existed the deck only ever
    # showed the person going the other way, so A's like had no address at all: the row was written,
    # and nothing could read it back. The percent on the row is the one the tap was made carrying —
    # the same number the like answered, taken out of the row rather than scored again.
    inbox = c.get(f"{BASE}/discover/liked-me", headers=hb)
    check(inbox.status_code == 200, "B reads the taps that pointed at it", str(inbox.status_code))
    rows = inbox.json()["likes"]
    row = next((it for it in rows if it["user_id"] == uid_a), None)
    check(row is not None, "A's tap is on B's page", f"{len(rows)} rows")
    check(row is not None and row["compatibility"] == like1.get("compatibility"),
          "the row carries the percent the tap was made carrying",
          f"row={row and row['compatibility']} like={like1.get('compatibility')}")
    check(row is not None and row["liked_at"] != "",
          "the row says when the tap was written", str(row and row["liked_at"]))
    # The list belongs to an account, and nobody reads it without one: the row carries a name and a
    # photograph, so an anonymous answer here would hand out somebody's admirers to the street.
    anon = c.get(f"{BASE}/discover/liked-me")
    check(anon.status_code == 401, "the taps have no reader without an account", str(anon.status_code))

    # 8. B likes A -> real match. The answer is written through the deck's own door, which is what
    # the page's button does: this read shows the tap, the same route takes the answer.
    like2 = c.post(f"{BASE}/users/{uid_a}/like", headers=hb).json()
    check(like2["match"] is True and like2.get("match_id"), "B likes A -> MATCH", str(like2.get("match_id")))
    match_id = like2.get("match_id")

    # A pair that exists is no longer a tap waiting for an answer, so the row leaves the list on both
    # sides of it. The page reads the same rule the deck already applies, and a row left standing here
    # would be a button that likes somebody the account already matched with.
    inbox_b = c.get(f"{BASE}/discover/liked-me", headers=hb).json()["likes"]
    check(all(it["user_id"] != uid_a for it in inbox_b),
          "the answered tap leaves the reader's list", f"{len(inbox_b)} rows")
    inbox_a = c.get(f"{BASE}/discover/liked-me", headers=ha).json()["likes"]
    check(all(it["user_id"] != uid_b for it in inbox_a),
          "the same pair leaves the tapper's own list", f"{len(inbox_a)} rows")

    # 9. matches list
    ml = c.get(f"{BASE}/matches", headers=ha).json()
    check(any(m["match_id"] == match_id for m in ml["matches"]), "match in A list", f"{len(ml['matches'])} matches")

    # 9b. the pair list is a page too. This is the door that never had a ceiling because it never had
    # a limit: a screen asking for pairs got the whole account's history in one answer, and the day the
    # server started capping it the rows past the cap would simply stop existing. So the walk stands on
    # a list wider than one page and asks for the second row by the link, not by counting from the top.
    pace()
    tap_p = c.post(f"{BASE}/users/{uid_p}/like", headers=ha).json()
    tap_p_back = c.post(f"{BASE}/users/{uid_a}/like", headers=hp).json()
    check(tap_p.get("liked") is True and tap_p_back.get("match") is True,
          "a second pair forms, so the list has more rows than one page",
          f"{tap_p.get('liked')}/{tap_p_back.get('match')}")
    second_pair = tap_p_back.get("match_id")

    pairs_head = c.get(f"{BASE}/matches", headers=ha, params={"limit": 1})
    pairs_body = pairs_head.json()
    check(pairs_head.status_code == 200 and len(pairs_body["matches"]) == 1
          and pairs_body["has_more"] is True and pairs_body["next_cursor"],
          "the pair list answers a page of the size it was asked for",
          f"{len(pairs_body.get('matches', []))} rows, "
          f"has_more={pairs_body.get('has_more')} cursor={bool(pairs_body.get('next_cursor'))}")
    pairs_turned = c.get(f"{BASE}/matches", headers=ha,
                         params={"limit": 1, "cursor": pairs_body["next_cursor"]}).json()
    turned_ids = [m["match_id"] for m in pairs_body["matches"]] + [m["match_id"] for m in pairs_turned["matches"]]
    check(len(turned_ids) == len(set(turned_ids)) and set(turned_ids) == {match_id, second_pair},
          "the link opens the pair the first page left behind", str(turned_ids))
    check(pairs_turned["has_more"] is False and pairs_turned["next_cursor"] is None,
          "the pair walk ends without leaving a link out", str(pairs_turned["next_cursor"]))
    pairs_dead = c.get(f"{BASE}/matches", headers=ha, params={"cursor": "aGVsbG8gd29ybGQ"})
    check(pairs_dead.status_code == 422 and pairs_dead.json()["error"]["code"] == "broken_page_link",
          "the pair door refuses a link it never issued", str(pairs_dead.status_code))

    # The pair that was formed to widen the list goes back out of it, and the door that ends a pair is
    # the one the app already uses: the row, both taps and the conversation leave together, so both
    # accounts are left exactly as section 8 found them.
    ended = c.delete(f"{BASE}/matches/{second_pair}", headers=ha)
    list_a = c.get(f"{BASE}/matches", headers=ha).json()["matches"]
    list_p = c.get(f"{BASE}/matches", headers=hp).json()["matches"]
    inbox_p_after = c.get(f"{BASE}/discover/liked-me", headers=hp).json()["likes"]
    check(ended.status_code == 204 and [m["match_id"] for m in list_a] == [match_id]
          and all(m["match_id"] != second_pair for m in list_p) and inbox_p_after == [],
          "the extra pair leaves no row, no tap and no second list behind",
          f"end {ended.status_code}, A has {len(list_a)} pairs, probe has {len(list_p)} "
          f"and {len(inbox_p_after)} taps")

    # 10. compatibility for the match
    comp = c.get(f"{BASE}/matches/{match_id}/compatibility", headers=ha).json()
    check(
        0 <= comp["overall"] <= 100 and comp["engine_version"] == 1 and len(comp["categories"]) >= 5,
        "compatibility engine",
        f"overall={comp['overall']}% engine=v{comp['engine_version']} cats={len(comp['categories'])}",
    )
    wsum = round(sum(cat["weight"] for cat in comp["categories"]), 6)
    check(abs(wsum - 1.0) < 1e-6, "category weights sum to 1.0", str(wsum))
    check(len(comp["shared_interests"]) > 0, "shared interests present", str(comp["shared_interests"][:4]))

    # determinism: same call -> same overall
    comp2 = c.get(f"{BASE}/matches/{match_id}/compatibility", headers=ha).json()
    check(comp2["overall"] == comp["overall"], "compatibility is deterministic", f"{comp['overall']}=={comp2['overall']}")

    # 10b. the pair map. The canvas both partners open reads this document, so a journey that
    # promises the product chain has no dead ends has to walk into it too: one map for the two of
    # them, the engine's own percent and weight per band, and a node that explains itself in the
    # unit the mark above its sentence prints.
    uni = c.get(f"{BASE}/matches/{match_id}/universe", headers=ha)
    check(uni.status_code == 200, "universe map opens for A", str(uni.status_code))
    ua = uni.json()
    ub = c.get(f"{BASE}/matches/{match_id}/universe", headers=hb).json()
    check(ub == ua, "both partners open one map, not two mirrors", f"{len(ua['layers'])} layers")
    check({ua["a_user_id"], ua["b_user_id"]} == {uid_a, uid_b}, "the two worlds are the two of them",
          f"{ua['a_user_id'][:8]} / {ua['b_user_id'][:8]}")
    check(ua["overall"] == comp["overall"] and ua["engine_version"] == comp["engine_version"],
          "the map arrives with the percent the pair has", f"map={ua['overall']} engine={comp['overall']}")
    band = {cat["category"]: cat for cat in comp["categories"]}
    check(len(ua["layers"]) == len(band) and all(l["category"] in band for l in ua["layers"]),
          "the map shows the bands the engine scored", str([l["category"] for l in ua["layers"]]))
    moved = [(l["category"], l["score"], band[l["category"]]["score"], l["weight"],
              band[l["category"]]["weight"], l["has_data"], band[l["category"]]["has_data"])
             for l in ua["layers"]
             if l["score"] != band[l["category"]]["score"] or l["weight"] != band[l["category"]]["weight"]
             or l["has_data"] != band[l["category"]]["has_data"]]
    check(not moved, "no second engine sits behind the map", str(moved[:3]))
    check(abs(sum(l["weight"] for l in ua["layers"]) - 1.0) < 1e-6,
          "map weights sum to 1.0", str(round(sum(l["weight"] for l in ua["layers"]), 6)))

    nodes = [(l, n) for l in ua["layers"] for n in l["nodes"]]
    check(len(nodes) >= 10, "the map has answers to draw", f"{len(nodes)} nodes")
    scale_offenders = [f"{l['category']}/{n['key']}" for l, n in nodes if _SCALE_VALUE.search(n["evidence"])]
    check(not scale_offenders, "every node explains itself in percents", str(scale_offenders[:3]))
    blank = [f"{l['category']}/{n['key']}" for l, n in nodes if not n["evidence"].strip()]
    check(not blank, "no node opens an empty explanation", str(blank[:3]))
    words = {n["connection"] for _, n in nodes}
    check(words <= _CONNECTIONS, "connection words are the four the screen splits on", str(sorted(words)))
    check("unknown" in words, "the map had an absence to draw on this path", str(sorted(words)))
    mismatched = [f"{l['category']}/{n['key']}" for l, n in nodes
                  if (n["connection"] == "unknown") is n["has_data"]]
    check(not mismatched, "an absence is never drawn as a meeting", str(mismatched[:3]))
    silent_with_number = [f"{l['category']}/{n['key']}" for l, n in nodes
                          if n["connection"] == "unknown" and re.search(r"\d", n["evidence"])]
    check(not silent_with_number, "an absence explains itself without a number", str(silent_with_number[:3]))
    off_scale = [(n["key"], n["a_value"], n["b_value"]) for _, n in nodes
                 if any(v is not None and not 0.0 <= v <= 1.0 for v in (n["a_value"], n["b_value"]))]
    check(not off_scale, "node answers stay on the 0..1 scale", str(off_scale[:3]))
    unnamed = [n["key"] for _, n in nodes if n["label"] == n["key"]]
    check(not unnamed, "every node is named, not keyed", str(unnamed[:3]))
    cov_wrong = [(l["category"], l["coverage"]) for l in ua["layers"]
                 if not 0.0 <= l["coverage"] <= 1.0
                 or abs(l["coverage"] - (sum(1 for n in l["nodes"] if n["has_data"]) / max(1, len(l["nodes"])))) > 1e-6]
    check(not cov_wrong, "coverage counts the compared nodes and sits beside the percent", str(cov_wrong[:3]))

    # 10b. The pair reads itself once. Compatibility, the two people and the count of plans come
    # from one document instead of three screens each asking for the same rows, so the checks here
    # are all about agreement between the two doors: same people in the same order for both halves,
    # the same percent and the same completeness as the compatibility screen just printed, and a
    # plan count that matches what the pair's own plan list carries at that moment.
    prof_a = c.get(f"{BASE}/matches/{match_id}/profile", headers=ha).json()
    prof_b = c.get(f"{BASE}/matches/{match_id}/profile", headers=hb).json()
    check(str(prof_a["match_id"]) == str(match_id),
          "the profile answers about the pair it was asked about", str(prof_a["match_id"]))
    order_a = [p["user_id"] for p in prof_a["people"]]
    order_b = [p["user_id"] for p in prof_b["people"]]
    check(order_a == order_b and len(set(order_a)) == 2,
          "a pair is one object: both halves read the same people in the same order",
          f"{order_a} vs {order_b}")
    digest = prof_a["compatibility"]
    check(digest["overall"] == comp["overall"],
          "the profile's number is the number the compatibility screen prints",
          f"{digest['overall']} vs {comp['overall']}")
    check(digest["engine_version"] == comp["engine_version"],
          "both readings come from one engine version", str(digest.get("engine_version")))
    check(digest["bands_measured"] == comp["bands_measured"]
          and digest["measured_weight"] == comp["measured_weight"],
          "completeness travels identically through both doors",
          f"{digest['bands_measured']}/{comp['bands_measured']}")
    plans_now = c.get(f"{BASE}/matches/{match_id}/plans", headers=ha).json().get("plans", [])
    check(prof_a["plans_total"] == len(plans_now),
          "the profile counts the plans the pair's own list carries",
          f"{prof_a['plans_total']} vs {len(plans_now)}")
    check(bool(digest["starter"]) and any(ch.isalpha() for ch in digest["starter"]),
          "the pair is offered a place to start", digest["starter"][:60])

    # 11. chat: A sends, B reads, B replies
    m1 = c.post(f"{BASE}/matches/{match_id}/messages", headers=ha, json={"body": "Привет! Это E2E сообщение."})
    check(m1.status_code in (200, 201) and m1.json()["is_own"] is True, "A sends message", str(m1.status_code))
    hist_b = c.get(f"{BASE}/matches/{match_id}/messages", headers=hb).json()
    check(any(m["body"].startswith("Привет") for m in hist_b["messages"]), "B sees A message", f"{len(hist_b['messages'])} msgs")
    unread = [m for m in hist_b["messages"] if not m["is_own"] and not m["is_read"]]
    check(len(unread) >= 1, "B has unread", str(len(unread)))
    rd = c.post(f"{BASE}/matches/{match_id}/read", headers=hb)
    check(rd.status_code in (200, 204), "B marks read", str(rd.status_code))
    m2 = c.post(f"{BASE}/matches/{match_id}/messages", headers=hb, json={"body": "Привет, Анна! Получено."})
    check(m2.status_code in (200, 201), "B replies", str(m2.status_code))
    hist_a = c.get(f"{BASE}/matches/{match_id}/messages", headers=ha).json()
    check(len(hist_a["messages"]) >= 2, "A sees full thread", f"{len(hist_a['messages'])} msgs")

    # 11b. realtime on the same pair; C exists only to be kept out of the room
    rc = c.post(f"{BASE}/auth/register", json={"email": f"e2e.c.{stamp}@befosmail.com", "password": pw,
                                               "password_confirm": pw, "consent_version": CONSENT_VERSION})
    check(rc.status_code in (200, 201), "register C (a stranger to the pair)", str(rc.status_code))
    tok_c = rc.json()["tokens"]["access_token"]
    realtime(match_id, uid_a, uid_b, tok_a, tok_b, tok_c, c)
    # 11c. a sentence the pair can unsay, and the half who cannot say it for the other. The route is
    # new with stage 111, and what it promises is not a row moving but a row leaving: only a second
    # open screen can show that the words went with it.
    a_typed_line_is_taken_back(match_id, uid_a, uid_b, tok_a, tok_b, c)
    # 11d. a line that arrives while the peer's app is closed: storage, cursor, statuses, ack.
    delivery_journey(c, ha, hb, match_id, stamp)
    observability_journey(c, tok_a, uid_a, stamp)
    pagination_journey(c, ha, stamp)
    stranger_map = c.get(f"{BASE}/matches/{match_id}/universe",
                         headers={"Authorization": f"Bearer {tok_c}"}).status_code
    check(stranger_map == 404, "the map is not open to a stranger", str(stranger_map))
    # The inbox is a door with a reader, not a window onto the whole app: C holds a valid session and
    # is answered honestly, and the honest answer is that nobody pointed a tap at C. A and B had taps
    # on this very account minutes earlier, so a list that leaked them here would be one global queue
    # wearing an account's name.
    inbox_c = c.get(f"{BASE}/discover/liked-me", headers={"Authorization": f"Bearer {tok_c}"})
    check(inbox_c.status_code == 200, "the stranger is answered with its own list", str(inbox_c.status_code))
    c_rows = inbox_c.json()["likes"]
    check(all(it["user_id"] not in (uid_a, uid_b) for it in c_rows),
          "the pair's taps stay out of the stranger's list", f"{len(c_rows)} rows")
    cd = c.delete(f"{BASE}/users/me", headers={"Authorization": f"Bearer {tok_c}"})
    check(cd.status_code == 200, "the stranger account is deleted again", str(cd.status_code))

    # 12. recommendations
    recs = c.get(f"{BASE}/matches/{match_id}/recommendations", headers=ha).json()
    rl = recs["recommendations"]
    check(len(rl) > 0 and all("reasons" in r for r in rl), "recommendations with reasons", f"{len(rl)} recs")
    positions = [r["position"] for r in rl]
    check(positions == sorted(positions), "recommendations ordered by position", str(positions[:5]))
    top = rl[0]
    check(len(top["reasons"]) > 0, "top rec has explanation", str(top["reasons"][:2]))
    sel = c.post(f"{BASE}/matches/{match_id}/recommendations/{top['activity']['id']}/select", headers=ha)
    check(sel.status_code in (200, 204), "select recommendation", str(sel.status_code))
    # The write above has a reader now: reopening the tab has to show the card as already
    # proposed, which is what stops the app from sending the same idea into this chat twice.
    reopened = c.get(f"{BASE}/matches/{match_id}/recommendations", headers=ha).json()["recommendations"]
    tapped = [r for r in reopened if r["activity"]["id"] == top["activity"]["id"]]
    check(len(tapped) == 1 and tapped[0]["selected"] is True,
          "the reopened page reads A's tap back", str([r.get("selected") for r in tapped]))

    # 12c. the hour the pair agrees on belongs to the conversation, not only to the card.
    plan_activity_id = top["activity"]["id"]
    plan_title = top["activity"]["title"]
    evening = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
    # The plan walk is the densest stretch of this path — two screens, one chat and a decade of
    # taps per screen — so it gets a window of its own instead of sharing one with the deck, the
    # map and the report that come before it.
    pace()
    agreed_hour_reaches_the_chat(match_id, tok_a, tok_b, plan_activity_id, plan_title,
                                 f"{evening}T19:00:00+00:00", f"{evening}T21:00:00+00:00", c)
    pace()

    # 12b. A re-takes the test with the other half of the answers. A pair's percent is a
    # stored number that two screens read, so this is where the stored copy could be caught
    # disagreeing with the compatibility screen, which computes live on every request.
    retook = [{"question_id": q["id"], "option_id": q["options"][-1]["id"]} for q in qs if q["options"]]
    c.post(f"{BASE}/tests/answers", headers=ha, json={"answers": retook})
    comp_now = c.get(f"{BASE}/matches/{match_id}/compatibility", headers=ha).json()
    row = next(m for m in c.get(f"{BASE}/matches", headers=ha).json()["matches"] if m["match_id"] == match_id)
    check(
        row["compatibility"] == comp_now["overall"],
        "match list shows the percent the pair has now",
        f"list={row['compatibility']} live={comp_now['overall']} (was {comp['overall']})",
    )
    # The canvas reads the same live derivation, so a re-take has to move the map and the stored
    # percent together — a map that kept the old document would show the pair a pair that no longer
    # exists.
    map_now = c.get(f"{BASE}/matches/{match_id}/universe", headers=ha).json()
    check(map_now["overall"] == comp_now["overall"],
          "the map follows the re-taken test", f"map={map_now['overall']} live={comp_now['overall']}")

    # 12d. a complaint, from the same pair, into the one door that can read it. The journey has
    # walked the tap that writes a report ever since stage 96; it never walked what happens after it.
    mod = complaint_reaches_a_moderator(c, ha, hb, uid_a, uid_b, f"e2e.d.{stamp}@befosmail.com", pw)

    # 12e. A pair can end without anybody being blocked. Until stage 105 the only door out of a pair
    # was the block, and a block writes a wall one person cannot climb back over: people who simply
    # stopped fitting each other had no honest way to say so. This is that other door — the row goes,
    # the conversation and the pair's plans go with it, both likes go with it, and neither profile
    # closes, so starting over takes two taps and not one.
    gone = c.delete(f"{BASE}/matches/{match_id}", headers=ha)
    check(gone.status_code == 204 and gone.content == b"", "A ends the pair without blocking B", str(gone.status_code))
    lists_after = [[m["match_id"] for m in c.get(f"{BASE}/matches", headers=h).json()["matches"]] for h in (ha, hb)]
    check(all(match_id not in lst for lst in lists_after), "the pair is out of both lists",
          str([len(lst) for lst in lists_after]))
    read_after = [c.get(f"{BASE}/matches/{match_id}/messages", headers=h).status_code for h in (ha, hb)]
    check(read_after == [404, 404], "the conversation answers a pair that is not there", str(read_after))
    sees_b = c.get(f"{BASE}/users/{uid_b}", headers=ha).status_code
    check(sees_b == 200, "the ex-partner is not blocked, only left", str(sees_b))
    if mod["report_id"]:
        kept_rec = c.get(f"{BASE}/reports/{mod['report_id']}", headers=mod["hd"])
        check(kept_rec.status_code == 200,
              "a complaint filed before the unmatch stands for the moderator", str(kept_rec.status_code))
    one_side = c.post(f"{BASE}/users/{uid_b}/like", headers=ha).json()
    check(one_side.get("liked") is True and one_side.get("match") is False,
          "one more tap from one person does not bring the pair back",
          f"liked={one_side.get('liked')} match={one_side.get('match')}")
    other_side = c.post(f"{BASE}/users/{uid_a}/like", headers=hb).json()
    check(other_side.get("match") is True and other_side.get("match_id") not in (None, match_id),
          "two taps build a new pair under a new id", str(other_side.get("match_id")))
    # The rest of the journey walks the living pair, not the one that was ended.
    match_id = other_side["match_id"]

    # 13. IDOR: B cannot read A's private match with someone else / cross-account safety
    # A blocked-user flow
    blk = c.post(f"{BASE}/users/{uid_b}/block", headers=ha)
    check(blk.status_code == 200, "A blocks B", str(blk.status_code))
    maps_after = [c.get(f"{BASE}/matches/{match_id}/universe", headers=h).status_code for h in (ha, hb)]
    check(maps_after == [404, 404], "a dissolved pair has no map left to open", str(maps_after))
    named_after = c.put(f"{BASE}/matches/{match_id}/recommendations/{plan_activity_id}/time",
                        headers=ha, json={"when": f"{evening}T19:00:00+00:00"}).status_code
    check(named_after in (403, 404, 409), "a dissolved pair names no new hour", str(named_after))
    unblk_ok = c.get(f"{BASE}/users/{uid_b}", headers=ha).status_code
    check(unblk_ok in (200, 403, 404), "profile access after block is defined", str(unblk_ok))

    # 14. visibility toggle (backend field is `hidden`)
    vis = c.post(f"{BASE}/users/me/visibility", headers=ha, json={"hidden": True})
    check(vis.status_code == 200, "A hides profile", str(vis.status_code))
    vis2 = c.post(f"{BASE}/users/me/visibility", headers=ha, json={"hidden": False})
    check(vis2.status_code == 200, "A unhides profile", str(vis2.status_code))

    # 15. auth refresh (flat TokenPair) + logout (needs refresh_token body) + login again
    rf = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_a})
    check(rf.status_code == 200 and "access_token" in rf.json(), "refresh token", str(rf.status_code))
    lo = c.post(f"{BASE}/auth/logout", headers=ha, json={"refresh_token": ref_a})
    check(lo.status_code in (200, 204), "logout A", str(lo.status_code))
    la2 = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw})
    check(la2.status_code == 200, "login A again", str(la2.status_code))
    tok_a2 = la2.json()["tokens"]["access_token"]
    ref_a2 = la2.json()["tokens"]["refresh_token"]
    ha2 = {"Authorization": f"Bearer {tok_a2}"}

    # 15b. the account's own word, changed on the live server. The step runs on the session step 15
    # opened again, so the erasure is measured against a pair that had already been used rather than
    # against a registration nobody signed in from. The walk waits first: seven auth calls in a row is
    # a density a phone never produces, and a 429 here has to stay a defect.
    pace()
    pw_new = "RotatedW0rd!456"
    guess = c.post(f"{BASE}/auth/change-password", headers=ha2, json={
        "old_password": "NotTheirWord123", "new_password": pw_new, "password_confirm": pw_new})
    check(guess.status_code == 401, "a wrong guess at the old word changes nothing", str(guess.status_code))
    old_still_opens = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw})
    check(old_still_opens.status_code == 200, "the account keeps its word after a failed guess",
          str(old_still_opens.status_code))
    rotated = c.post(f"{BASE}/auth/change-password", headers=ha2, json={
        "old_password": pw, "new_password": pw_new, "password_confirm": pw_new})
    check(rotated.status_code == 204 and rotated.content == b"", "A changes its own word",
          str(rotated.status_code))
    refresh_dies = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_a2})
    check(refresh_dies.status_code == 401, "the session the change was made from cannot renew itself",
          str(refresh_dies.status_code))
    old_refused = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw})
    check(old_refused.status_code == 401, "the old word no longer opens the account",
          str(old_refused.status_code))
    new_opens = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_new})
    check(new_opens.status_code == 200, "the new word does", str(new_opens.status_code))
    # The hour already handed out is not taken back: the access token the pair is standing on stays
    # valid until its own expiry, which is the boundary stage 109 names as open rather than closed.
    still_reading = c.get(f"{BASE}/users/me", headers=ha2)
    check(still_reading.status_code == 200, "a token issued before the change is not recalled by it",
          str(still_reading.status_code))
    partner_untouched = c.get(f"{BASE}/users/me", headers=hb)
    check(partner_untouched.status_code == 200, "one account's word is not the other one's door",
          str(partner_untouched.status_code))

    # 15c. the account reads which devices hold its own session, and ends them by name. Two sign-ins
    # with two different User-Agent strings is the shape the Android client now sends, and the list is
    # the only place the account sees what those strings left behind. The walk starts from a fresh
    # minute: the reads and the writes here are auth calls, and the 20-a-minute window is the rule
    # stage 46 measured rather than something this script negotiates.
    pace()
    ua_phone = {"User-Agent": "BeFoS/1.0.0 (Pixel 7, Android 14)"}
    ua_tablet = {"User-Agent": "BeFoS/1.0.0 (SM-X213, Android 13)"}
    phone = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_new}, headers=ua_phone)
    check(phone.status_code == 200, "A signs in from the first device", str(phone.status_code))
    tok_phone = phone.json()["tokens"]["access_token"]
    ref_phone = phone.json()["tokens"]["refresh_token"]
    hp = {"Authorization": f"Bearer {tok_phone}"}
    tablet = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_new}, headers=ua_tablet)
    check(tablet.status_code == 200, "A signs in from the second device", str(tablet.status_code))
    ref_tablet = tablet.json()["tokens"]["refresh_token"]

    listed = c.get(f"{BASE}/auth/sessions", headers=hp)
    check(listed.status_code == 200, "the account reads its own list of devices", str(listed.status_code))
    rows = listed.json()["sessions"]
    devices = {row["device"] for row in rows}
    check(ua_phone["User-Agent"] in devices and ua_tablet["User-Agent"] in devices,
          "both devices the account signed in from are named by what they said", str(sorted(devices))[:160])
    current_rows = [row for row in rows if row["current"]]
    check(len(current_rows) == 1, "exactly one row is this device", str(len(current_rows)))
    check(bool(current_rows) and current_rows[0]["device"] == ua_phone["User-Agent"],
          "the badge stands on the row the request itself comes from",
          str(current_rows[0]["device"]) if current_rows else "")
    check(listed.json()["has_more"] is False, "a list that fits says it fits",
          str(listed.json())[:80])
    anon = c.get(f"{BASE}/auth/sessions")
    check(anon.status_code == 401, "a stranger gets no look at somebody's devices", str(anon.status_code))
    other_rows = [row for row in rows if not row["current"]]
    tablet_id = other_rows[0]["id"] if other_rows else "s-none"
    foreign = c.post(f"{BASE}/auth/sessions/{tablet_id}/revoke", headers=hb)
    check(foreign.status_code >= 400, "a partner's token cannot end this account's row",
          str(foreign.status_code))
    still_there = c.get(f"{BASE}/auth/sessions", headers=hp)
    check(still_there.status_code == 200 and tablet_id in {row["id"] for row in still_there.json()["sessions"]},
          "the refusal changed nothing about the row it named", str(still_there.status_code))
    ended = c.post(f"{BASE}/auth/sessions/{tablet_id}/revoke", headers=hp)
    check(ended.status_code == 204 and ended.content == b"", "A ends the second device by its id",
          str(ended.status_code))
    after = c.get(f"{BASE}/auth/sessions", headers=hp)
    check(tablet_id not in {row["id"] for row in after.json()["sessions"]},
          "the cut row is gone from the next read", str([r["device"] for r in after.json()["sessions"]])[:120])
    dead_refresh = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_tablet})
    check(dead_refresh.status_code == 401, "the ended device cannot renew itself", str(dead_refresh.status_code))
    alive_refresh = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_phone})
    check(alive_refresh.status_code == 200, "the device that stayed is untouched by the cut",
          str(alive_refresh.status_code))
    gone_id = c.post(f"{BASE}/auth/sessions/{tablet_id}/revoke", headers=hp)
    check(gone_id.status_code == 404, "ending the same row twice is one refusal, not a second erasure",
          str(gone_id.status_code))
    sweep = c.post(f"{BASE}/auth/sessions/revoke-all", headers=hp)
    check(sweep.status_code == 204 and sweep.content == b"", "A ends every session it holds",
          str(sweep.status_code))
    emptied = c.get(f"{BASE}/auth/sessions", headers=hp)
    check(emptied.status_code == 200 and emptied.json()["sessions"] == [],
          "the sweep leaves the account no live rows, this device among them",
          str(len(emptied.json()["sessions"])))
    swept_refresh = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_phone})
    check(swept_refresh.status_code == 401, "the device that fired the sweep is signed out at its next refresh",
          str(swept_refresh.status_code))
    # The hour already handed out still opens the account's own data — the boundary stage 109 names and
    # stage 110 inherits: sessions are revoked, access tokens expire on their own.
    token_survives = c.get(f"{BASE}/users/me", headers=hp)
    check(token_survives.status_code == 200, "an access token is not recalled by a sweep it was made with",
          str(token_survives.status_code))
    # Step 17 deletes the account from the token this stretch started on, so the walk signs in once
    # more before handing the rest of it over.
    pace()
    reopened = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_new}, headers=ua_phone)
    check(reopened.status_code == 200, "the account still opens with its own word", str(reopened.status_code))
    tok_a2 = reopened.json()["tokens"]["access_token"]
    ha2 = {"Authorization": f"Bearer {tok_a2}"}
    # The fresh sign-in writes exactly one row: the sweep really took the account's whole list, and the
    # row it left standing belongs to the new pair rather than to a device nobody has since ended.
    fresh_list = c.get(f"{BASE}/auth/sessions", headers=ha2)
    check(fresh_list.status_code == 200 and len(fresh_list.json()["sessions"]) == 1,
          "one new sign-in leaves one live row", str(len(fresh_list.json().get("sessions", []))))

    # 15d. The account takes its own rows out. Everything the walk wrote is in this file — the answers
    # it gave, the card it tapped, the device it is reading from — and it is the only thing a person is
    # left holding once the erasure below has run. The shape of the answer is part of the contract: a
    # document a browser or another app can open has to arrive as a file, name its own format, and carry
    # no key of the account it describes.
    pace()
    taken = c.get(f"{BASE}/users/me/export", headers=ha2)
    check(taken.status_code == 200, "the account reads its own rows back before the erasure", str(taken.status_code))
    handed = taken.headers.get("content-disposition", "")
    check(handed.startswith('attachment; filename="befos-account-') and handed.endswith('.json"'),
          "the answer arrives as a file to keep, not a page to render", handed[:90])
    document = taken.json()
    check(document.get("format") == "befos.account-export/1" and bool(document.get("generated_at")),
          "the file says which app wrote it and at what moment",
          f"{document.get('format')} {document.get('generated_at')}")
    counts = document.get("counts", {})
    check(counts.get("questionnaire_answers", 0) > 0 and counts.get("taps_given", 0) > 0,
          "the rows this walk wrote stand in the file",
          f"answers={counts.get('questionnaire_answers')} taps={counts.get('taps_given')}")
    raw = taken.text
    check("password_hash" not in raw and "token_hash" not in raw and "access_token" not in raw
          and document.get("account", {}).get("email") == email_a,
          "the file names the account and carries neither of its keys",
          str(document.get("account", {}).get("email")))
    rows_out = document.get("sessions", [])
    check(len(rows_out) == 1 and rows_out[0]["device"] == ua_phone["User-Agent"] and rows_out[0]["current"] is True,
          "the file knows which device it was gathered from",
          str([(r["device"], r.get("current")) for r in rows_out])[:160])

    # 15e. the lost word comes back through the letter, on the live server. The request learns
    # nothing about whether the address holds an account; the letter carries a code that works once;
    # spending it ends every session the account held, and the old word stops opening the door.
    pace()
    before_recovery = c.post(f"{BASE}/auth/login",
                             json={"email": email_a, "password": pw_new}, headers=ua_tablet)
    check(before_recovery.status_code == 200, "a session is open before the recovery",
          str(before_recovery.status_code))
    ref_before_recovery = before_recovery.json()["tokens"]["refresh_token"]

    asked = c.post(f"{BASE}/auth/password-reset/request", json={"email": email_a})
    check(asked.status_code == 202 and asked.json().get("accepted") is True
          and asked.json().get("expires_in_seconds", 0) > 0,
          "the recovery door takes an address and names the window", str(asked.json())[:90])
    nobody = c.post(f"{BASE}/auth/password-reset/request",
                    json={"email": f"e2e.nobody.{stamp}@befosmail.com"})
    check(nobody.status_code == 202 and nobody.json() == asked.json(),
          "an address with no account hears the same answer, down to the window",
          str(nobody.json())[:90])

    reset_code = letter_code(email_a, RESET_SUBJECT)
    check(len(reset_code) == 12, "the letter carries a code of twelve characters", f"{len(reset_code)}")

    pw_recovered = "Recovered!789"
    recovered = c.post(f"{BASE}/auth/password-reset/confirm",
                       json={"code": reset_code, "new_password": pw_recovered,
                             "password_confirm": pw_recovered})
    check(recovered.status_code == 204 and recovered.content == b"",
          "the code trades for the new word, once", str(recovered.status_code))
    spent = c.post(f"{BASE}/auth/password-reset/confirm",
                   json={"code": reset_code, "new_password": "AnotherW0rd!1",
                         "password_confirm": "AnotherW0rd!1"})
    check(spent.status_code == 401, "the same code does not trade again", str(spent.status_code))
    old_after = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_new})
    check(old_after.status_code == 401, "the old word stopped opening the account", str(old_after.status_code))
    new_after = c.post(f"{BASE}/auth/login", json={"email": email_a, "password": pw_recovered})
    check(new_after.status_code == 200, "the new one does", str(new_after.status_code))
    ended = c.post(f"{BASE}/auth/refresh", json={"refresh_token": ref_before_recovery})
    check(ended.status_code == 401, "the sessions the old word opened ended with it", str(ended.status_code))

    # 15f. Stage 132: the empty deck names its world, and one personal door opens one account.
    #
    # The stand is seeded, so `no_one_yet` and `audience_preparing` cannot be produced here without
    # deleting the catalogue the rest of this walk uses; those two are pinned by the pytest file
    # `test_the_empty_deck_names_why_and_offers_a_door.py`. The reasons below are produced on fresh
    # accounts, and every value read back is the server's — no bucket is computed in this script.
    pace()
    suffix = f"{stamp}-s132"
    email_e = f"e2e.empty.viewer.{suffix}@befosmail.com"
    email_f = f"e2e.empty.peer.{suffix}@befosmail.com"
    email_g = f"e2e.empty.guest.{suffix}@befosmail.com"
    empty_city = f"Город-Пустой-{stamp}"

    e_account = register_account(c, email_e)
    e_token = e_account["tokens"]["access_token"]
    he = {"Authorization": f"Bearer {e_token}"}
    confirm_account(c, email_e, e_token)
    # The diagnosis is only asked of a page that came back empty. These filters make the shell's
    # deck empty without touching the gate being measured: verified, onboarded? no.
    empty_filters = c.patch(f"{BASE}/users/me", headers=he, json={
        "age_min": 99, "age_max": 99,
        "gender_preference": ["male", "female", "nonbinary", "other"],
        "city_preference": "",
    })
    check(empty_filters.status_code == 200, "the shell can narrow its deck before onboarding",
          str(empty_filters.status_code))
    shell = c.get(f"{BASE}/discover", params={"limit": 5}, headers=he).json()
    check(shell["items"] == [] and shell["empty"]["reason"] == "onboarding_incomplete",
          "a confirmed shell with no questionnaire is told which gate it stands at",
          str(shell.get("empty")))

    f_account = register_account(c, email_f)
    f_token = f_account["tokens"]["access_token"]
    hf = {"Authorization": f"Bearer {f_token}"}
    confirm_account(c, email_f, f_token)
    f_me = ready_account(c, f_account, name="Фёдор", gender="male", pref=["female"],
                         city=empty_city, interests=shared, tag="F")
    e_me = ready_account(c, e_account, name="Елена", gender="female", pref=["male"],
                         city=empty_city, interests=shared, tag="E")

    narrow = c.patch(f"{BASE}/users/me", headers=he, json={
        "age_min": 99, "age_max": 99,
        "gender_preference": ["male", "female", "nonbinary", "other"],
        "city_preference": "",
    })
    too_narrow = c.get(f"{BASE}/discover", params={"limit": 5}, headers=he).json()
    check(narrow.status_code == 200 and too_narrow["items"] == []
          and too_narrow["empty"]["reason"] == "filters_too_narrow",
          "age 99..99 is named as the filters, not as an empty product", str(too_narrow.get("empty")))

    nowhere = c.patch(f"{BASE}/users/me", headers=he, json={
        "age_min": 18, "age_max": 99,
        "gender_preference": ["male", "female", "nonbinary", "other"],
        "city_preference": f"Нигде-{stamp}",
    })
    city_empty = c.get(f"{BASE}/discover", params={"limit": 5}, headers=he).json()
    check(nowhere.status_code == 200 and city_empty["items"] == []
          and city_empty["empty"]["reason"] == "city_filter_empty"
          and city_empty["empty"]["can_widen_filters"] is True,
          "a search city nobody lives in names the city, and offers to widen it",
          str(city_empty.get("empty")))

    together = c.patch(f"{BASE}/users/me", headers=he, json={
        "age_min": f_me["age"], "age_max": f_me["age"],
        "gender_preference": ["male"], "city_preference": empty_city,
    })
    one_card = c.get(f"{BASE}/discover", params={"limit": 50}, headers=he).json()
    check(together.status_code == 200
          and [it["user_id"] for it in one_card["items"]] == [f_account["user"]["id"]],
          "the narrowed deck finds the one account that matches it",
          str([it["user_id"] for it in one_card["items"]]))
    passed = c.post(f"{BASE}/users/{f_account['user']['id']}/pass", headers=he)
    check(passed.status_code == 200 and passed.json().get("passed") is True,
          "the viewer answers the one card in its deck", str(passed.status_code))

    exhausted = c.get(f"{BASE}/discover", params={"limit": 50}, headers=he).json()
    check(exhausted["items"] == [] and exhausted["empty"]["reason"] == "exhausted",
          "a deck whose one matching card was answered is exhausted, not a product with nobody",
          str(exhausted.get("empty")))


    waiting = c.post(f"{BASE}/discover/waitlist", headers=he, json={"city": "Казань"})
    marked = c.get(f"{BASE}/discover/waitlist", headers=he)
    check(waiting.status_code == 200 and waiting.json().get("joined") is True
          and waiting.json().get("city") == "Казань"
          and marked.status_code == 200 and marked.json() == waiting.json(),
          "the waiting mark reads back as the account's own row, unchanged",
          str(waiting.json()))
    homed = c.post(f"{BASE}/discover/waitlist", headers=he, json={})
    check(homed.status_code == 200 and homed.json().get("joined") is True
          and homed.json().get("city") == empty_city,
          "an unnamed waiting city comes from the account's own profile", str(homed.json()))
    untouched = c.get(f"{BASE}/discover/waitlist", headers=hf)
    check(untouched.status_code == 200 and untouched.json().get("joined") is False
          and untouched.json().get("city") is None,
          "one account's waiting mark is not another's", str(untouched.json()))
    withdrawn = c.delete(f"{BASE}/discover/waitlist", headers=he)
    twice_withdrawn = c.delete(f"{BASE}/discover/waitlist", headers=he)
    after_withdraw = c.get(f"{BASE}/discover/waitlist", headers=he).json()
    check(withdrawn.status_code == 204 and twice_withdrawn.status_code == 204
          and after_withdraw.get("joined") is False and after_withdraw.get("city") is None,
          "withdrawing the waiting mark is idempotent and reads back as gone",
          f"{withdrawn.status_code}/{twice_withdrawn.status_code}")

    door = c.post(f"{BASE}/referrals", headers=he)
    door_body = door.json()
    again_door = c.post(f"{BASE}/referrals", headers=he).json()
    preview = c.post(f"{BASE}/invites/preview", json={"code": door_body["code"]})
    preview_text = str(preview.json())
    check(door.status_code == 200 and door_body["url"].startswith("befos://invite/")
          and len(door_body["code"]) >= 20 and again_door["id"] == door_body["id"]
          and preview.status_code == 200 and preview.json().get("valid") is True,
          "a personal door is minted once: the second tap returns the same live link",
          f"{door.status_code} {door_body.get('url')}")
    check(email_e not in preview_text and e_me["name"] not in preview_text
          and e_account["user"]["id"] not in preview_text,
          "a preview says whether the door opens, not whose it is", preview_text)

    guest = register_account(c, email_g, invite=door_body["code"])
    guest_id = guest["user"]["id"]
    guest_token = guest["tokens"]["access_token"]
    guest_headers = {"Authorization": f"Bearer {guest_token}"}
    check(guest.get("invite_applied") is True, "the new account names the invitation it walked through",
          str(guest.get("invite_applied")))
    narrowed_guest = c.patch(f"{BASE}/users/me", headers=guest_headers, json={
        "age_min": 99, "age_max": 99,
        "gender_preference": ["male", "female", "nonbinary", "other"],
    })
    check(narrowed_guest.status_code == 200, "the unconfirmed guest can narrow its deck",
          str(narrowed_guest.status_code))
    unconfirmed = c.get(f"{BASE}/discover", params={"limit": 5},
                        headers=guest_headers).json()
    check(unconfirmed["items"] == [] and unconfirmed["empty"]["reason"] == "email_unconfirmed",
          "an unconfirmed account is told its own address is the gate, before any audience",
          str(unconfirmed.get("empty")))

    listed = c.get(f"{BASE}/referrals", headers=he).json()
    listed_text = str(listed)
    check(listed["accepted_total"] == 1 and guest_id not in listed_text
          and email_g not in listed_text
          and "accepted" in {row["status"] for row in listed["invites"]},
          "the inviter learns the count, never the guest's name, id or address",
          f"accepted={listed.get('accepted_total')}")
    spent = c.post(f"{BASE}/invites/preview", json={"code": door_body["code"]}).json()
    check(spent.get("valid") is False, "a spent door does not open for a second account", str(spent))

    intruder = c.delete(f"{BASE}/referrals/{door_body['id']}", headers=hf)
    owner_spent = c.delete(f"{BASE}/referrals/{door_body['id']}", headers=he)
    check(intruder.status_code == 404 and owner_spent.status_code == 404,
          "a stranger's revoke and the owner's revoke of a spent door answer the same 404",
          f"{intruder.status_code}/{owner_spent.status_code}")
    second = c.post(f"{BASE}/referrals", headers=he)
    second_body = second.json()
    check(second.status_code == 200 and second_body["id"] != door_body["id"],
          "with the first spent, the inviter may open exactly one new door", str(second.status_code))
    check(c.delete(f"{BASE}/referrals/{second_body['id']}", headers=hf).status_code == 404,
          "a stranger cannot close the inviter's live door")
    revoked = c.delete(f"{BASE}/referrals/{second_body['id']}", headers=he)
    revoked_preview = c.post(
        f"{BASE}/invites/preview", json={"code": second_body["code"]}
    ).json()
    check(revoked.status_code == 204 and revoked_preview.get("valid") is False,
          "the owner's revoke closes the door immediately", str(revoked.status_code))

    for token, label in (
        (guest_token, "empty guest"),
        (f_token, "empty peer"),
        (e_token, "empty viewer"),
    ):
        gone = c.delete(f"{BASE}/users/me", headers={"Authorization": f"Bearer {token}"})
        check(gone.status_code == 200, f"the {label} probe account is deleted", str(gone.status_code))

    # 16. unauthorized access rejected
    noauth = c.get(f"{BASE}/users/me")
    check(noauth.status_code in (401, 403), "unauthorized /users/me rejected", str(noauth.status_code))

    # 17. delete account
    dele = c.delete(f"{BASE}/users/me", headers={"Authorization": f"Bearer {tok_a2}"})
    check(dele.status_code == 200, "delete account A", str(dele.status_code))
    # The door closes with the account it belonged to: the same token that just read the file back is
    # refused by the same route, so an erased account cannot be mined through its own export.
    after_erasure = c.get(f"{BASE}/users/me/export", headers=ha2)
    check(after_erasure.status_code == 401, "an erased account gets no second look at its rows",
          str(after_erasure.status_code))

    # 18. an access token does not outlive the account behind it
    refused = socket_refused(f"{WS_BASE}/ws/chat/{match_id}?token={tok_a2}")
    check(refused != "accepted", "a deleted account gets no room", refused)

    # 19. the journey leaves no account behind: both halves of it are probe data
    deb = c.delete(f"{BASE}/users/me", headers=hb)
    check(deb.status_code == 200, "delete account B", str(deb.status_code))

    # 19b. what a complaint keeps after both accounts it names are gone. The row and its history are
    # the record of a decision about a person; an erasure that took them would leave the queue with
    # no way to answer the next complaint about the same name.
    if mod["report_id"]:
        kept = c.get(f"{BASE}/reports/{mod['report_id']}", headers=mod["hd"])
        body = kept.json() if kept.status_code == 200 else {}
        check(kept.status_code == 200 and body.get("status") == "resolved"
              and body.get("reported", {}).get("is_deleted") is True
              and body.get("reported", {}).get("age") is None,
              "the complaint outlives the accounts it names",
              f"{kept.status_code} {str(body.get('reported'))[:120]}")
        check(len(body.get("reviews", [])) == 2, "and the history of the decision outlives them too",
              str(len(body.get("reviews", []))))

        # 19c. the role goes with the account that held it: a deleted moderator opens nothing.
        dd = c.delete(f"{BASE}/users/me", headers=mod["hd"])
        check(dd.status_code == 200, "the moderator probe account is deleted again", str(dd.status_code))
        keyless = c.get(f"{BASE}/reports", headers=mod["hd"])
        check(keyless.status_code == 401, "a deleted account keeps no key to the queue", str(keyless.status_code))

    c.close()
    passed = sum(1 for ok, _ in results if ok)
    total = len(results)
    print(f"\n==== E2E RESULT: {passed}/{total} passed ====")
    failed = [lbl for ok, lbl in results if not ok]
    if failed:
        print("FAILED:", failed)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
