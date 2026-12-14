"""Чтение журнала в порядке `(txid, seq)`: диапазоны, типы, история и подписка (v2, D10)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events.cursor import ZERO_CURSOR, EventCursor
from app.events.models import Event

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
DEFAULT_POLL_INTERVAL = 0.5


@dataclass(frozen=True, slots=True)
class EventScope:
    """Область видимости чтения журнала.

    - `workspace_ids`: доступные участнику workspace.
    - `manager_workspace_ids`: workspace, где участник имеет роль `owner`/`admin`
      (видит все проекты, включая `restricted`).
    - `visible_project_ids`: если задано (не None), для workspace вне `manager_workspace_ids`
      возвращаются только события с `project_id IS NULL` или `project_id IN visible_project_ids`.
    - `include_all_global` / `global_actor_ids`: видимость глобальных событий доступа.
    """

    workspace_ids: frozenset[uuid.UUID] = frozenset()
    manager_workspace_ids: frozenset[uuid.UUID] = frozenset()
    visible_project_ids: frozenset[uuid.UUID] | None = None
    include_all_global: bool = False
    global_actor_ids: frozenset[str] = frozenset()

    @property
    def is_empty(self) -> bool:
        return not self.workspace_ids and not self.include_all_global and not self.global_actor_ids

    def allows_event(self, event: Event) -> bool:
        """Быстрая in-memory проверка видимости события (для SSE fanout)."""

        if event.workspace_id is None:
            if self.include_all_global:
                return True
            return bool(event.actor_id and event.actor_id in self.global_actor_ids)

        if event.workspace_id not in self.workspace_ids:
            return False
        if self.visible_project_ids is None:
            return True
        if event.workspace_id in self.manager_workspace_ids:
            return True
        return event.project_id is None or event.project_id in self.visible_project_ids


def _in_or_eq(column: Any, values: frozenset[uuid.UUID]) -> Any:
    """Равенство для одного элемента (лучше для кэша планов asyncpg) или IN для множества."""

    if len(values) == 1:
        return column == next(iter(values))
    return column.in_(values)


def _scope_condition(scope: EventScope) -> Any:
    conditions: list[Any] = []
    if scope.workspace_ids:
        if scope.visible_project_ids is None:
            conditions.append(_in_or_eq(Event.workspace_id, scope.workspace_ids))
        else:
            manager_ws = scope.workspace_ids & scope.manager_workspace_ids
            restricted_ws = scope.workspace_ids - manager_ws
            if manager_ws:
                conditions.append(_in_or_eq(Event.workspace_id, manager_ws))
            if restricted_ws:
                if scope.visible_project_ids:
                    project_filter = or_(
                        Event.project_id.is_(None),
                        _in_or_eq(Event.project_id, scope.visible_project_ids),
                    )
                else:
                    project_filter = Event.project_id.is_(None)
                conditions.append(
                    and_(_in_or_eq(Event.workspace_id, restricted_ws), project_filter)
                )
    if scope.include_all_global:
        conditions.append(Event.workspace_id.is_(None))
    elif scope.global_actor_ids:
        conditions.append(
            and_(Event.workspace_id.is_(None), Event.actor_id.in_(scope.global_actor_ids))
        )
    if not conditions:
        return false()
    return or_(*conditions)


def safe_mvcc_txid_condition() -> Any:
    """Условие видимости только полностью стабилизированных транзакций (`txid < xmin`).

    Исключает пропуски событий при несовпадении порядка `seq` и `txid` в параллельных
    транзакциях. В односессионной транзакции без более старых активных писателей
    (`my_xid <= xmin`) допускает чтение собственных записей текущей транзакции.
    """

    xmin = func.pg_snapshot_xmin(func.pg_current_snapshot())
    my_xid = func.pg_current_xact_id_if_assigned()
    return or_(
        Event.txid < xmin,
        and_(my_xid.is_not(None), Event.txid == my_xid, my_xid <= xmin),
    )


async def get_head_cursor(session: AsyncSession) -> EventCursor:
    """Текущая голова журнала в формате композитного курсора `(txid, seq)`."""

    row = (
        await session.execute(
            select(Event.txid, Event.seq).order_by(Event.txid.desc(), Event.seq.desc()).limit(1)
        )
    ).first()
    if row is None:
        return ZERO_CURSOR
    return EventCursor(txid=int(row[0]), seq=int(row[1]))


async def get_oldest_cursor(session: AsyncSession) -> EventCursor | None:
    """Самый ранний сохранённый курсор `(txid, seq)` в журнале или None, если журнал пуст."""

    row = (
        await session.execute(
            select(Event.txid, Event.seq).order_by(Event.txid.asc(), Event.seq.asc()).limit(1)
        )
    ).first()
    if row is None:
        return None
    return EventCursor(txid=int(row[0]), seq=int(row[1]))


async def read_range(
    session: AsyncSession,
    *,
    scope: EventScope,
    types: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    after_cursor: EventCursor | None = None,
    after_seq: int | None = None,
    limit: int = DEFAULT_LIMIT,
    condition: Any | None = None,
    only_below_xmin: bool = False,
) -> list[Event]:
    """Возвращает события области в детерминированном порядке `(txid, seq)`."""

    stmt = select(Event).where(_scope_condition(scope))
    if condition is not None:
        stmt = stmt.where(condition)
    if types:
        stmt = stmt.where(Event.type.in_(list(types)))
    if since is not None:
        stmt = stmt.where(Event.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(Event.occurred_at < until)
    if after_cursor is not None:
        stmt = stmt.where(tuple_(Event.txid, Event.seq) > (after_cursor.txid, after_cursor.seq))
    elif after_seq is not None:
        stmt = stmt.where(Event.seq > after_seq)
    if only_below_xmin:
        stmt = stmt.where(safe_mvcc_txid_condition())
    stmt = stmt.order_by(Event.txid, Event.seq).limit(max(1, min(limit, MAX_LIMIT)))
    return list((await session.execute(stmt)).scalars().all())


async def read_journal(
    session: AsyncSession,
    *,
    after_cursor: EventCursor | None = None,
    after_seq: int | None = None,
    types: Sequence[str] | None = None,
    limit: int = DEFAULT_LIMIT,
    only_below_xmin: bool = True,
) -> list[Event]:
    """Читает журнал без ограничений области: для проекций и политики удержания.

    По умолчанию читает только события с `txid < pg_snapshot_xmin(pg_current_snapshot())`
    в порядке `(txid, seq)`, исключая пропуски при параллельных пишущих транзакциях.
    """

    stmt = select(Event)
    if after_cursor is not None:
        stmt = stmt.where(tuple_(Event.txid, Event.seq) > (after_cursor.txid, after_cursor.seq))
    elif after_seq is not None:
        stmt = stmt.where(Event.seq > after_seq)
    else:
        stmt = stmt.where(tuple_(Event.txid, Event.seq) > (0, 0))
    if only_below_xmin:
        stmt = stmt.where(safe_mvcc_txid_condition())
    if types:
        stmt = stmt.where(Event.type.in_(list(types)))
    stmt = stmt.order_by(Event.txid, Event.seq).limit(max(1, min(limit, MAX_LIMIT)))
    return list((await session.execute(stmt)).scalars().all())


async def read_entity_history(
    session: AsyncSession,
    *,
    scope: EventScope,
    entity_type: str,
    entity_id: str,
    limit: int = MAX_LIMIT,
    condition: Any | None = None,
) -> list[Event]:
    """История изменений сущности в порядке `(txid, seq)`."""

    conditions: list[Any] = [
        _scope_condition(scope),
        func.jsonb_extract_path_text(Event.payload, "entity_type") == entity_type,
        func.jsonb_extract_path_text(Event.payload, "entity_id") == entity_id,
    ]
    if condition is not None:
        conditions.append(condition)
    stmt = (
        select(Event)
        .where(*conditions)
        .order_by(Event.txid, Event.seq)
        .limit(max(1, min(limit, MAX_LIMIT)))
    )
    return list((await session.execute(stmt)).scalars().all())


async def find_by_correlation_id(
    session: AsyncSession,
    *,
    scope: EventScope,
    correlation_id: str,
    limit: int = MAX_LIMIT,
) -> list[Event]:
    """Все события одного запроса по `correlation_id` в порядке `(txid, seq)`."""

    stmt = (
        select(Event)
        .where(_scope_condition(scope), Event.correlation_id == correlation_id)
        .order_by(Event.txid, Event.seq)
        .limit(max(1, min(limit, MAX_LIMIT)))
    )
    return list((await session.execute(stmt)).scalars().all())


async def resolve_seq(session: AsyncSession, event_id: uuid.UUID) -> int | None:
    """Переводит идентификатор события в его `seq` для обратной совместимости."""

    result = await session.execute(select(Event.seq).where(Event.id == event_id).limit(1))
    return result.scalar_one_or_none()


async def resolve_cursor(session: AsyncSession, event_id: uuid.UUID) -> EventCursor | None:
    """Переводит идентификатор события в составной курсор `(txid, seq)`."""

    row = (
        await session.execute(select(Event.txid, Event.seq).where(Event.id == event_id).limit(1))
    ).first()
    if row is None:
        return None
    return EventCursor(txid=int(row[0]), seq=int(row[1]))


async def resolve_cursor_by_seq(session: AsyncSession, seq: int) -> EventCursor | None:
    """Переводит скалярный `seq` в составной курсор `(txid, seq)`."""

    if seq <= 0:
        return ZERO_CURSOR
    row = (
        await session.execute(select(Event.txid, Event.seq).where(Event.seq == seq).limit(1))
    ).first()
    if row is None:
        return None
    return EventCursor(txid=int(row[0]), seq=int(row[1]))


async def subscribe(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    scope: EventScope,
    after_cursor: EventCursor | None = None,
    after_seq: int | None = None,
    types: Sequence[str] | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    batch_size: int = DEFAULT_LIMIT,
    stop: asyncio.Event | None = None,
) -> AsyncGenerator[Event, None]:
    """Подписка на события в порядке `(txid, seq)` без потерь и дублей."""

    cursor: EventCursor | None = after_cursor
    if cursor is None:
        if after_seq is not None and after_seq > 0:
            async with session_factory() as init_session:
                resolved = await resolve_cursor_by_seq(init_session, after_seq)
                cursor = resolved if resolved is not None else ZERO_CURSOR
        else:
            cursor = ZERO_CURSOR

    while stop is None or not stop.is_set():
        async with session_factory() as session:
            batch = await read_range(
                session,
                scope=scope,
                types=types,
                after_cursor=cursor,
                limit=batch_size,
                only_below_xmin=True,
            )
        for event in batch:
            cursor = EventCursor(txid=event.txid, seq=event.seq)
            yield event
        if not batch:
            await asyncio.sleep(poll_interval)
