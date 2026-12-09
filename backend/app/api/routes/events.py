"""Чтение event log через API: диапазон, тип, подписка SSE с resume.

Маршрут `GET /api/events/stream` — поток поверхностей интерфейса: кроме прежнего
чтения workspace он сужается до проекта параметром `project_id` и доставляет
уведомления только их получателю (D4). Право на поток остаётся прежним —
`events.read` с областью `events:read` (D14).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, get_actor_short_lived
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, get_session_factory, session_scope
from app.core.errors import NotFoundError
from app.events.models import Event
from app.events.reader import DEFAULT_LIMIT, EventScope, read_entity_history, read_range
from app.identity.models import Membership, Project
from app.identity.policy import Action, ActorContext, authorize, authorize_token_scope
from app.observability.metrics import record_surface_stream_event
from app.observability.tracing import surface_stream_span
from app.office.events import NOTIFICATION_CREATED
from app.office.models import Task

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
    session: AsyncSession,
    actor: ActorContext,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID | None = None,
) -> EventScope:
    """Формирует область чтения: workspace участника плюс глобальные события по правилам.

    Сужение до проекта ограничивает область его workspace, а право проверяется на
    проекте: чужой проект недоступен и не раскрывается (D4).
    """

    if project_id is not None:
        target = workspace_id or await _workspace_of_project(session, project_id)
        await authorize(
            session, actor, Action.EVENTS_READ, workspace_id=target, project_id=project_id
        )
        return EventScope(workspace_ids=frozenset({target}))

    if workspace_id is not None:
        # Явный фильтр по workspace: только события этого workspace, без глобальных.
        await authorize(session, actor, Action.EVENTS_READ, workspace_id=workspace_id)
        return EventScope(workspace_ids=frozenset({workspace_id}))

    await authorize_token_scope(actor, Action.EVENTS_READ, resource_type="events")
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
        include_all_global=actor.is_superadmin,
        global_actor_ids=frozenset({str(actor.user_id)}),
    )


async def _workspace_of_project(session: AsyncSession, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: он нужен policy-слою для проверки права на суженный поток."""

    workspace_id = (
        await session.execute(select(Project.workspace_id).where(Project.id == project_id))
    ).scalar_one_or_none()
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    return workspace_id


def _project_condition(project_id: uuid.UUID) -> Any:
    """Событие принадлежит проекту: проект указан в payload или задача проекта (D4).

    Принадлежность задачи разрешается одним запросом к журналу: подзапрос по таблице
    задач, а не поиск по одному событию. Событие самого проекта узнаётся по паре
    `entity_type` и `entity_id`: у него нет отдельного поля с проектом.
    """

    task_ids = select(cast(Task.id, String)).where(Task.project_id == project_id)
    return or_(
        func.jsonb_extract_path_text(Event.payload, "project_id") == str(project_id),
        func.jsonb_extract_path_text(Event.payload, "task_id").in_(task_ids),
        and_(
            func.jsonb_extract_path_text(Event.payload, "entity_type") == "project",
            func.jsonb_extract_path_text(Event.payload, "entity_id") == str(project_id),
        ),
    )


def _recipient_condition(user_id: uuid.UUID) -> Any:
    """Уведомление доставляется только своему получателю (D4).

    Остальные события условию не подчиняются: получателя у них нет.
    """

    return or_(
        Event.type != NOTIFICATION_CREATED,
        func.jsonb_extract_path_text(Event.payload, "user_id") == str(user_id),
    )


async def _delivered_seqs(
    session: AsyncSession,
    *,
    lower: int,
    upper: int,
    types: list[str] | None,
    project_id: uuid.UUID | None,
    user_id: uuid.UUID,
) -> set[int]:
    """Номера событий батча, которые попадают в поток подписчика (D4)."""

    stmt = select(Event.seq).where(Event.seq > lower, Event.seq <= upper)
    if types:
        stmt = stmt.where(Event.type.in_(list(types)))
    stmt = stmt.where(_recipient_condition(user_id))
    if project_id is not None:
        stmt = stmt.where(_project_condition(project_id))
    return set((await session.execute(stmt)).scalars().all())


async def _normalize_cursor(session: AsyncSession, cursor: int) -> int:
    """Курсор за пределами журнала начинает чтение с начала, без ошибки (D2)."""

    if cursor <= 0:
        return 0
    last_seq = (await session.execute(select(func.max(Event.seq)))).scalar_one_or_none()
    if last_seq is None or cursor > last_seq:
        return 0
    return cursor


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
        condition=_recipient_condition(actor.user_id),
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
        session,
        scope=scope,
        entity_type=entity_type,
        entity_id=entity_id,
        condition=_recipient_condition(actor.user_id),
    )
    return [_to_response(event) for event in events]


@router.get("/stream")
async def stream_events(
    request: Request,
    workspace_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    type: list[str] | None = Query(default=None),
    after_seq: int | None = None,
    actor: ActorContext = Depends(get_actor_short_lived),
) -> StreamingResponse:
    """Подписка SSE с продолжением от последнего полученного `seq`.

    Клиент передаёт `Last-Event-ID` (или `after_seq`) и получает все последующие события
    без потерь и дублей. Параметр `project_id` сужает поток до событий проекта, а
    уведомления доставляются только своему получателю (D4).

    Курсор за пределами журнала начинает чтение с начала: обрыв потока не должен
    приводить к ошибке или потере событий (D2).
    """

    factory = get_session_factory()
    cursor = after_seq or 0
    last_event_id = request.headers.get("last-event-id")
    if last_event_id and last_event_id.isdigit():
        cursor = int(last_event_id)
    async with session_scope() as scope_session:
        scope = await _build_scope(scope_session, actor, workspace_id, project_id)
        cursor = await _normalize_cursor(scope_session, cursor)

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
                delivered = (
                    await _delivered_seqs(
                        stream_session,
                        lower=position,
                        upper=batch[-1].seq,
                        types=type,
                        project_id=project_id,
                        user_id=actor.user_id,
                    )
                    if batch
                    else set()
                )
            if batch:
                # Курсор идёт по прочитанному журналу, а не по доставленному: события
                # чужого проекта и чужое уведомление повторно не проверяются.
                position = batch[-1].seq
            for event in batch:
                if event.seq not in delivered:
                    continue
                with surface_stream_span(event_type=event.type):
                    data = json.dumps(
                        _to_response(event).model_dump(mode="json"), ensure_ascii=False
                    )
                    frame = f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"
                record_surface_stream_event(event_type=event.type)
                yield frame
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
