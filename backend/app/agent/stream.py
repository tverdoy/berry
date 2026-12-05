"""События потока сессии: append-only запись с монотонным `seq` и чтение по курсору.

Фрагменты текста — не доменные изменения, поэтому они не попадают в event log (D2).
`seq` выдаётся атомарным увеличением `agent_sessions.last_stream_seq`: у сессии один
писатель, поэтому порядок `seq` совпадает с порядком записи.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    STREAM_DELTA,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_STARTED,
    AgentSession,
    AgentStreamEvent,
)
from app.core.errors import NotFoundError, ValidationError

STREAM_EVENT_TYPES = (
    STREAM_TURN_STARTED,
    STREAM_DELTA,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_CANCELLED,
)


async def append_event(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    type: str,
    data: dict[str, Any] | None = None,
) -> AgentStreamEvent:
    """Добавляет событие потока сессии и возвращает его."""

    if type not in STREAM_EVENT_TYPES:
        raise ValidationError(f"Недопустимый тип события потока: {type}")
    # Атомарное увеличение: параллельный писатель получил бы свой `seq`, а не тот же.
    result = await session.execute(
        update(AgentSession)
        .where(AgentSession.id == session_id)
        .values(last_stream_seq=AgentSession.last_stream_seq + 1)
        .returning(AgentSession.last_stream_seq)
        .execution_options(synchronize_session=False)
    )
    seq = result.scalar_one_or_none()
    if seq is None:
        raise NotFoundError("Сессия агента не найдена")
    event = AgentStreamEvent(
        session_id=session_id,
        turn_id=turn_id,
        seq=int(seq),
        type=type,
        data=data or {},
    )
    session.add(event)
    await session.flush()
    return event


async def read_events(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    after_seq: int = 0,
    limit: int = 200,
) -> list[AgentStreamEvent]:
    """События потока сессии после курсора в порядке `seq`."""

    result = await session.execute(
        select(AgentStreamEvent)
        .where(
            AgentStreamEvent.session_id == session_id,
            AgentStreamEvent.seq > after_seq,
        )
        .order_by(AgentStreamEvent.seq)
        .limit(limit)
    )
    return list(result.scalars().all())


async def oldest_seq(session: AsyncSession, *, session_id: uuid.UUID) -> int | None:
    """Наименьший сохранённый `seq` сессии; None — событий нет."""

    result = await session.execute(
        select(func.min(AgentStreamEvent.seq)).where(AgentStreamEvent.session_id == session_id)
    )
    value = result.scalar_one()
    return int(value) if value is not None else None


async def collect_turn_text(session: AsyncSession, *, turn_id: uuid.UUID) -> str:
    """Текст, полученный ходом: конкатенация фрагментов потока."""

    result = await session.execute(
        select(AgentStreamEvent.data)
        .where(
            AgentStreamEvent.turn_id == turn_id,
            AgentStreamEvent.type == STREAM_DELTA,
        )
        .order_by(AgentStreamEvent.seq)
    )
    return "".join(str(data.get("text") or "") for data in result.scalars().all())
