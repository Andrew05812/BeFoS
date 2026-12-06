"""Three lists the server used to read whole now hand out a link to what stands behind them.

Stage 135 started from an inventory of every list the API answers with, and three of them were not
pages at all:

* `GET /referrals` read fifty rows and stopped. The body carried no way to say the fifty-first
  existed, so a person who had invited for a year was reading a list that quietly was not theirs —
  a ceiling with the appearance of an ending;
* `GET /users/me/blocks` read every row the account had ever written, dressed each one against two
  more reads and returned the pile. A block list only ever grows, so it was the endpoint whose price
  was bounded by nothing but how often somebody blocks;
* `GET /plans` answered with every plan of every pair the account was in — the product of two lists
  that both grow — so the screen's payload grew with how sociable somebody was.

The deck, the taps, the passes, the pairs, the moderation queue and the message history already
walked in pages before this stage (`test_discovery_pagination.py`, `test_a_page_link_is_issued_by_the_
server_and_not_by_the_reader.py`, `test_chat_cursor_carries_every_line_of_a_tie.py`); those are not
re-tested here.

Every test in this file pages a list to its end and asserts the same thing the discovery walk
asserts: each row arrives exactly once, in the order the screen paints by, and a link the server did
not mint — for this account, for this door, or that has aged out — is refused with the one sentence
every other door gives, rather than answered with somebody else's boundary.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import insert, select

from app.models import Activity, Block, Invitation, Match, Profile, SharedPlan, SharedPlanMember, User
from app.models.base import utcnow

from .conftest import auth_headers, register_and_auth

BIRTH = date(1994, 3, 12)

REFERRALS = "/api/v1/referrals"
BLOCKS = "/api/v1/users/me/blocks"
PLANS = "/api/v1/plans"


async def _account(client: AsyncClient, tag: str) -> dict:
    """An account that may read its own lists. Invites and blocks need nothing beyond a session."""
    return await register_and_auth(client, f"pages_{tag}@befos.app")


async def _faces(session, owner: User, count: int, *, tag: str) -> list[uuid.UUID]:
    """`count` accounts with recognisable cards, inserted directly: a page is about the set.

    Walking the real registration door once per row would spend the whole test on signing people up,
    and the block page's own question — does it cut the list in the middle without losing a row —
    does not depend on how the people behind it arrived.
    """
    ids = [uuid.uuid4() for _ in range(count)]
    await session.execute(
        insert(User),
        [
            {
                "id": uid,
                "email": f"pages_{tag}_{i}@befos.app",
                "password_hash": "not-a-real-hash",
                "is_active": True,
                "is_deleted": False,
                "is_verified": True,
            }
            for i, uid in enumerate(ids)
        ],
    )
    await session.execute(
        insert(Profile),
        [
            {
                "id": uuid.uuid4(),
                "user_id": uid,
                "name": f"Человек {i}",
                "birth_date": BIRTH,
                "gender": "male" if (i % 2) else "female",
                "city": "Москва",
                "dating_goal": "relationship",
                "lifestyle": {},
                "is_hidden": False,
                "onboarding_completed_at": utcnow(),
            }
            for i, uid in enumerate(ids)
        ],
    )
    # The blocks the owner placed, newest first by construction: the walk has to hold an order.
    await session.execute(
        insert(Block),
        [
            {
                "id": uuid.uuid4(),
                "blocker_id": owner.id,
                "blocked_id": uid,
                "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc)
                + timedelta(minutes=i),
                "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i),
            }
            for i, uid in enumerate(ids)
        ],
    )
    await session.commit()
    return ids


async def _mint(session, owner: User, count: int, *, tag: str) -> list[dict]:
    """`count` invitations of one account, each stamped a minute apart so the order is the test's."""
    now = datetime.now(timezone.utc)
    rows = [
        {
            "id": uuid.uuid4(),
            "inviter_id": owner.id,
            "code": f"pages_{tag}_{i}_{'x' * 8}",
            "expires_at": now + timedelta(days=30),
            "created_at": now - timedelta(minutes=i),
            "updated_at": now - timedelta(minutes=i),
        }
        for i in range(count)
    ]
    await session.execute(insert(Invitation), rows)
    await session.commit()
    return rows


