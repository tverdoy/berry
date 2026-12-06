"""Очистка событий потока: по сроку хранения удаляются события, история и итог хода остаются."""

from __future__ import annotations

import uuid

import pytest
from app.agent.adapters import Done, TextDelta, Usage
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER,
    TURN_SUCCEEDED,
    AgentSession,
    AgentStreamEvent,
)
from app.agent.runtime import execute_turn
from app.agent.stream import CLEANUP_STREAM_JOB
from app.core.config import get_settings
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.models import STATUS_DONE, Job
from app.worker.queue import enqueue, process_next
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    ModelSpec,
    RecordingFactory,
    ScriptedAdapter,
    TurnSetup,
    prepare_turn,
    read_messages,
    read_stream_events,
    read_turn,
)

FIRST_URL = "https://cleanup.example.com/v1"


async def _run_turn(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[TurnSetup, list[AgentStreamEvent]]:
    """Исполняет ход и возвращает его вместе с записанными событиями потока."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([TextDelta("ответ"), Usage(10, 5, 0), Done("stop")])
    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )
    assert result == TURN_SUCCEEDED
    return setup, await read_stream_events(db_session, setup.session_id)


async def test_cleanup_job_removes_expired_stream_events(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Периодическая задача удаляет события потока, но не сообщения и не итог хода."""

    setup, events = await _run_turn(db_session, workspace_id, project_id)
    assert events
    # Идентификаторы читаются до expire_all(): после него атрибуты ORM-объектов ленивые.
    last_seq = events[-1].seq

    monkeypatch.setattr(get_settings(), "agent_stream_retention_hours", 0)
    job = await enqueue(db_session, type=CLEANUP_STREAM_JOB, max_attempts=1)
    job_id = job.id
    await db_session.commit()
    assert await process_next("worker-1") is True

    assert await read_stream_events(db_session, setup.session_id) == []
    messages = await read_messages(db_session, setup.session_id)
    assert [(item.role, item.content) for item in messages] == [
        (MESSAGE_ROLE_USER, "Привет"),
        (MESSAGE_ROLE_ASSISTANT, "ответ"),
    ]
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_SUCCEEDED

    db_session.expire_all()
    agent_session = await db_session.get(AgentSession, setup.session_id)
    assert agent_session is not None
    # last_stream_seq не уменьшается: по нему клиент узнаёт, что его курсор устарел.
    assert agent_session.last_stream_seq == last_seq

    db_session.expire_all()
    finished = await db_session.get(Job, job_id)
    assert finished is not None
    assert finished.status == STATUS_DONE


async def test_cleanup_keeps_events_within_retention(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Свежие события потока остаются: срок хранения по умолчанию — сутки."""

    setup, events = await _run_turn(db_session, workspace_id, project_id)
    await enqueue(db_session, type=CLEANUP_STREAM_JOB, max_attempts=1)
    await db_session.commit()
    assert await process_next("worker-1") is True

    kept = await read_stream_events(db_session, setup.session_id)
    assert [event.seq for event in kept] == [event.seq for event in events]
