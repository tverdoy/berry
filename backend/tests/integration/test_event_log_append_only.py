"""Integration-тесты append-only: UPDATE и DELETE отклоняются на уровне БД."""

from __future__ import annotations

import uuid

import pytest
from app.events.models import Event
from app.events.publisher import publish
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


async def _publish(session: AsyncSession, *, key: str = "key-1") -> uuid.UUID:
    result = await publish(
        session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key=key,
        workspace_id=uuid.uuid4(),
    )
    event_id = result.event.id
    await session.commit()
    return event_id


async def _count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Event))).scalar_one())


async def test_update_is_rejected(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    event_id = await _publish(db_session)

    with pytest.raises(DBAPIError) as exc_info:
        await db_session.execute(update(Event).where(Event.id == event_id).values(type="other"))
    assert "append-only" in str(exc_info.value)
    await db_session.rollback()

    row = (await db_session.execute(select(Event.type).where(Event.id == event_id))).one()
    assert row.type == "board.task_created"


async def test_delete_is_rejected(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    event_id = await _publish(db_session)

    with pytest.raises(DBAPIError) as exc_info:
        await db_session.execute(delete(Event).where(Event.id == event_id))
    assert "append-only" in str(exc_info.value)
    await db_session.rollback()

    assert await _count(db_session) == 1


async def test_delete_is_allowed_only_in_retention_mode(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    event_id = await _publish(db_session)

    await db_session.execute(text("SET LOCAL berry.retention = 'on'"))
    await db_session.execute(delete(Event).where(Event.id == event_id))
    await db_session.commit()

    assert await _count(db_session) == 0
