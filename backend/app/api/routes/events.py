"""Чтение event log через API и push-fanout SSE с композитным курсором `(txid, seq)` (v2, D10).

Маршруты:
- `GET /api/events` — упорядоченное чтение диапазона с фильтрацией `visible_project_ids`
  и заголовком `X-Berry-Head-Cursor`.
- `GET /api/events/head` — актуальный композитный курсор головы журнала `<txid>:<seq>`.
- `GET /api/events/entities/{entity_type}/{entity_id}` — история сущности.
- `GET /api/events/stream` — единый SSE-поток поверх `EventFanout` (`LISTEN/NOTIFY`),
  поддержка `after_cursor=latest` / `<txid>:<seq>`, явное событие `gap`, строгая
  ASCII-валидация `Last-Event-ID`, фильтрация `restricted`-проектов и мгновенный
  обрыв/перефильтрация при отзыве прав доступа (+ 30с страховочная проверка).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, get_actor_short_lived
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, get_session_factory, session_scope
from app.core.errors import NotFoundError, ValidationError
from app.events.cursor import ZERO_CURSOR, EventCursor, parse_ascii_int
from app.events.fanout import EventFanout, FanoutMessage
from app.events.models import Event
from app.events.reader import (
    DEFAULT_LIMIT,
    EventScope,
    get_head_cursor,
    get_oldest_cursor,
    read_entity_history,
    read_range,
    resolve_cursor_by_seq,
)
from app.identity.models import Membership, PersonalAccessToken, Project, Session, User
from app.identity.policy import (
    Action,
    ActorContext,
    authorize,
    authorize_token_scope,
    get_membership,
    get_project_for_actor,
    role_allows,
    scope_allows,
)
from app.identity.roles import Role
from app.identity.workspaces import visible_project_ids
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
SSE_KEEPALIVE_SECONDS = 15.0
SSE_AUTH_RECHECK_SECONDS = 30.0
HEAD_CURSOR_HEADER = "X-Berry-Head-Cursor"

_MANAGERS = frozenset({Role.OWNER, Role.ADMIN})


class EventResponse(BaseModel):
    id: uuid.UUID
    seq: int
    txid: int
    cursor: str
    occurred_at: datetime
    workspace_id: uuid.UUID | None
    project_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    actor_type: str
    actor_id: str | None
    type: str
    schema_version: int
    correlation_id: str
    payload: dict[str, object]


class HeadCursorResponse(BaseModel):
    """Голова журнала для бесшовной подписки SSE от REST-снимка."""

    head_cursor: str
    txid: int
    seq: int


def _to_response(event: Event) -> EventResponse:
    cursor = EventCursor(txid=int(event.txid), seq=int(event.seq))
    return EventResponse(
        id=event.id,
        seq=event.seq,
        txid=int(event.txid),
        cursor=cursor.format(),
        occurred_at=event.occurred_at,
        workspace_id=event.workspace_id,
        project_id=event.project_id,
        task_id=event.task_id,
        actor_type=event.actor_type,
        actor_id=event.actor_id,
        type=event.type,
        schema_version=event.schema_version,
        correlation_id=event.correlation_id,
        payload=dict(event.payload),
    )


async def _workspace_of_project(session: AsyncSession, project_id: uuid.UUID) -> uuid.UUID:
    workspace_id = (
        await session.execute(select(Project.workspace_id).where(Project.id == project_id))
    ).scalar_one_or_none()
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    return workspace_id


async def _build_scope(
    session: AsyncSession,
    actor: ActorContext,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID | None = None,
) -> EventScope:
    """Формирует область чтения с учётом `visible_project_ids` (D4, D10).

    Закрытые `restricted`-проекты скрываются от `member`/`viewer` без явного членства
    как в `GET /api/events*`, так и в `GET /api/events/stream`.
    """

    if project_id is not None:
        target = workspace_id or await _workspace_of_project(session, project_id)
        await authorize(
            session, actor, Action.EVENTS_READ, workspace_id=target, project_id=project_id
        )
        return EventScope(
            workspace_ids=frozenset({target}),
            manager_workspace_ids=frozenset(),
            visible_project_ids=frozenset({project_id}),
        )

    if workspace_id is not None:
        auth = await authorize(session, actor, Action.EVENTS_READ, workspace_id=workspace_id)
        if auth.role in _MANAGERS:
            return EventScope(
                workspace_ids=frozenset({workspace_id}),
                manager_workspace_ids=frozenset({workspace_id}),
                visible_project_ids=frozenset(),
            )
        visible = frozenset(
            await visible_project_ids(
                session, workspace_id=workspace_id, user_id=actor.user_id, role=auth.role
            )
        )
        return EventScope(
            workspace_ids=frozenset({workspace_id}),
            manager_workspace_ids=frozenset(),
            visible_project_ids=visible,
        )

    await authorize_token_scope(actor, Action.EVENTS_READ, resource_type="events")
    rows = (
        await session.execute(
            select(Membership.workspace_id, Membership.role).where(
                Membership.user_id == actor.user_id
            )
        )
    ).all()
    all_ws: set[uuid.UUID] = set()
    manager_ws: set[uuid.UUID] = set()
    visible_projects: set[uuid.UUID] = set()
    for ws_id, raw_role in rows:
        role = Role(raw_role)
        all_ws.add(ws_id)
        if role in _MANAGERS:
            manager_ws.add(ws_id)
        else:
            visible_projects.update(
                await visible_project_ids(
                    session, workspace_id=ws_id, user_id=actor.user_id, role=role
                )
            )
    return EventScope(
        workspace_ids=frozenset(all_ws),
        manager_workspace_ids=frozenset(manager_ws),
        visible_project_ids=frozenset(visible_projects),
        include_all_global=actor.is_superadmin,
        global_actor_ids=frozenset({str(actor.user_id)}),
    )


async def _refresh_scope_silent(
    session: AsyncSession,
    actor: ActorContext,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
) -> EventScope | None:
    """Перепроверяет действительность субъекта, сессии/PAT и актуальную область видимости.

    Возвращает `None`, если пользователь деактивирован, сессия/токен отозваны или
    утрачен доступ к целевому workspace/проекту — поток SSE немедленно завершается.
    """

    now = datetime.now(UTC)
    user = await session.get(User, actor.user_id)
    if user is None or not user.is_active:
        return None

    if actor.session_id is not None:
        sess = await session.get(Session, actor.session_id)
        if sess is None or sess.revoked_at is not None or sess.expires_at <= now:
            return None
    if actor.token_id is not None:
        token = await session.get(PersonalAccessToken, actor.token_id)
        if (
            token is None
            or token.revoked_at is not None
            or (token.expires_at is not None and token.expires_at <= now)
        ):
            return None
    if not scope_allows(actor.token_scopes, Action.EVENTS_READ):
        return None

    if project_id is not None:
        project_ws = (
            workspace_id
            or (
                await session.execute(select(Project.workspace_id).where(Project.id == project_id))
            ).scalar_one_or_none()
        )
        if project_ws is None:
            return None
        membership = await get_membership(session, workspace_id=project_ws, user_id=actor.user_id)
        if membership is None or not role_allows(Role(membership.role), Action.EVENTS_READ):
            return None
        project = await get_project_for_actor(
            session,
            project_id=project_id,
            workspace_id=project_ws,
            user_id=actor.user_id,
            role=Role(membership.role),
        )
        if project is None:
            return None
        return EventScope(
            workspace_ids=frozenset({project_ws}),
            manager_workspace_ids=frozenset(),
            visible_project_ids=frozenset({project_id}),
        )

    if workspace_id is not None:
        membership = await get_membership(session, workspace_id=workspace_id, user_id=actor.user_id)
        if membership is None or not role_allows(Role(membership.role), Action.EVENTS_READ):
            return None
        role = Role(membership.role)
        if role in _MANAGERS:
            return EventScope(
                workspace_ids=frozenset({workspace_id}),
                manager_workspace_ids=frozenset({workspace_id}),
                visible_project_ids=frozenset(),
            )
        visible = frozenset(
            await visible_project_ids(
                session, workspace_id=workspace_id, user_id=actor.user_id, role=role
            )
        )
        return EventScope(
            workspace_ids=frozenset({workspace_id}),
            manager_workspace_ids=frozenset(),
            visible_project_ids=visible,
        )

    rows = (
        await session.execute(
            select(Membership.workspace_id, Membership.role).where(
                Membership.user_id == actor.user_id
            )
        )
    ).all()
    all_ws: set[uuid.UUID] = set()
    manager_ws: set[uuid.UUID] = set()
    visible_projects: set[uuid.UUID] = set()
    for ws_id, raw_role in rows:
        role = Role(raw_role)
        all_ws.add(ws_id)
        if role in _MANAGERS:
            manager_ws.add(ws_id)
        else:
            visible_projects.update(
                await visible_project_ids(
                    session, workspace_id=ws_id, user_id=actor.user_id, role=role
                )
            )
    return EventScope(
        workspace_ids=frozenset(all_ws),
        manager_workspace_ids=frozenset(manager_ws),
        visible_project_ids=frozenset(visible_projects),
        include_all_global=user.is_superadmin,
        global_actor_ids=frozenset({str(actor.user_id)}),
    )


def _project_condition(project_id: uuid.UUID) -> Any:
    """SQL-условие принадлежности события проекту (индексированная колонка + fallback)."""

    task_ids = select(cast(Task.id, String)).where(Task.project_id == project_id)
    return or_(
        Event.project_id == project_id,
        func.jsonb_extract_path_text(Event.payload, "project_id") == str(project_id),
        func.jsonb_extract_path_text(Event.payload, "task_id").in_(task_ids),
        and_(
            func.jsonb_extract_path_text(Event.payload, "entity_type") == "project",
            func.jsonb_extract_path_text(Event.payload, "entity_id") == str(project_id),
        ),
    )


def _recipient_condition(user_id: uuid.UUID) -> Any:
    """Уведомление доставляется только своему получателю."""

    return or_(
        Event.type != NOTIFICATION_CREATED,
        func.jsonb_extract_path_text(Event.payload, "user_id") == str(user_id),
    )


def _event_matches_subscriber(
    event: Event,
    *,
    scope: EventScope,
    types_set: frozenset[str] | None,
    project_id: uuid.UUID | None,
    user_id: uuid.UUID,
) -> bool:
    if not scope.allows_event(event):
        return False
    if types_set is not None and event.type not in types_set:
        return False
    if event.type == NOTIFICATION_CREATED:
        if str(event.payload.get("user_id") or "") != str(user_id):
            return False
    if project_id is not None:
        if event.project_id == project_id:
            return True
        if str(event.payload.get("project_id") or "") == str(project_id):
            return True
        if event.payload.get("entity_type") == "project" and str(
            event.payload.get("entity_id") or ""
        ) == str(project_id):
            return True
        return False
    return True


def _get_fanout(request: Request) -> EventFanout:
    fanout = getattr(request.app.state, "event_fanout", None)
    if not isinstance(fanout, EventFanout):
        fanout = EventFanout()
        request.app.state.event_fanout = fanout
    return fanout


def _parse_stream_cursor_inputs(
    request: Request,
    *,
    after_cursor: str | None,
    after_seq: int | None,
) -> tuple[bool, EventCursor | None, int | None]:
    """Разбирает стартовую позицию потока: `(start_at_latest, composite_cursor, legacy_seq)`.

    Приоритет: заголовок `Last-Event-ID` > `after_cursor` > `after_seq`.
    В `Last-Event-ID` принимаются только ASCII-цифры (`<txid>:<seq>` или legacy `<seq>`).
    """

    last_event_id = request.headers.get("last-event-id")
    if last_event_id:
        composite = EventCursor.parse(last_event_id)
        if composite is not None:
            return False, composite, None
        legacy_seq = parse_ascii_int(last_event_id)
        if legacy_seq is not None:
            return False, None, legacy_seq
        # Некорректный не-ASCII Last-Event-ID игнорируется безопасно (без 500).

    if after_cursor is not None:
        trimmed = after_cursor.strip()
        if trimmed == "latest":
            return True, None, None
        composite = EventCursor.parse(trimmed)
        if composite is None:
            raise ValidationError(
                "Некорректный after_cursor: ожидается '<txid>:<seq>' в ASCII-цифрах или 'latest'"
            )
        return False, composite, None

    if after_seq is not None:
        if after_seq < 0:
            raise ValidationError("after_seq должен быть неотрицательным")
        return False, None, after_seq

    return False, ZERO_CURSOR, None


@router.get("/head", response_model=HeadCursorResponse)
async def events_head(
    workspace_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> HeadCursorResponse:
    """Текущая голова журнала для подписки SSE от REST-снимка."""

    await _build_scope(session, actor, workspace_id, project_id)
    head = await get_head_cursor(session)
    return HeadCursorResponse(head_cursor=head.format(), txid=head.txid, seq=head.seq)


@router.get("", response_model=list[EventResponse])
async def list_events(
    response: Response,
    workspace_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    type: list[str] | None = Query(default=None),
    since: datetime | None = None,
    until: datetime | None = None,
    after_cursor: str | None = None,
    after_seq: int | None = None,
    limit: int = DEFAULT_LIMIT,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[EventResponse]:
    """События в порядке `(txid, seq)`. Закрытые проекты и чужие уведомления скрыты."""

    parsed_cursor: EventCursor | None = None
    if after_cursor is not None:
        parsed_cursor = EventCursor.parse(after_cursor)
        if parsed_cursor is None:
            raise ValidationError("Некорректный after_cursor: ожидается '<txid>:<seq>'")

    scope = await _build_scope(session, actor, workspace_id, project_id)
    condition: Any = _recipient_condition(actor.user_id)
    if project_id is not None:
        condition = and_(condition, _project_condition(project_id))

    head = await get_head_cursor(session)
    events = await read_range(
        session,
        scope=scope,
        types=type,
        since=since,
        until=until,
        after_cursor=parsed_cursor,
        after_seq=after_seq,
        limit=limit,
        condition=condition,
    )
    response.headers[HEAD_CURSOR_HEADER] = head.format()
    return [_to_response(event) for event in events]


@router.get("/entities/{entity_type}/{entity_id}", response_model=list[EventResponse])
async def entity_history(
    entity_type: str,
    entity_id: str,
    workspace_id: uuid.UUID | None = None,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[EventResponse]:
    """История изменений сущности в порядке `(txid, seq)`."""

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
    after_cursor: str | None = None,
    after_seq: int | None = None,
    actor: ActorContext = Depends(get_actor_short_lived),
) -> StreamingResponse:
    """Push-fanout подписка SSE с композитным курсором `(txid, seq)` и zero-stall доставкой.

    - Поддерживает `after_cursor=latest` (мгновенная подписка с головы без проигрывания истории),
      `after_cursor=<txid>:<seq>` и `Last-Event-ID: <txid>:<seq>`.
    - При выходе курсора за окно хранения отправляет явное событие `event: gap`.
    - Работает поверх единого `EventFanout` (`LISTEN/NOTIFY`) без per-tab поллинга БД.
    - Мгновенно разрывает поток или обновляет фильтр при событиях отзыва прав (+ 30с re-check).
    """

    start_at_latest, composite_input, legacy_seq_input = _parse_stream_cursor_inputs(
        request, after_cursor=after_cursor, after_seq=after_seq
    )
    factory = get_session_factory()
    fanout = _get_fanout(request)
    await fanout.ensure_started()

    gap_payload: dict[str, Any] | None = None
    async with session_scope() as scope_session:
        initial_scope = await _build_scope(scope_session, actor, workspace_id, project_id)
        head_cursor = await get_head_cursor(scope_session)
        oldest_cursor = await get_oldest_cursor(scope_session)

        # Регистрируем очередь в EventFanout ДО catch-up, чтобы не потерять события на стыке.
        subscriber = fanout.subscribe(
            workspace_ids=initial_scope.workspace_ids,
            include_global=initial_scope.include_all_global or bool(initial_scope.global_actor_ids),
        )

        if start_at_latest:
            start_cursor = head_cursor
        elif composite_input is not None:
            start_cursor = composite_input
            if start_cursor > ZERO_CURSOR:
                if (
                    oldest_cursor is not None
                    and oldest_cursor.seq > 1
                    and start_cursor < oldest_cursor
                ):
                    gap_payload = {
                        "reason": "cursor_expired",
                        "oldest_cursor": oldest_cursor.format(),
                        "head_cursor": head_cursor.format(),
                    }
                    start_cursor = head_cursor
                elif start_cursor > head_cursor:
                    gap_payload = {
                        "reason": "cursor_ahead_of_head",
                        "head_cursor": head_cursor.format(),
                    }
                    start_cursor = ZERO_CURSOR
        elif legacy_seq_input is not None:
            if legacy_seq_input <= 0:
                start_cursor = ZERO_CURSOR
            else:
                resolved = await resolve_cursor_by_seq(scope_session, legacy_seq_input)
                if resolved is not None:
                    start_cursor = resolved
                elif (
                    oldest_cursor is not None
                    and oldest_cursor.seq > 1
                    and legacy_seq_input < oldest_cursor.seq
                ):
                    gap_payload = {
                        "reason": "cursor_expired",
                        "oldest_cursor": oldest_cursor.format(),
                        "head_cursor": head_cursor.format(),
                    }
                    start_cursor = head_cursor
                elif legacy_seq_input > head_cursor.seq:
                    # Legacy after_seq за пределами журнала начинает чтение с начала.
                    start_cursor = ZERO_CURSOR
                else:
                    row = (
                        await scope_session.execute(
                            select(Event.txid, Event.seq)
                            .where(Event.seq <= legacy_seq_input)
                            .order_by(Event.txid.desc(), Event.seq.desc())
                            .limit(1)
                        )
                    ).first()
                    start_cursor = (
                        EventCursor(txid=int(row[0]), seq=int(row[1]))
                        if row is not None
                        else ZERO_CURSOR
                    )
        else:
            start_cursor = ZERO_CURSOR

    types_set = frozenset(type) if type else None

    def _format_event_frame(event: Event) -> str:
        cursor_str = EventCursor(txid=int(event.txid), seq=int(event.seq)).format()
        with surface_stream_span(event_type=event.type):
            data = json.dumps(_to_response(event).model_dump(mode="json"), ensure_ascii=False)
            frame = f"id: {cursor_str}\nevent: {event.type}\ndata: {data}\n\n"
        record_surface_stream_event(event_type=event.type)
        return frame

    async def generator() -> AsyncIterator[str]:
        scope = initial_scope
        catchup_cursor = start_cursor
        emitted_keys: set[tuple[int, int]] = set()
        last_sent = time.monotonic()
        last_auth_check = time.monotonic()

        try:
            # Немедленно сбрасываем HTTP 200 заголовки через Uvicorn/reverse-proxy
            # стандартной директивой SSE `retry`, не мешая `data:` и `: keep-alive`.
            yield "retry: 3000\n\n"
            last_sent = time.monotonic()

            if gap_payload is not None:
                yield f"event: gap\ndata: {json.dumps(gap_payload, ensure_ascii=False)}\n\n"
                last_sent = time.monotonic()

            # 1. Фаза catch-up: SQL-фильтрация без busy-loop и без повторных запросов.
            if not start_at_latest and (gap_payload is None or start_cursor == ZERO_CURSOR):
                catchup_cond: Any = _recipient_condition(actor.user_id)
                if project_id is not None:
                    catchup_cond = and_(catchup_cond, _project_condition(project_id))

                while not await request.is_disconnected():
                    async with factory() as stream_session:
                        batch = await read_range(
                            stream_session,
                            scope=scope,
                            types=type,
                            after_cursor=catchup_cursor,
                            limit=DEFAULT_LIMIT,
                            condition=catchup_cond,
                        )
                    if not batch:
                        break
                    for event in batch:
                        key = (int(event.txid), int(event.seq))
                        catchup_cursor = EventCursor(txid=key[0], seq=key[1])
                        emitted_keys.add(key)
                        yield _format_event_frame(event)
                        last_sent = time.monotonic()
                    if len(batch) < DEFAULT_LIMIT:
                        break
                    # Уступаем event loop между страницами catch-up.
                    await asyncio.sleep(0)

            # 2. Живая фаза поверх EventFanout (0 поллинга БД на вкладку).
            while not await request.is_disconnected():
                now_mono = time.monotonic()
                keepalive_wait = max(0.01, float(SSE_KEEPALIVE_SECONDS) - (now_mono - last_sent))
                auth_wait = max(
                    0.01, float(SSE_AUTH_RECHECK_SECONDS) - (now_mono - last_auth_check)
                )
                wait_timeout = min(keepalive_wait, auth_wait, 1.0)

                msg: FanoutMessage | None = None
                try:
                    msg = await asyncio.wait_for(subscriber.queue.get(), timeout=wait_timeout)
                except TimeoutError:
                    pass

                if msg is not None:
                    if msg.kind == "gap":
                        payload = json.dumps(
                            {"reason": msg.reason or "stream_gap"}, ensure_ascii=False
                        )
                        yield f"event: gap\ndata: {payload}\n\n"
                        return

                    if msg.kind == "revocation":
                        async with factory() as check_session:
                            refreshed = await _refresh_scope_silent(
                                check_session, actor, workspace_id, project_id
                            )
                        last_auth_check = time.monotonic()
                        if refreshed is None:
                            return
                        scope = refreshed
                        fanout.update_subscription(
                            subscriber,
                            workspace_ids=scope.workspace_ids,
                            include_global=scope.include_all_global or bool(scope.global_actor_ids),
                        )
                        continue

                    if msg.kind == "event" and msg.event is not None:
                        ev = msg.event
                        ev_key = (int(ev.txid), int(ev.seq))
                        if ev_key in emitted_keys:
                            continue
                        if start_at_latest and EventCursor(ev_key[0], ev_key[1]) <= start_cursor:
                            continue
                        if not _event_matches_subscriber(
                            ev,
                            scope=scope,
                            types_set=types_set,
                            project_id=project_id,
                            user_id=actor.user_id,
                        ):
                            continue
                        emitted_keys.add(ev_key)
                        # Подрезаем множество дедупликации ниже safe_cursor, не давая памяти расти.
                        if len(emitted_keys) > 2048:
                            safe_txid = fanout.safe_cursor.txid
                            emitted_keys = {k for k in emitted_keys if k[0] >= safe_txid}
                        yield _format_event_frame(ev)
                        last_sent = time.monotonic()
                        continue

                now_mono = time.monotonic()
                if now_mono - last_auth_check >= float(SSE_AUTH_RECHECK_SECONDS):
                    async with factory() as check_session:
                        refreshed = await _refresh_scope_silent(
                            check_session, actor, workspace_id, project_id
                        )
                    last_auth_check = now_mono
                    if refreshed is None:
                        return
                    scope = refreshed
                    fanout.update_subscription(
                        subscriber,
                        workspace_ids=scope.workspace_ids,
                        include_global=scope.include_all_global or bool(scope.global_actor_ids),
                    )

                if now_mono - last_sent >= float(SSE_KEEPALIVE_SECONDS):
                    last_sent = now_mono
                    yield ": keep-alive\n\n"
        finally:
            fanout.unsubscribe(subscriber)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