async def _walk(
    client: AsyncClient, token: str, path: str, key: str, *, limit: int, max_pages: int = 20
) -> list:
    """Every row of one list, following the server's own links rather than asking for the lot."""
    headers = auth_headers(token)
    seen: list = []
    cursor: str | None = None
    for _ in range(max_pages):
        params: dict = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        response = await client.get(path, params=params, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend(page[key])
        if not page["has_more"]:
            assert page["next_cursor"] is None, (
                "a page that says nothing stands behind it must not hand out a link to turn: "
                f"{page['next_cursor']}"
            )
            return seen
        assert page["next_cursor"], "has_more promised another page but gave no cursor"
        cursor = page["next_cursor"]
    raise AssertionError(f"{path} did not end within {max_pages} pages")


async def test_the_inviter_turns_through_every_door_it_has_minted(client: AsyncClient, session) -> None:
    reader = await _account(client, "inv")
    owner = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    rows = await _mint(session, owner, 7, tag="inv")

    walked = await _walk(client, reader["token"], REFERRALS, "invites", limit=3)
    codes = [row["code"] for row in walked]

    assert len(codes) == 7, f"a page that stops at the limit and says nothing: {len(codes)}"
    assert len(set(codes)) == 7, f"the same door arrived twice: {codes}"
    # Newest first — the order the screen paints by, and the order the link resumes below.
    assert codes == [row["code"] for row in rows], (
        f"the walk left the list's own order: {codes}"
    )


async def test_an_empty_list_is_not_handed_a_link_to_turn(client: AsyncClient) -> None:
    reader = await _account(client, "empty")
    response = await client.get(REFERRALS, headers=auth_headers(reader["token"]))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "invites": [],
        "accepted_total": 0,
        "has_more": False,
        "next_cursor": None,
    }


async def test_a_new_row_written_between_two_pages_stays_where_it_belongs(
    client: AsyncClient, session
) -> None:
    """A door minted while the reader walks must not shift the rows behind the cursor.

    Inserted above the frontier, so it belongs to the next read of the newest page rather than to the
    walk in progress. The alternative — restarting from the top whenever the list changes — is how a
    page turns forever without ever reaching its own end.
    """
    reader = await _account(client, "newrow")
    owner = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    rows = await _mint(session, owner, 6, tag="newrow")

    first = await client.get(
        REFERRALS, params={"limit": 3}, headers=auth_headers(reader["token"])
    )
    assert first.status_code == 200, first.text
    page_one = first.json()
    assert len(page_one["invites"]) == 3 and page_one["has_more"] is True

    await _mint(session, owner, 1, tag="fresh")
    walked = [row["code"] for row in page_one["invites"]]
    cursor = page_one["next_cursor"]
    while cursor:
        response = await client.get(
            REFERRALS, params={"limit": 3, "cursor": cursor}, headers=auth_headers(reader["token"])
        )
        assert response.status_code == 200, response.text
        page = response.json()
        walked.extend(row["code"] for row in page["invites"])
        cursor = page["next_cursor"] if page["has_more"] else None

    assert walked == [row["code"] for row in rows], (
        f"a row born above the frontier pushed the walk off its own list: {walked}"
    )

    reread = await client.get(REFERRALS, params={"limit": 1}, headers=auth_headers(reader["token"]))
    assert reread.json()["invites"][0]["code"].startswith("pages_fresh_"), (
        "the newest door is not where a person opening the screen first would look for it"
    )


async def test_a_limit_nobody_may_ask_for_is_refused(client: AsyncClient) -> None:
    reader = await _account(client, "limit")
    for params in ({"limit": 0}, {"limit": -1}, {"limit": 51}):
        response = await client.get(REFERRALS, params=params, headers=auth_headers(reader["token"]))
        assert response.status_code == 422, f"{params} was let through: {response.text}"


async def test_a_link_this_account_was_never_issued_is_refused(client: AsyncClient, session) -> None:
    """A cursor is a place in one person's history; carried to another account it means nothing.

    The refusal is the same one a mangled link gets. A refusal that named the half which failed
    would be a probe for the signing rule, and one that echoed the payload would put a live link
    into whatever the caller logs.
    """
    mine = await _account(client, "mine")
    theirs = await _account(client, "theirs")
    my_user = await session.scalar(select(User).where(User.id == uuid.UUID(mine["user_id"])))
    await _mint(session, my_user, 2, tag="mine")

    first = await client.get(REFERRALS, params={"limit": 1}, headers=auth_headers(mine["token"]))
    link = first.json()["next_cursor"]
    assert link, "a page of two at a limit of one must hand out a link"

    crossed = await client.get(REFERRALS, params={"cursor": link}, headers=auth_headers(theirs["token"]))
    assert crossed.status_code == 422, crossed.text
    assert crossed.json()["error"]["code"] == "broken_page_link", crossed.text
    assert crossed.json()["error"]["message"] == "The link to the next page is broken."


