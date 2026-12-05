"""Чтение event log через API: диапазон, тип, подписка SSE с resume."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, get_actor_short_lived
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, get_session_factory, session_scope
from app.events.models import Event
from app.events.reader import DEFAULT_LIMIT, EventScope, read_entity_history, read_range
from app.identity.models import Membership
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/events",
    tags=["events"],
)

SSE_POLL_INTERVAL = 1.0
SSE_KEEPALIVE_SECONDS = 15


class EventResponse(BaseModel):
    id: uuid.UUID
    seq: int
    occurred_at: datetime
    workspace_id: uuid.UUID | None
    actor_type: str
    actor_id: str | None
    type: str
    schema_version: int
    correlation_id: str
    payload: dict[str, object]


def _to_response(event: Event) -> EventResponse:
    return EventResponse(
        id=event.id,
        seq=event.seq,
        occurred_at=event.occurred_at,
        workspace_id=event.workspace_id,
        actor_type=event.actor_type,
        actor_id=event.actor_id,
        type=event.type,
        schema_version=event.schema_version,
        correlation_id=event.correlation_id,
        payload=dict(event.payload),
    )


async def _build_scope(
    session: AsyncSession, actor: ActorContext, workspace_id: uuid.UUID | None
) -> EventScope:
    """Формирует область чтения: workspace участника плюс глобальные события по правилам."""

    if workspace_id is not None:
        # Явный фильтр по workspace: только события этого workspace, без глобальных.
        await authorize(session, actor, Action.EVENTS_READ, workspace_id=workspace_id)
        return EventScope(workspace_ids=frozenset({workspace_id}))

    rows = (
        (
            await session.execute(
                select(Membership.workspace_id).where(Membership.user_id == actor.user_id)
            )
        )
        .scalars()
        .all()
    )

    return EventScope(
        workspace_ids=frozenset(rows),
        include_all_global=actor.is_installation_owner,
        global_actor_ids=frozenset({str(actor.user_id)}),
    )


@router.get("", response_model=list[EventResponse])
async def list_events(
    workspace_id: uuid.UUID | None = None,
    type: list[str] | None = Query(default=None),
    since: datetime | None = None,
    until: datetime | None = None,
    after_seq: int | None = None,
    limit: int = DEFAULT_LIMIT,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[EventResponse]:
    """События в порядке публикации. Чужой workspace недоступен и не раскрывается."""

    scope = await _build_scope(session, actor, workspace_id)
    events = await read_range(
        session,
        scope=scope,
        types=type,
        since=since,
        until=until,
        after_seq=after_seq,
        limit=limit,
    )
    return [_to_response(event) for event in events]


@router.get("/entities/{entity_type}/{entity_id}", response_model=list[EventResponse])
async def entity_history(
    entity_type: str,
    entity_id: str,
    workspace_id: uuid.UUID | None = None,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[EventResponse]:
    """История изменений сущности: упорядоченная последовательность её событий.

    Достаточна, чтобы восстановить состояние сущности по журналу, не обращаясь к таблицам
    состояния. Область видимости — та же, что у чтения журнала.
    """

    scope = await _build_scope(session, actor, workspace_id)
    events = await read_entity_history(
        session, scope=scope, entity_type=entity_type, entity_id=entity_id
    )
    return [_to_response(event) for event in events]


@router.get("/stream")
async def stream_events(
    request: Request,
    workspace_id: uuid.UUID | None = None,
    type: list[str] | None = Query(default=None),
    after_seq: int | None = None,
    actor: ActorContext = Depends(get_actor_short_lived),
) -> StreamingResponse:
    """Подписка SSE с продолжением от последнего полученного `seq`.

    Клиент передаёт `Last-Event-ID` (или `after_seq`) и получает все последующие события
    без потерь и дублей.
    """

    factory = get_session_factory()
    async with session_scope() as scope_session:
        scope = await _build_scope(scope_session, actor, workspace_id)
    cursor = after_seq or 0
    last_event_id = request.headers.get("last-event-id")
    if last_event_id and last_event_id.isdigit():
        cursor = int(last_event_id)

    async def generator() -> AsyncIterator[str]:
        position = cursor
        idle = 0
        while not await request.is_disconnected():
            async with factory() as stream_session:
                batch = await read_range(
                    stream_session,
                    scope=scope,
                    types=type,
                    after_seq=position,
                    limit=DEFAULT_LIMIT,
                )
            for event in batch:
                position = event.seq
                data = json.dumps(_to_response(event).model_dump(mode="json"), ensure_ascii=False)
                yield f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"
            if batch:
                idle = 0
                continue
            idle += 1
            if idle % int(SSE_KEEPALIVE_SECONDS / SSE_POLL_INTERVAL) == 0:
                yield ": keep-alive\n\n"
            await asyncio.sleep(SSE_POLL_INTERVAL)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
