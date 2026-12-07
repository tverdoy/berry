"""Чтение журнала: диапазоны, типы, история сущности и подписка с resume."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events.models import Event

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
DEFAULT_POLL_INTERVAL = 0.5


@dataclass(frozen=True, slots=True)
class EventScope:
    """Область видимости чтения.

    События workspace видны участникам этого workspace. Глобальные события доступа без
    workspace видны либо всем владельцам установки (`include_all_global`), либо только
    перечисленным субъектам (`global_actor_ids`).
    """

    workspace_ids: frozenset[uuid.UUID] = frozenset()
    include_all_global: bool = False
    global_actor_ids: frozenset[str] = frozenset()

    @property
    def is_empty(self) -> bool:
        return not self.workspace_ids and not self.include_all_global and not self.global_actor_ids


def _scope_condition(scope: EventScope) -> Any:
    conditions: list[Any] = []
    if scope.workspace_ids:
        conditions.append(Event.workspace_id.in_(scope.workspace_ids))
    if scope.include_all_global:
        conditions.append(Event.workspace_id.is_(None))
    elif scope.global_actor_ids:
        conditions.append(
            and_(Event.workspace_id.is_(None), Event.actor_id.in_(scope.global_actor_ids))
        )
    if not conditions:
        return false()
    return or_(*conditions)


async def read_range(
    session: AsyncSession,
    *,
    scope: EventScope,
    types: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    after_seq: int | None = None,
    limit: int = DEFAULT_LIMIT,
    condition: Any | None = None,
) -> list[Event]:
    """Возвращает события области в порядке публикации.

    Дополнительное условие сужает выборку: его задаёт вызывающий маршрут, чтобы
    применить правило видимости, не известное слою чтения.
    """

    stmt = select(Event).where(_scope_condition(scope))
    if condition is not None:
        stmt = stmt.where(condition)
    if types:
        stmt = stmt.where(Event.type.in_(list(types)))
    if since is not None:
        stmt = stmt.where(Event.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(Event.occurred_at < until)
    if after_seq is not None:
        stmt = stmt.where(Event.seq > after_seq)
    stmt = stmt.order_by(Event.seq).limit(max(1, min(limit, MAX_LIMIT)))
    return list((await session.execute(stmt)).scalars().all())


async def read_journal(
    session: AsyncSession,
    *,
    after_seq: int = 0,
    types: Sequence[str] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[Event]:
    """Читает журнал без ограничений области: для проекций и политики удержания."""

    stmt = select(Event).where(Event.seq > after_seq)
    if types:
        stmt = stmt.where(Event.type.in_(list(types)))
    stmt = stmt.order_by(Event.seq).limit(max(1, min(limit, MAX_LIMIT)))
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
    """История изменений сущности: упорядоченная последовательность её событий.

    Сущность идентифицируется полями `entity_type` и `entity_id` в payload события.
    """

    conditions: list[Any] = [
        _scope_condition(scope),
        func.jsonb_extract_path_text(Event.payload, "entity_type") == entity_type,
        func.jsonb_extract_path_text(Event.payload, "entity_id") == entity_id,
    ]
    if condition is not None:
        conditions.append(condition)
    stmt = select(Event).where(*conditions).order_by(Event.seq).limit(max(1, min(limit, MAX_LIMIT)))
    return list((await session.execute(stmt)).scalars().all())


async def find_by_correlation_id(
    session: AsyncSession,
    *,
    scope: EventScope,
    correlation_id: str,
    limit: int = MAX_LIMIT,
) -> list[Event]:
    """Все события одного запроса по correlation_id."""

    stmt = (
        select(Event)
        .where(_scope_condition(scope), Event.correlation_id == correlation_id)
        .order_by(Event.seq)
        .limit(max(1, min(limit, MAX_LIMIT)))
    )
    return list((await session.execute(stmt)).scalars().all())


async def resolve_seq(session: AsyncSession, event_id: uuid.UUID) -> int | None:
    """Переводит идентификатор события в его `seq` для resume по идентификатору."""

    result = await session.execute(select(Event.seq).where(Event.id == event_id))
    return result.scalar_one_or_none()


async def subscribe(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    scope: EventScope,
    after_seq: int = 0,
    types: Sequence[str] | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    batch_size: int = DEFAULT_LIMIT,
    stop: asyncio.Event | None = None,
) -> AsyncGenerator[Event, None]:
    """Подписка на события с продолжением от последнего полученного `seq`.

    Подписчик получает события в порядке публикации без потерь и дублей: при переподключении
    достаточно передать `after_seq` последнего обработанного события.
    """

    cursor = after_seq
    while stop is None or not stop.is_set():
        async with session_factory() as session:
            batch = await read_range(
                session, scope=scope, types=types, after_seq=cursor, limit=batch_size
            )
        for event in batch:
            cursor = event.seq
            yield event
        if not batch:
            await asyncio.sleep(poll_interval)
