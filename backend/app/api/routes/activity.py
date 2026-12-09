"""Активность workspace: чтение проекции с явной пометкой свежести."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.events.projections import projection_freshness, workspace_activity_projection
from app.events.reader import get_head_cursor
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}",
    tags=["activity"],
)


class ActivityItem(BaseModel):
    event_type: str
    event_count: int
    last_seq: int
    last_occurred_at: datetime


class ActivityResponse(BaseModel):
    projection: str
    consistency: Literal["current", "eventual"]
    lag_events: int
    head_cursor: str
    items: list[ActivityItem]


@router.get("/activity", response_model=ActivityResponse)
async def workspace_activity(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ActivityResponse:
    """Счётчики событий workspace из проекции с SQL-фильтрацией по workspace_id.

    Проекция может отставать от журнала: ответ помечается `consistency: eventual` и
    содержит `lag_events`, чтобы устаревшее состояние не выдавалось за актуальное.
    """

    await authorize(session, actor, Action.EVENTS_READ, workspace_id=workspace_id)
    freshness = await projection_freshness(session, workspace_activity_projection)
    head = await get_head_cursor(session)
    rows = await workspace_activity_projection.read_state(session, workspace_key=str(workspace_id))
    return ActivityResponse(
        projection=freshness.projection,
        consistency="eventual" if freshness.eventual else "current",
        lag_events=freshness.lag_events,
        head_cursor=head.format(),
        items=[
            ActivityItem(
                event_type=str(row["event_type"]),
                event_count=int(row["event_count"]),
                last_seq=int(row["last_seq"]),
                last_occurred_at=datetime.fromisoformat(str(row["last_occurred_at"])),
            )
            for row in rows
        ],
    )
