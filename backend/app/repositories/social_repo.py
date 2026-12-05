from __future__ import annotations

import calendar
import uuid
from datetime import date, datetime

from sqlalchemy import and_, literal, or_, select, func, delete, update, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Block,
    DiscoveryQueue,
    Like,
    Match,
    Pass,
    Profile,
    Report,
    User,
    WaitlistEntry,
)
from app.models.base import utcnow, utc_today
from app.models.discovery import READY, SEEN


def ordered_pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """Return the pair sorted so matches are direction-independent & unique."""
    return (a, b) if str(a) <= str(b) else (b, a)


def shift_years(today: date, years: int) -> date:
    """The calendar date ``years`` before ``today``, keeping month and day when they exist.

    ``date(today.year - years, today.month, today.day)`` is a crash waiting for Feb 29:
    subtracting years lands on a February that has only 28 days, and the constructor raises
    ``ValueError`` out of the discovery query that backs the app's main screen. The day is
    clamped to the last real day of the target month, so a leap-day viewer still gets a deck.
    """
    year = today.year - years
    return date(year, today.month, min(today.day, calendar.monthrange(year, today.month)[1]))


class SocialRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- Likes / Passes ---
    # Every "has it already?" check below is advisory: two requests for the same gesture
    # (a double tap, a retry after a dropped connection) can both pass it and then both
    # try to insert. The writes therefore go through ON CONFLICT DO NOTHING against the
    # same unique constraint the schema already enforces, so the second one is a no-op
    # instead of an IntegrityError that surfaces to the user as a failed action.
    async def lock_pair(self, a: uuid.UUID, b: uuid.UUID) -> None:
        """Serialize the like that could form this pair for the life of the transaction.

        ``like()`` reads-then-writes: it checks for a mutual like and only then creates the
        match. Two people liking each other at the same instant is the one schedule that
        breaks that — each transaction inserts its own like and then asks whether the other
        liked back, and under READ COMMITTED neither sees the other's still-uncommitted row.
        Both answer "not mutual", no match is made, and the two likes sit in the table
        belonging to nobody. Nothing re-runs the check: liking removes each person from the
        other's deck, so the match is lost silently and for good.

        A row lock on the two people, taken in id order, makes the two likes take turns: the
        second one starts its read only after the first has committed, so it sees the first's
        like and forms the pair — once, since the first already answered no. The
        transaction-scoped KEY SHARE lock ends with the same COMMIT, and a different pair never
        waits on it.

        The two rows are what keeps this lock ordered with every other writer of a pair. An
        account erasure cascades matches away while it holds the two people's rows, and a send
        touches them through the foreign keys of the message and of the queue row; a transaction
        that holds two pairs always meets the people in the order of their ids, so no two such
        transactions can wait on each other in a cycle. Stage 133 first keyed the lock on a
        hashed advisory pair, and two hashed keys have no such order: an erasure of a person with
        several partners took them sorted while a like or a send took its own pair inside, and
        the two closed a cycle (deadlock) on the same two people.

        The lock a row is taken *in* is KEY SHARE plus NO KEY UPDATE: there is no UPDATE or FOR
        SHARE ``OF users`` form, because a message neither updates a person nor waits on anyone's
        update of their non-key columns. Those two modes are what the pair writers wait on — the
        account's erasure, which changes this account's non-key columns (`is_deleted`, `email`,
        `password_hash`) and so is exactly what a chat write must not proceed over, and an erasure
        that is dissolving a match this account is in. A pair write therefore waits while a
        partner's account is being deleted in the same or the opposite direction, which is what
        keeps a match from being written against a person who is gone.
        """
        ua, ub = ordered_pair(a, b)
        await self.session.execute(
            text("SELECT id FROM users WHERE id IN (:ua, :ub) ORDER BY id FOR KEY SHARE"),
            {"ua": ua, "ub": ub},
        )
        # The account erasure takes the same two rows in UPDATE, and it is matched exactly: it
        # is serialised against the pair lock above because of the rows it shares with it.
        await self.session.execute(
            text("SELECT id FROM users WHERE id IN (:ua, :ub) ORDER BY id FOR NO KEY UPDATE"),
            {"ua": ua, "ub": ub},
        )

    async def lock_erasure(self, user_id: uuid.UUID) -> None:
        """Hold this person and every partner their edges name, in the one order all writers share.

        An erasure is going to write the account's own row and dissolve each pair it is in, so it
        needs both kinds of lock. Taking them as two steps in this transaction's own order is what
        deadlocks: this erasure holds its account row and then waits for a partner's pair row, while
        a like for that pair holds the partner and waits for the account. Taking the whole set up
        front, sorted by id, cannot close that cycle — every pair writer takes its two rows sorted
        too, so this set is an extension of the same order rather than an insertion into it.

        The set is read from committed edges before the rows are held; one more edge arriving after
        the lock begins waits on this person's row, which the lock holds, so the re-read inside
        ``purge_social_graph`` still sees every pair this transaction must dissolve.
        """
        partners = await self._purge_lock_targets(user_id)
        held = sorted({user_id, *partners}, key=str)
        await self.session.execute(
            text(
                "SELECT id FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"
                " ORDER BY id FOR NO KEY UPDATE"
            ),
            {"ids": held},
        )

    async def add_like(
        self, from_id: uuid.UUID, to_id: uuid.UUID, score: float | None
    ) -> uuid.UUID | None:
        """Write the like and say whether this request is the one that wrote it.

        The caller used to ask first with a separate `SELECT likes` and insert only when the row
        was missing. The conflict clause already refuses a second row for the pair, so `RETURNING`
        answers the same question in the statement that writes it — and answers it for the race
        this path takes a pair lock over, where a pre-read can be stale by the time it is acted on.
        """
        stmt = (
            pg_insert(Like)
            .values(from_user_id=from_id, to_user_id=to_id, compatibility_score=score)
            .on_conflict_do_nothing(constraint="uq_like_pair")
            .returning(Like.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def delete_like(self, from_id: uuid.UUID, to_id: uuid.UUID) -> bool:
        """Take one's own tap back, and say whether this request is the one that took it.

        The inverse of ``add_like``, and it removes one direction only: ``from_user_id == from_id``.
        ``delete_likes_between`` clears both halves and belongs to unmatch and block, where the pair
        ends and neither direction should survive; a person withdrawing the tap they made has no say
        over the tap the other person made, so only their own row goes.

        The answer matters the way ``delete_pass``'s does: under the pair lock two DELETE requests can
        both reach this statement, and only the one that actually removed a row is allowed to report
        the tap taken back. The other answers the same 404 a stranger's pair would, so the route cannot
        be used to ask whether some other two have a like between them.
        """
        removed = (
            await self.session.execute(
                delete(Like)
                .where(Like.from_user_id == from_id, Like.to_user_id == to_id)
                .returning(Like.id)
            )
        ).scalar()
        return removed is not None

    async def get_pass(self, from_id: uuid.UUID, to_id: uuid.UUID) -> Pass | None:
        stmt = select(Pass).where(Pass.from_user_id == from_id, Pass.to_user_id == to_id)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def add_pass(self, from_id: uuid.UUID, to_id: uuid.UUID) -> None:
        await self.session.execute(
            pg_insert(Pass)
            .values(from_user_id=from_id, to_user_id=to_id)
            .on_conflict_do_nothing(constraint="uq_pass_pair")
        )

    async def delete_pass(self, from_id: uuid.UUID, to_id: uuid.UUID) -> bool:
        """Take the answer back, and say whether this request is the one that took it.

        The like path called this for its side effect and never looked at the answer. The undo route
        has to look: under the pair lock two requests can both reach the DELETE, and only the one that
        actually removed a row is allowed to say the deck is open again. The other gets the same
        "not found" as a stranger's pair, the way ``remove_block`` answers.
        """
        removed = (
            await self.session.execute(
                delete(Pass)
                .where(Pass.from_user_id == from_id, Pass.to_user_id == to_id)
                .returning(Pass.id)
            )
        ).scalar()
        return removed is not None

    async def has_liked_back(self, from_id: uuid.UUID, to_id: uuid.UUID) -> bool:
        """True if `to_id` already liked `from_id` (i.e. a mutual like exists)."""
        stmt = select(Like.id).where(Like.from_user_id == to_id, Like.to_user_id == from_id)
        return (await self.session.execute(stmt)).first() is not None

    # --- Matches ---
    async def get_match(self, match_id: uuid.UUID) -> Match | None:
        return await self.session.get(Match, match_id)

    async def match_still_present(self, match_id: uuid.UUID) -> bool:
        """Ask the database, not the identity map, whether the match row is still there.

        Same reason ``ChatRepository.match_still_present`` exists (see the note on stage 11):
        ``session.get`` hands back an object this session already loaded without re-querying,
        so after a concurrent writer on another connection has committed a DELETE that took
        this row away — block (stage 9) via ``add_block`` or ``delete_account`` (stage 13)
        via ``purge_social_graph`` — the cached ``Match`` is a phantom. Reading the id
        column asks the current snapshot, which is what a post-lock re-check has to see.
        """
        stmt = select(Match.id).where(Match.id == match_id)
        return (await self.session.execute(stmt)).first() is not None

    async def get_match_between(self, a: uuid.UUID, b: uuid.UUID) -> Match | None:
        ua, ub = ordered_pair(a, b)
        stmt = select(Match).where(Match.user_a_id == ua, Match.user_b_id == ub)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def ensure_match(self, a: uuid.UUID, b: uuid.UUID, score: float) -> tuple[uuid.UUID, bool]:
        """Return (match_id, created_now) for the pair, creating it only once."""
        ua, ub = ordered_pair(a, b)
        stmt = (
            pg_insert(Match)
            .values(user_a_id=ua, user_b_id=ub, compatibility_score=score)
            .on_conflict_do_nothing(constraint="uq_match_pair")
            .returning(Match.id)
        )
        created = (await self.session.execute(stmt)).scalar()
        if created is not None:
            return created, True
        existing = await self.get_match_between(a, b)
        # The conflict can only have come from a concurrent like, whose row is now visible.
        return existing.id, False

    async def dissolve_match(self, match_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID] | None:
        """Delete the pair row and answer with its two members, or with nothing.

        The members come out of the `DELETE ... RETURNING` rather than from a read in front of it:
        a concurrent block or `delete_account` can take the row while this transaction waits on the
        pair lock, and a read taken before the wait would then name a pair this write did not end.
        No row, no members — the caller answers 404 instead of reporting a dissolution it never made.

        `matches` has no status column, and this is deliberate: the row's children (messages, read
        receipts, shared plans, plan events, activity preferences, recommendations) are all
        `ON DELETE CASCADE`, so removing it ends the pair everywhere at once. That is the same
        machinery `add_block` and `purge_social_graph` already use, so a pair ending by an unmatch
        cannot leave a shape that a pair ending by a block would not have left.
        """
        row = (
            await self.session.execute(
                delete(Match).where(Match.id == match_id).returning(Match.user_a_id, Match.user_b_id)
            )
        ).first()
        return (row[0], row[1]) if row is not None else None

    async def delete_likes_between(self, a: uuid.UUID, b: uuid.UUID) -> int:
        """Remove both directions of one person's interest in the other. Answer with how many went.

        An unmatch that left the two `likes` rows standing would end nothing: the next tap on that
        card finds `has_liked_back` still true and `ensure_match` writes a fresh pair row, so the
        person who dissolved the pair would meet it again on their very next like. Deleting both
        directions is what makes the answer mean «начать заново можно, но только вдвоём».
        """
        result = await self.session.execute(
            delete(Like).where(
                or_(
                    and_(Like.from_user_id == a, Like.to_user_id == b),
                    and_(Like.from_user_id == b, Like.to_user_id == a),
                )
            )
        )
        return result.rowcount or 0

    async def list_match_ids_for_user(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        stmt = select(Match.id).where(
            or_(Match.user_a_id == user_id, Match.user_b_id == user_id)
        )
        return [row[0] for row in (await self.session.execute(stmt)).all()]

    async def list_matches_for_user(self, user_id: uuid.UUID) -> list[Match]:
        stmt = select(Match).where(
            or_(Match.user_a_id == user_id, Match.user_b_id == user_id)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    # --- Blocks ---
    async def is_blocked_either(self, a: uuid.UUID, b: uuid.UUID) -> bool:
        stmt = select(Block.id).where(
            or_(
                and_(Block.blocker_id == a, Block.blocked_id == b),
                and_(Block.blocker_id == b, Block.blocked_id == a),
            )
        )
        return (await self.session.execute(stmt)).first() is not None

    async def add_block(self, blocker_id: uuid.UUID, blocked_id: uuid.UUID) -> uuid.UUID | None:
        await self.session.execute(
            pg_insert(Block)
            .values(blocker_id=blocker_id, blocked_id=blocked_id)
            .on_conflict_do_nothing(constraint="uq_block_pair")
        )
        # Blocking dissolves any existing match between the two users.
        ua, ub = ordered_pair(blocker_id, blocked_id)
        dissolved = (
            await self.session.execute(
                delete(Match)
                .where(Match.user_a_id == ua, Match.user_b_id == ub)
                .returning(Match.id)
            )
        ).scalar()
        return dissolved

    async def remove_block(self, blocker_id: uuid.UUID, blocked_id: uuid.UUID) -> bool:
        """Delete the one directed block this account placed on that one, if it is there.

        Direction is what makes this write safe. `is_blocked_either` reads the pair and asks
        whether either side holds a row, because the deck and the like route care about the
        relationship; undoing a block can only undo the row the caller themselves wrote, or
        one account could release the block another person placed. A row that is not there
        and a row that belongs to somebody else answer the same way, so the route cannot be
        used to ask whether a given pair is blocked.
        """
        removed = (
            await self.session.execute(
                delete(Block)
                .where(Block.blocker_id == blocker_id, Block.blocked_id == blocked_id)
                .returning(Block.id)
            )
        ).scalar()
        return removed is not None

    async def _purge_lock_targets(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        """Every peer whose pair lock a purge has to hold before reading or deleting edges.

        The set is read from what has been committed *now*: an edge to a peer that appears
        later is not something this transaction can serialise against, but it is also not
        a race — a like or a block arriving after the reading only succeeds against an
        account that is still live, and the post-lock ``_available_target`` re-check inside
        ``MatchService.like`` turns a like whose peer has committed its deletion into a 404.
        Sorting by ``str(uuid)`` gives every purge the same global order, so two
        simultaneous deletions of peers who liked each other cannot take their locks in
        opposite orders and deadlock.
        """
        partners: set[uuid.UUID] = set()
        for row in (
            await self.session.execute(
                select(Match.user_a_id, Match.user_b_id).where(
                    or_(Match.user_a_id == user_id, Match.user_b_id == user_id)
                )
            )
        ).all():
            a, b = row
            partners.add(b if a == user_id else a)
        for row in (
            await self.session.execute(
                select(Like.from_user_id, Like.to_user_id).where(
                    or_(Like.from_user_id == user_id, Like.to_user_id == user_id)
                )
            )
        ).all():
            f, t = row
            partners.add(t if f == user_id else f)
        for row in (
            await self.session.execute(
                select(Pass.from_user_id, Pass.to_user_id).where(
                    or_(Pass.from_user_id == user_id, Pass.to_user_id == user_id)
                )
            )
        ).all():
            f, t = row
            partners.add(t if f == user_id else f)
        for row in (
            await self.session.execute(
                select(Block.blocker_id, Block.blocked_id).where(
                    or_(Block.blocker_id == user_id, Block.blocked_id == user_id)
                )
            )
        ).all():
            blocker, blocked = row
            partners.add(blocked if blocker == user_id else blocker)
        partners.discard(user_id)
        return sorted(partners, key=str)

    async def purge_social_graph(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        """Delete every edge that points at an account which no longer represents a person.

        Deletion is a soft delete of the user row, so the database cascade never fires.
        Without this the ex-partner keeps a match whose chat still accepts messages, and a
        leftover like can turn into a match with an account that has already been deleted.
        Matches take their messages, read receipts and recommendations with them via the
        schema's ON DELETE CASCADE.

        The purge is a writer: it deletes Match rows and lets their CASCADE take child
        messages and read receipts. ``ChatService._require_membership_for_write`` and
        ``MatchService.like`` both serialise on the pair lock, and ``SafetyService.block`` does
        too — a purge that skipped that lock could land in the window between a chat write's
        post-lock ``match_still_present`` re-check and its own ``INSERT INTO messages`` and produce
        a foreign-key violation, or miss a Match row whose parent like committed after the purge
        had already listed. The pair lock is the two people's rows at KEY SHARE, so a purge of a
        person with several partners holds exactly the rows every writer for those pairs must also
        take, and takes them in one order all such transactions share.
        """
        for other in await self._purge_lock_targets(user_id):
            await self.lock_pair(user_id, other)
        match_ids = await self.list_match_ids_for_user(user_id)
        if match_ids:
            await self.session.execute(delete(Match).where(Match.id.in_(match_ids)))
        pair = or_(Like.from_user_id == user_id, Like.to_user_id == user_id)
        await self.session.execute(delete(Like).where(pair))
        await self.session.execute(
            delete(Pass).where(or_(Pass.from_user_id == user_id, Pass.to_user_id == user_id))
        )
        await self.session.execute(
            delete(Block).where(or_(Block.blocker_id == user_id, Block.blocked_id == user_id))
        )
        return match_ids

    # --- Reports ---
    async def add_report(
        self, reporter_id: uuid.UUID, reported_id: uuid.UUID, reason: str, details: str | None
    ) -> bool:
        """Insert a report; False means an identical report already exists."""
        stmt = (
            pg_insert(Report)
            .values(reporter_id=reporter_id, reported_id=reported_id, reason=reason, details=details)
            .on_conflict_do_nothing(constraint="uq_report")
            .returning(Report.id)
        )
        return (await self.session.execute(stmt)).scalar() is not None



class DiscoveryRepository:
    """The reads behind discovery.

    Two rules shape everything here. A candidate is excluded by *predicate*, never by an
    id list carried from Python: the list grows with every swipe (5 000 of them made a
    190 KB statement whose planning alone cost 15 ms) while the anti-join stays the same
    size however long the viewer has been swiping. And the deck is stored, not recomputed:
    ``rank`` is written once, so a page cannot shift under someone who likes or passes
    between requests.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- eligibility -----------------------------------------------------------
    @staticmethod
    def _candidate_conditions(viewer_id: uuid.UUID, subject) -> list:
        """Facts about a candidate that hold regardless of what the viewer prefers."""
        return [
            User.is_deleted.is_(False),
            User.is_active.is_(True),
            # Stage 131: the address is the account's only way back to itself a week later, so the
            # deck does not introduce people who have not proved they hold their mailbox. A person
            # who just registered is absent from everybody's cards until the code from the letter is
            # entered — not hidden by a preference they toggled, but never a candidate at all.
            User.is_verified.is_(True),
            Profile.is_hidden.is_(False),
            # An account that registered and never answered the setup questions still owns
            # a profile row -- the shell registration writes it, with the email local part
            # as the name and a placeholder birth date. It is not a person somebody agreed
            # to be shown, and a compatibility score read off a shell is a number about
            # nothing, so the deck waits for onboarding to have happened.
            Profile.onboarding_completed_at.is_not(None),
            subject != viewer_id,
        ]

    @staticmethod
    def _block_condition(viewer_id: uuid.UUID, subject) -> list:
        """The wall either side holds, on the unordered pair — one condition, not a direction.

        Kept apart from `_relationship_conditions` since stage 132: the empty-deck diagnosis asks
        «how many people could this viewer have been shown», and a person behind a block is not one
        of them, while a person already tapped or matched is. The diagnosis uses this condition
        alone; the deck uses it together with the match anti-join.
        """
        return [
            ~select(Block.id)
            .where(
                or_(
                    and_(Block.blocker_id == viewer_id, Block.blocked_id == subject),
                    and_(Block.blocker_id == subject, Block.blocked_id == viewer_id),
                )
            )
            .exists(),
        ]

    @staticmethod
    def _relationship_conditions(viewer_id: uuid.UUID, subject) -> list:
        """The pair these two already formed, and the block either side holds.

        Both are anti-joins on the unordered pair, because neither relationship has a direction a
        reader may forget: a match whose `user_a_id` is the subject and a match whose `user_b_id`
        is it are the same pair, and so are the two ways one person can block the other.
        """
        return [
            *DiscoveryRepository._block_condition(viewer_id, subject),
            ~select(Match.id)
            .where(
                or_(
                    and_(Match.user_a_id == viewer_id, Match.user_b_id == subject),
                    and_(Match.user_b_id == viewer_id, Match.user_a_id == subject),
                )
            )
            .exists(),
        ]

    @staticmethod
    def _acted_conditions(viewer_id: uuid.UUID, subject) -> list:
        """The viewer's own gestures and the mutual block, as anti-joins."""
        return [
            ~select(Like.id).where(Like.from_user_id == viewer_id, Like.to_user_id == subject).exists(),
            ~select(Pass.id).where(Pass.from_user_id == viewer_id, Pass.to_user_id == subject).exists(),
            *DiscoveryRepository._relationship_conditions(viewer_id, subject),
        ]

    @staticmethod
    def _preference_conditions(
        gender_pref: list[str], age_min: int, age_max: int, city: str | None
    ) -> list:
        today = utc_today()
        # age >= age_min  <=>  birth_date <= today - age_min years.
        # age <= age_max  <=>  birth_date >  today - (age_max + 1) years, strictly: a
        # candidate whose birthday lands exactly on that lower bound turns age_max + 1
        # today, so an inclusive `>=` showed them at 31 to a viewer who asked for 30.
        max_birth = shift_years(today, age_min)
        min_birth = shift_years(today, age_max + 1)
        conds = [Profile.birth_date <= max_birth, Profile.birth_date > min_birth]
        if gender_pref:
            conds.append(Profile.gender.in_(gender_pref))
        if city:
            conds.append(func.lower(Profile.city) == city.lower())
        return conds

    def _still_showlable(self, viewer_id: uuid.UUID) -> select:
        """EXISTS-form of the full predicate, correlated on Profile.user_id.

        Used both to pick new deck rows and to ask whether any candidate is still
        waiting outside the deck, so ``has_more`` never contradicts the next request.
        """
        return (
            select(Profile.user_id)
            .join(User, User.id == Profile.user_id)
            .where(
                *self._candidate_conditions(viewer_id, Profile.user_id),
                *self._acted_conditions(viewer_id, Profile.user_id),
            )
        )

    def _never_queued(self, viewer_id: uuid.UUID):
        """A candidate the deck has never held, correlated on the candidate.

        An EXISTS that only names viewer_id would ask "does this viewer have a deck at
        all" — true from the second page on, which refuses every refill and ends a deck of
        thousands after one batch.
        """
        return (
            select(DiscoveryQueue.candidate_id)
            .where(
                DiscoveryQueue.viewer_id == viewer_id,
                DiscoveryQueue.candidate_id == Profile.user_id,
            )
            .exists()
        )

    async def audience_snapshot(
        self,
        *,
        viewer_id: uuid.UUID,
        gender_pref: list[str],
        age_min: int,
        age_max: int,
        city_pref: str | None,
        city: str | None,
    ) -> dict[str, int]:
        """Six aggregates behind one empty page, as integers and never as rows.

        The screen that says «здесь пока никого» is making a claim about the world, and the claim is
        only honest if the server can tell the shapes apart: nobody at all, nobody in this city,
        somebody but outside the reader's filters, everybody the reader already answered, or
        accounts that exist and are not yet showable. Six counts answer that, and a single
        statement carries all six — an empty deck is the one page a person may refresh, so the
        diagnosis must not cost six round trips.

        Every scalar is a COUNT over the same eligibility rule the deck reads (`_candidate_conditions`),
        with the reader's blocks subtracted in all of them. No row crosses the boundary: the route
        turns each count into a bucket before it reaches the client, and the buckets are the whole
        promise. `remaining` is the only exact number a caller sees, and it is the reader's own
        action count, not anybody else's.

        ``ever_eligible`` keeps taps and pairs in scope on purpose — those people *were* eligible,
        and «вы посмотрели всех» is a different sentence from «здесь никого». The match anti-join
        is left to `remaining`, where it belongs to the deck's own question.
        """
        candidate = self._candidate_conditions(viewer_id, Profile.user_id)
        block = self._block_condition(viewer_id, Profile.user_id)
        prefs = self._preference_conditions(gender_pref, age_min, age_max, city_pref)
        gender_age = self._preference_conditions(gender_pref, age_min, age_max, None)

        def count(*conditions) -> int:
            stmt = (
                select(func.count())
                .select_from(
                    select(Profile.user_id)
                    .join(User, User.id == Profile.user_id)
                    .where(*conditions)
                    .subquery()
                )
            )
            return stmt.scalar_subquery()

        remaining = count(*candidate, *block, *self._acted_conditions(viewer_id, Profile.user_id), *prefs)
        ever = count(*candidate, *block, *prefs)
        showable_any = count(*candidate, *block)
        gender_age_any = count(*candidate, *block, *gender_age)
        open_any = count(*candidate, *block, *self._acted_conditions(viewer_id, Profile.user_id))
        open_gender_age = count(
            *candidate,
            *block,
            *self._acted_conditions(viewer_id, Profile.user_id),
            *gender_age,
        )

        if city:
            same_city_any = count(
                *candidate, *block, func.lower(Profile.city) == city.strip().lower()
            )
            preparing_nearby = count(
                *block,
                User.is_deleted.is_(False),
                User.is_active.is_(True),
                User.is_verified.is_(False),
                User.id != viewer_id,
                Profile.is_hidden.is_(False),
                Profile.onboarding_completed_at.is_not(None),
                func.lower(Profile.city) == city.strip().lower(),
            )
        else:
            same_city_any = literal(0).label("same_city_any")
            preparing_nearby = literal(0).label("preparing_nearby")

        preparing_any = count(
            *block,
            User.is_deleted.is_(False),
            User.is_active.is_(True),
            User.id != viewer_id,
            Profile.is_hidden.is_(False),
            or_(
                User.is_verified.is_(False),
                Profile.onboarding_completed_at.is_(None),
            ),
        )

        # The reader's own waiting mark rides the same statement. It is their row, not another
        # account's, and the empty screen asks for it in the same breath as the reason; a second
        # round trip would have been paid on every empty page to learn a fact about the caller.
        live_wait = (
            WaitlistEntry.cancelled_at.is_(None),
            WaitlistEntry.user_id == viewer_id,
        )
        waiting = select(func.count(WaitlistEntry.id)).where(*live_wait).scalar_subquery()
        waiting_city = select(func.max(WaitlistEntry.city)).where(*live_wait).scalar_subquery()

        values = (
            await self.session.execute(
                select(
                    remaining.label("remaining"),
                    ever.label("ever"),
                    showable_any.label("showable_any"),
                    gender_age_any.label("gender_age_any"),
                    open_any.label("open_any"),
                    open_gender_age.label("open_gender_age"),
                    same_city_any.label("same_city_any"),
                    preparing_nearby.label("preparing_nearby"),
                    preparing_any.label("preparing_any"),
                    waiting.label("waiting"),
                    waiting_city.label("waiting_city"),
                )
            )
        ).one()
        return {
            "remaining": int(values.remaining),
            "ever": int(values.ever),
            "showable_any": int(values.showable_any),
            "gender_age_any": int(values.gender_age_any),
            "open_any": int(values.open_any),
            "open_gender_age": int(values.open_gender_age),
            "same_city_any": int(values.same_city_any),
            "preparing_nearby": int(values.preparing_nearby),
            "preparing_any": int(values.preparing_any),
            "waitlist_joined": bool(values.waiting),
            "waitlist_city": values.waiting_city if values.waiting else None,
        }

    async def new_candidate_ids(
        self,
        *,
        viewer_id: uuid.UUID,
        gender_pref: list[str],
        age_min: int,
        age_max: int,
        city: str | None,
        limit: int,
    ) -> list[uuid.UUID]:
        """Candidates nobody has been shown yet: eligible, matching preferences, not in the deck."""
        stmt = (
            self._still_showlable(viewer_id)
            .where(
                *self._preference_conditions(gender_pref, age_min, age_max, city),
                ~self._never_queued(viewer_id),
            )
            .order_by(Profile.created_at.desc(), Profile.user_id)
            .limit(limit)
        )
        return [row[0] for row in (await self.session.execute(stmt)).all()]

    async def total_candidates(
        self,
        *,
        viewer_id: uuid.UUID,
        gender_pref: list[str],
        age_min: int,
        age_max: int,
        city: str | None,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(self._still_showlable(viewer_id).where(
                *self._preference_conditions(gender_pref, age_min, age_max, city)
            ).subquery())
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def has_unqueued_candidate(
        self,
        *,
        viewer_id: uuid.UUID,
        gender_pref: list[str],
        age_min: int,
        age_max: int,
        city: str | None,
    ) -> bool:
        """Is there anybody left to add to the deck? Cheap enough to ask per page."""
        stmt = (
            select(1)
            .select_from(self._still_showlable(viewer_id).where(
                *self._preference_conditions(gender_pref, age_min, age_max, city),
                ~self._never_queued(viewer_id),
            ).subquery())
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    # --- the deck --------------------------------------------------------------
    async def deck_ready_count(self, viewer_id: uuid.UUID, *, cap: int) -> int:
        """How many undelivered cards the deck holds, up to ``cap``.

        The caller only asks in order to decide whether to refill, so counting past the
        threshold answers nothing: an uncapped count over a 10 000-row deck cost 11 ms
        of heap fetches, while a capped one reads 41 index entries and stops.
        """
        stmt = (
            select(func.count())
            .select_from(
                select(DiscoveryQueue.rank)
                .where(
                    DiscoveryQueue.viewer_id == viewer_id,
                    DiscoveryQueue.status == READY,
                )
                .order_by(DiscoveryQueue.rank)
                .limit(cap)
                .subquery()
            )
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def deck_next_rank(self, viewer_id: uuid.UUID) -> int:
        stmt = select(func.coalesce(func.max(DiscoveryQueue.rank), -1)).where(
            DiscoveryQueue.viewer_id == viewer_id
        )
        return int((await self.session.execute(stmt)).scalar_one()) + 1

    async def deck_append(
        self, viewer_id: uuid.UUID, ranked: list[tuple[uuid.UUID, int]], *, first_rank: int
    ) -> None:
        """Add one batch to the end of the deck. A concurrent build loses quietly.

        "Quietly" covers both collisions a concurrent refill can produce, so no constraint
        is named as the arbiter: the same candidate queued twice by two builds (the pair
        key), and a candidate landing on a rank another build already occupies (the rank
        key). Losing the rank is the survivable half — the row never gets written, the
        candidate stays outside the deck, and the next refill picks it up again, whereas a
        duplicate rank would put it behind a cursor step that already passed.
        """
        if not ranked:
            return
        values = [
            {
                "viewer_id": viewer_id,
                "candidate_id": candidate_id,
                "rank": first_rank + offset,
                "score": score,
                "status": READY,
                "queued_at": utcnow(),
            }
            for offset, (candidate_id, score) in enumerate(ranked)
        ]
        await self.session.execute(
            pg_insert(DiscoveryQueue).values(values).on_conflict_do_nothing()
        )

    async def deck_claim(
        self, viewer_id: uuid.UUID, *, after_rank: int, limit: int
    ) -> list[tuple[uuid.UUID, int, int]]:
        """Take the next ``limit`` rows and mark them seen in the same breath.

        ``SKIP LOCKED`` keeps two overlapping requests from handing the same card to
        both: the second one waits for neither, it simply gets what the first did not.
        """
        stmt = (
            select(DiscoveryQueue.candidate_id, DiscoveryQueue.rank, DiscoveryQueue.score)
            .where(
                DiscoveryQueue.viewer_id == viewer_id,
                DiscoveryQueue.status == READY,
                DiscoveryQueue.rank > after_rank,
            )
            .order_by(DiscoveryQueue.rank)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = (await self.session.execute(stmt)).all()
        if not rows:
            return []
        await self.session.execute(
            update(DiscoveryQueue)
            .where(
                DiscoveryQueue.viewer_id == viewer_id,
                DiscoveryQueue.candidate_id.in_([r[0] for r in rows]),
            )
            .values(status=SEEN, seen_at=utcnow())
        )
        return [(r[0], r[1], r[2]) for r in rows]

    async def deck_has_more(self, viewer_id: uuid.UUID, *, beyond_rank: int) -> bool:
        stmt = (
            select(DiscoveryQueue.candidate_id)
            .where(
                DiscoveryQueue.viewer_id == viewer_id,
                DiscoveryQueue.status == READY,
                DiscoveryQueue.rank > beyond_rank,
            )
            # Ordered, so the paging index answers it. Unordered, the planner walks the
            # table in whatever order the rows sit in and stopped after 4.8 ms of
            # filtering 20 000 seen rows to find one ready card.
            .order_by(DiscoveryQueue.rank)
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def deck_fresh_ids(self, viewer_id: uuid.UUID, candidate_ids: list[uuid.UUID]) -> list[uuid.UUID]:
        """Which of these queued candidates may still be shown, in the order given.

        A queued row is a promise made about a person who may have hidden, deleted their
        account or been blocked since. Checking the whole deck on every request costs two
        sequential scans of ``profiles`` and ``users`` (338 ms on a 120k copy), while the
        page being claimed is at most ``limit`` rows: the same promise kept per page is
        read as a handful of primary-key lookups. Rows found stale are deleted here, so
        they never occupy the deck a second time.
        """
        if not candidate_ids:
            return []
        still_ok = self._still_showlable(viewer_id).where(
            Profile.user_id.in_(candidate_ids)
        )
        ok = {row[0] for row in (await self.session.execute(still_ok)).all()}
        stale = [cid for cid in candidate_ids if cid not in ok]
        if stale:
            await self.session.execute(
                delete(DiscoveryQueue).where(
                    DiscoveryQueue.viewer_id == viewer_id,
                    DiscoveryQueue.candidate_id.in_(stale),
                )
            )
        return [cid for cid in candidate_ids if cid in ok]

    async def deck_invalidate(self, viewer_id: uuid.UUID) -> int:
        """Forget the undelivered part of the deck: the viewer changed what they want.

        Seen rows stay, because they are the memory of what was already shown — the
        rebuild must rank the new filters without ever repeating a card.
        """
        stmt = delete(DiscoveryQueue).where(
            DiscoveryQueue.viewer_id == viewer_id, DiscoveryQueue.status == READY
        )
        return (await self.session.execute(stmt)).rowcount or 0

    async def deck_release(self, viewer_id: uuid.UUID, candidate_id: uuid.UUID) -> int:
        """Forget the deck's memory of one pair, so that person can be offered again.

        One row, addressed by the pair — never the viewer's whole queue. A release that cleared
        everything behind it would hand back cards the deck already served and re-rank a deck that
        was working, and the rank a released candidate gets later comes from ``deck_next_rank``,
        which is the tail of the same ordering.
        """
        stmt = delete(DiscoveryQueue).where(
            DiscoveryQueue.viewer_id == viewer_id,
            DiscoveryQueue.candidate_id == candidate_id,
        )
        return (await self.session.execute(stmt)).rowcount or 0

    # --- incoming likes --------------------------------------------------------
    async def liked_me(
        self,
        viewer_id: uuid.UUID,
        limit: int,
        *,
        before: tuple[datetime, uuid.UUID] | None = None,
    ) -> list[tuple[uuid.UUID, float | None, datetime, uuid.UUID]]:
        """The taps that pointed at this account, newest first, at most ``limit`` of them.

        Until stage 112 this table was read in one direction only: ``has_liked_back`` asks whether
        one specific person tapped, and the deck's anti-join asks whether the viewer tapped them.
        Nobody asked who tapped the viewer, so the rows a person's own card wrote — with the score
        that card carried — were readable only by the account that wrote them.

        Three rules decide who appears, and none of them is invented here. The person must still be
        showable at all (``_candidate_conditions``: not deleted, not deactivated, profile not
        hidden, onboarding actually finished), the two must not already be a pair, and neither may
        hold a block on the other (``_relationship_conditions``). A hidden account that tapped
        before hiding stays out, or the list would go on naming a person who asked not to be named.

        The viewer's own gestures are deliberately *not* copied from the deck's rule. A pass answers
        the deck's question — «показывать ли этот снова» — while the tap behind it is the other
        person's answer about the viewer, and that record belongs to them both. Dropping it here
        would make a pass irrevocable in secret: nobody would ever learn that somebody they passed
        had said yes.

        ``before`` is where the previous page stopped, and it carries both halves of the order for the
        reason stage 54 wrote down and stage 123 repeated for the reader's own taps: a boundary drawn
        through ``created_at`` alone cuts between rows that share a microsecond, and the rows on the far
        side of the cut are then in neither answer. Stage 126 put the same boundary on this door, so the
        tap's own id travels out of the read — a page that resumes has to say *which* tap at that moment
        the reader stood on.
        """
        stmt = (
            select(Like.from_user_id, Like.compatibility_score, Like.created_at, Like.id)
            .join(Profile, Profile.user_id == Like.from_user_id)
            .join(User, User.id == Profile.user_id)
            .where(
                Like.to_user_id == viewer_id,
                *self._candidate_conditions(viewer_id, Profile.user_id),
                *self._relationship_conditions(viewer_id, Profile.user_id),
            )
        )
        if before is not None:
            # One value, two columns: the same tuple comparison the conversation's page and the tap
            # list use, which is what lets Postgres stop inside the key instead of reading the whole
            # inbox and cutting it.
            stmt = stmt.where(tuple_(Like.created_at, Like.id) < before)
        stmt = stmt.order_by(Like.created_at.desc(), Like.id.desc()).limit(limit)
        return [(row[0], row[1], row[2], row[3]) for row in (await self.session.execute(stmt)).all()]

    # --- the account's own taps ------------------------------------------------
    async def liked(
        self,
        viewer_id: uuid.UUID,
        limit: int,
        *,
        before: tuple[datetime, uuid.UUID] | None = None,
    ) -> list[tuple[uuid.UUID, float | None, datetime, uuid.UUID]]:
        """The taps this account made, newest first, at most ``limit`` of them.

        The mirror of ``liked_me``, and it differs from that read in exactly one clause: the direction
        the row is addressed by. The inbox is ``to_user_id == viewer`` — the half of the table that
        pointed at the reader; this is ``from_user_id == viewer`` — the half the reader's own card
        wrote toward other people. Stage 112 opened the first door; the second had never existed, so a
        person could ask who tapped them but not whom they had tapped.

        The same two rules decide who appears, copied whole from the inbox rather than reinvented: the
        person must still be showable (``_candidate_conditions``) and the two must not already be a pair
        or hold a block (``_relationship_conditions``). The pair rule matters here for a reason it does
        not carry in the inbox. Once a tap is answered back, the relationship lives in the match list,
        and naming the same stranger a second time as "a tap you made" beside the door that already
        says "you are a pair" is the noise stage 112 excluded from the other side.

        The viewer's own pass is not a filter again, and for the opposite reason from the inbox: there
        is nothing here about a pass to drop, because ``like`` deletes the pass row when it writes
        (stage 26), so a tap and a pass for the same pair do not both stand.

        ``before`` is where the previous page stopped, and it carries both halves of the order for the
        reason stage 54 wrote down for the pair's history: a boundary drawn through ``created_at`` alone
        cuts between rows that share a microsecond, and the rows on the far side of the cut are then
        neither on the page that was answered nor reachable from it. The reader's fifth row and the
        writer's fifth row are the same moment when a deck is swiped fast.

        The id travels out of this read because the cursor has to name it: the page that resumes has to
        say *which* tap at that moment the reader stood on, and a row count would shift under a
        withdrawal the way ``LIMIT … OFFSET`` shifts under any write.
        """
        stmt = (
            select(Like.to_user_id, Like.compatibility_score, Like.created_at, Like.id)
            .join(Profile, Profile.user_id == Like.to_user_id)
            .join(User, User.id == Profile.user_id)
            .where(
                Like.from_user_id == viewer_id,
                *self._candidate_conditions(viewer_id, Profile.user_id),
                *self._relationship_conditions(viewer_id, Profile.user_id),
            )
        )
        if before is not None:
            # The same tuple comparison the conversation's page uses (`chat_repo.list_messages`), and
            # it needs no anchor read: the cursor carries the moment and the id, so turning a page costs
            # the page rather than the page plus a lookup of where the reader left off.
            stmt = stmt.where(tuple_(Like.created_at, Like.id) < before)
        stmt = (
            stmt
            # The inbox's tie-break, and for the same reason: two taps a microsecond apart are a coin
            # flip without the id deciding once (stage 54).
            .order_by(Like.created_at.desc(), Like.id.desc())
            .limit(limit)
        )
        return [
            (row[0], row[1], row[2], row[3])
            for row in (await self.session.execute(stmt)).all()
        ]

    # --- the account's own passes ----------------------------------------------
    async def passed(
        self,
        viewer_id: uuid.UUID,
        limit: int,
        *,
        before: tuple[datetime, uuid.UUID] | None = None,
    ) -> list[tuple[uuid.UUID, datetime, uuid.UUID]]:
        """Who this account dismissed, newest answer first, at most ``limit`` of them.

        The rows are read in one direction only: ``from_user_id`` is the reader, and a row where the
        reader is the *passed* side belongs to the other person's list. That is the same one-way rule
        the blocked list keeps, and for the same reason — the read would otherwise tell one person
        what another decided about them.

        Only ``_candidate_conditions`` is copied from the deck's rule, and the two halves left out
        are left out on purpose. The preference filters are the deck's question — who to offer next —
        while this is a record of answers already given: changing one's age range or city must not
        quietly delete somebody from a list the account can undo an answer on. And the block and
        match anti-joins of ``_relationship_conditions`` guard an invitation to meet, which this page
        is not; the undo route re-applies all of them when the pair goes back into the deck.

        A pass that a later like undid is simply not here, because it is not in the table: stage 26
        made ``like`` delete the pass row, and this read follows the row rather than the history.

        ``before`` is the page boundary stage 126 added, and it is the pair `(created_at, id)` for the
        reason the inbox and the tap list each carry it: two swipes inside one microsecond are the
        normal case once a deck is walked fast, and a row the id did not decide is a row that lands in
        neither page.
        """
        stmt = (
            select(Pass.to_user_id, Pass.created_at, Pass.id)
            .join(Profile, Profile.user_id == Pass.to_user_id)
            .join(User, User.id == Profile.user_id)
            .where(
                Pass.from_user_id == viewer_id,
                *self._candidate_conditions(viewer_id, Profile.user_id),
            )
        )
        if before is not None:
            stmt = stmt.where(tuple_(Pass.created_at, Pass.id) < before)
        # The pair's own timestamp is not a total order, so the id decides once — as the inbox read
        # and the reader's own taps both learned to do.
        stmt = stmt.order_by(Pass.created_at.desc(), Pass.id.desc()).limit(limit)
        return [(row[0], row[1], row[2]) for row in (await self.session.execute(stmt)).all()]