async def test_a_link_minted_for_another_door_is_refused(client: AsyncClient, session) -> None:
    """Two lists of the same shape must not be able to read each other's links.

    Both walk newest-first over `(created_at, id)`, so the payload is byte-identical apart from the
    door's own name — which is exactly why the name is inside the signature.
    """
    reader = await _account(client, "doors")
    user = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    await _mint(session, user, 3, tag="inv")

    invite_link = (
        await client.get(REFERRALS, params={"limit": 1}, headers=auth_headers(reader["token"]))
    ).json()["next_cursor"]
    wrong_door = await client.get(
        BLOCKS, params={"cursor": invite_link}, headers=auth_headers(reader["token"])
    )
    assert wrong_door.status_code == 422, wrong_door.text
    assert wrong_door.json()["error"]["code"] == "broken_page_link", wrong_door.text


async def test_a_mangled_link_is_refused_the_same_way(client: AsyncClient) -> None:
    reader = await _account(client, "mangled")
    for cursor in ("not-a-link", "a.b", "v1|||"):
        response = await client.get(
            REFERRALS, params={"cursor": cursor}, headers=auth_headers(reader["token"])
        )
        assert response.status_code == 422, f"{cursor!r} was answered: {response.text}"
        assert response.json()["error"]["code"] == "broken_page_link", response.text


async def test_the_block_list_walks_in_pages_without_losing_a_row(client: AsyncClient, session) -> None:
    reader = await _account(client, "blocks")
    owner = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    blocked = await _faces(session, owner, 7, tag="blocks")

    walked = await _walk(client, reader["token"], BLOCKS, "blocked", limit=3)
    served = [row["user_id"] for row in walked]

    assert len(served) == 7, f"a list of seven answered with {len(served)}: {served}"
    assert len(set(served)) == 7, f"the same person arrived twice: {served}"
    assert set(served) == {str(uid) for uid in blocked}, (
        "the walk lost or invented a person: " + str(set(blocked) - set(served))
    )
    # Newest first, and the row that dressed into no card at all must not have shifted the seam.
    assert served == [str(uid) for uid in reversed(blocked)]


async def test_the_block_page_never_answers_with_somebody_elses_row(
    client: AsyncClient, session
) -> None:
    reader = await _account(client, "blocks-owner")
    stranger = await _account(client, "blocks-other")
    owner = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    other = await session.scalar(select(User).where(User.id == uuid.UUID(stranger["user_id"])))

    mine = await _faces(session, owner, 3, tag="mine")
    theirs = await _faces(session, other, 3, tag="theirs")

    walked = await _walk(client, reader["token"], BLOCKS, "blocked", limit=10)
    served = {row["user_id"] for row in walked}

    assert served == {str(uid) for uid in mine}
    assert not served & {str(uid) for uid in theirs}, (
        "another account's block row reached this account's page"
    )


