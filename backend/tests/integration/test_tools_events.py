"""Публикация событий Phase 3 в журнал: валидность, идемпотентность, отсутствие лишних данных."""

from __future__ import annotations

import uuid

import pytest
from app.events.models import Event
from app.events.publisher import publish
from app.events.registry import EventValidationError
from app.tools.events import TOOL_CALL_COMPLETED, TOOL_CALL_STARTED
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Event))).scalar_one())


async def test_valid_tool_event_is_published(
    db_session: AsyncSession, request_context: None
) -> None:
    """Событие вызова тулза попадает в журнал со всеми полями."""

    workspace_id = uuid.uuid4()
    tool_call_id = uuid.uuid4()

    result = await publish(
        db_session,
        event_type=TOOL_CALL_STARTED,
        payload={
            "entity_id": str(tool_call_id),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "name": "fs_read",
            "kind": "builtin",
            "iteration": 1,
            "position": 1,
        },
        idempotency_key=f"tool_call:{tool_call_id}:started",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.type == TOOL_CALL_STARTED
    assert stored.retention_class == "default"
    assert stored.workspace_id == workspace_id
    assert stored.payload["name"] == "fs_read"


async def test_invalid_payload_is_not_published(
    db_session: AsyncSession, request_context: None
) -> None:
    """Невалидный payload отклоняется целиком: запись в журнал не создаётся."""

    with pytest.raises(EventValidationError):
        await publish(
            db_session,
            event_type=TOOL_CALL_COMPLETED,
            payload={"entity_id": str(uuid.uuid4())},
            idempotency_key="tool_call:broken:completed",
            workspace_id=uuid.uuid4(),
        )
    await db_session.commit()

    assert await _count(db_session) == 0


async def test_repeated_publish_creates_no_duplicate(
    db_session: AsyncSession, request_context: None
) -> None:
    """Повторная публикация с тем же ключом не создаёт вторую запись."""

    workspace_id = uuid.uuid4()
    tool_call_id = uuid.uuid4()
    payload = {
        "entity_id": str(tool_call_id),
        "session_id": str(uuid.uuid4()),
        "turn_id": str(uuid.uuid4()),
        "name": "fs_read",
        "kind": "builtin",
        "status": "succeeded",
        "result_length": 10,
    }

    first = await publish(
        db_session,
        event_type=TOOL_CALL_COMPLETED,
        payload=payload,
        idempotency_key=f"tool_call:{tool_call_id}:completed",
        workspace_id=workspace_id,
    )
    second = await publish(
        db_session,
        event_type=TOOL_CALL_COMPLETED,
        payload=payload,
        idempotency_key=f"tool_call:{tool_call_id}:completed",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    assert second.duplicate is True
    assert second.event.id == first.event.id
    assert await _count(db_session) == 1


async def test_arguments_do_not_reach_the_journal(
    db_session: AsyncSession, request_context: None
) -> None:
    """Аргументы вызова и результат остаются в таблице состояния, а не в журнале."""

    tool_call_id = uuid.uuid4()
    result = await publish(
        db_session,
        event_type=TOOL_CALL_COMPLETED,
        payload={
            "entity_id": str(tool_call_id),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "name": "shell_exec",
            "kind": "builtin",
            "status": "failed",
            "arguments": {"command": "cat /etc/shadow"},
            "result": "вывод команды",
        },
        idempotency_key=f"tool_call:{tool_call_id}:completed",
        workspace_id=uuid.uuid4(),
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert "arguments" not in stored.payload
    assert "result" not in stored.payload
