from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.core.database import get_session
from app.core.exceptions import RateLimitedError
from app.core.rate_limit import report_budget_available
from app.models import User
from app.schemas.schemas import BlockedUsersResponse
from app.services.safety_service import BLOCKS_SHOWN, SafetyService

router = APIRouter(tags=["safety"])


class ReportIn(BaseModel):
    reason: str = Field(min_length=2, max_length=40)
    details: str | None = Field(default=None, max_length=1000)


class HiddenIn(BaseModel):
    hidden: bool


@router.post("/users/{user_id}/block", status_code=200)
async def block_user(
    user_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = SafetyService(session)
    return await service.block(current_user.id, user_id)


@router.delete("/users/{user_id}/block", response_model=BlockedUsersResponse)
async def unblock_user(
    user_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = SafetyService(session)
    return BlockedUsersResponse(**await service.unblock(current_user.id, user_id))


@router.get("/users/me/blocks", response_model=BlockedUsersResponse)
async def list_blocked_users(
    limit: int = Query(default=BLOCKS_SHOWN, ge=1, le=BLOCKS_SHOWN),
    cursor: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """One page of this account's own blocks, newest first, and the link to the rows behind it.

    Nothing outside this account's own rows can reach the read — a row where the caller is the
    blocked half belongs to somebody else's list — and the link is sealed to the account that was
    issued it, so a cursor pasted from another session answers the same refusal every other door
    gives rather than somebody else's boundary.
    """
    service = SafetyService(session)
    return BlockedUsersResponse(
        **await service.page(current_user.id, cursor=cursor, limit=limit)
    )


@router.post("/users/{user_id}/report", status_code=200)
async def report_user(
    user_id: uuid.UUID,
    payload: ReportIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    if not report_budget_available(current_user.id):
        # Asked before the row is written and charged for the attempt, not the outcome: a refusal
        # that costs nothing is a refusal that can be retried a thousand times an hour.
        raise RateLimitedError("Too many complaints for now. Try again later.")
    service = SafetyService(session)
    return await service.report(current_user.id, user_id, payload.reason, payload.details)


@router.post("/users/me/visibility", status_code=200)
async def set_visibility(
    payload: HiddenIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = SafetyService(session)
    return await service.set_hidden(current_user.id, payload.hidden)


@router.delete("/users/me", status_code=200)
async def delete_account(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = SafetyService(session)
    return await service.delete_account(current_user.id)