async def test_the_block_list_still_answers_the_owner_who_took_a_row_back(
    client: AsyncClient, session
) -> None:
    """The unblock door repaints the first page rather than the whole account's history."""
    reader = await _account(client, "unblock")
    owner = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    blocked = await _faces(session, owner, 4, tag="unblock")
    victim = str(blocked[-1])

    response = await client.delete(
        f"/api/v1/users/{victim}/block", headers=auth_headers(reader["token"])
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert victim not in {row["user_id"] for row in body["blocked"]}
    assert "has_more" in body and "next_cursor" in body, (
        f"the unblock answer is the same page the list hands out: {body.keys()}"
    )


async def _pair_row(session, viewer: User, tag: str) -> tuple[User, uuid.UUID]:
    """One pair the viewer is in, written directly: the walk's question is the list, not the tap."""
    peer = User(
        id=uuid.uuid4(),
        email=f"pages_pair_{tag}@befos.app",
        password_hash="not-a-real-hash",
        is_active=True,
        is_deleted=False,
        is_verified=True,
    )
    session.add(peer)
    await session.flush()
    low, high = sorted([viewer.id, peer.id], key=str)
    match = Match(id=uuid.uuid4(), user_a_id=low, user_b_id=high, compatibility_score=0.7)
    session.add(match)
    await session.flush()
    return peer, match.id


async def test_the_plans_screen_walks_in_pages(client: AsyncClient, session) -> None:
    reader = await _account(client, "plans")
    viewer = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    peer, match_id = await _pair_row(session, viewer, "plans")

    activities = [
        row[0]
        for row in (await session.execute(select(Activity.id).order_by(Activity.id).limit(8))).all()
    ]
    assert len(activities) >= 6, (
        "the seeded catalogue is the source of `activity_id`, and the walk needs six distinct ideas "
        f"for one pair (`uq_shared_plan_pair_activity` refuses a second row per idea): {activities}"
    )

    now = datetime.now(timezone.utc)
    plan_ids: list[str] = []
    for i, activity_id in enumerate(activities[:6]):
        plan = SharedPlan(
            id=uuid.uuid4(),
            match_id=match_id,
            activity_id=activity_id,
            created_by=viewer.id,
            title=f"Идея {i}",
            created_at=now - timedelta(hours=i),
            updated_at=now - timedelta(hours=i),
        )
        session.add(plan)
        await session.flush()
        for member in (viewer, peer):
            session.add(
                SharedPlanMember(
                    id=uuid.uuid4(), plan_id=plan.id, user_id=member.id
                )
            )
        plan_ids.append(str(plan.id))
    await session.commit()

    walked = await _walk(client, reader["token"], PLANS, "plans", limit=2)
    served = [row["id"] for row in walked]

    assert len(served) == 6, f"a list of six answered with {len(served)}: {served}"
    assert len(set(served)) == 6, f"the same arrangement arrived twice: {served}"
    assert served == plan_ids, f"the walk left the list's own newest-first order: {served}"


async def test_one_pairs_plans_are_still_one_pairs_plans(client: AsyncClient, session) -> None:
    """`GET /plans` pages the account's whole list; `GET /matches/{id}/plans` is one pair's own.

    The per-pair door is deliberately not paginated, and the reason is a bound rather than an
    oversight: `uq_shared_plan_pair_activity` allows one arrangement per idea per pair, so a pair's
    list is capped by the catalogue's own size. Only the account-wide read had no ceiling, because
    it multiplies pairs by ideas.
    """
    reader = await _account(client, "perpair")
    viewer = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    _peer, match_id = await _pair_row(session, viewer, "perpair")
    await session.commit()

    response = await client.get(
        f"/api/v1/matches/{match_id}/plans", headers=auth_headers(reader["token"])
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plans"] == []
    assert body["has_more"] is False and body["next_cursor"] is None

    stranger = await _account(client, "perpair-other")
    outside = await client.get(
        f"/api/v1/matches/{match_id}/plans", headers=auth_headers(stranger["token"])
    )
    assert outside.status_code == 404, outside.text


async def test_a_page_of_the_plans_screen_carries_the_projection(client: AsyncClient, session) -> None:
    """Pagination must not turn a live projection into a stale one.

    The screen's promise is that an hour the other half moved is shown as the rows say it now. A
    page that sliced the rows before the projection would offer an agreement nobody holds, so the
    walk reads the projected cards and the projection still runs on every request.
    """
    reader = await _account(client, "live")
    viewer = await session.scalar(select(User).where(User.id == uuid.UUID(reader["user_id"])))
    _peer, match_id = await _pair_row(session, viewer, "live")

    activity = (
        await session.execute(select(Activity.id).order_by(Activity.id).limit(1))
    ).scalar_one()
    plan = SharedPlan(
        id=uuid.uuid4(),
        match_id=match_id,
        activity_id=activity,
        created_by=viewer.id,
        title="Идея",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(plan)
    await session.flush()
    session.add(SharedPlanMember(id=uuid.uuid4(), plan_id=plan.id, user_id=viewer.id))
    await session.commit()

    first = await client.get(PLANS, params={"limit": 1}, headers=auth_headers(reader["token"]))
    assert first.status_code == 200, first.text
    card = first.json()["plans"][0]
    assert card["status"] in {"proposed", "accepted", "planned", "rescheduled"}, card
    assert card["my_decision"] in {"pending", "joined", "declined"}, card
