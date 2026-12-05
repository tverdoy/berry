"""Ход агента: очередь без вызова модели, идемпотентность отправки и события переходов."""

from __future__ import annotations

import uuid

import pytest
from app.agent import assignments, providers, sessions, turns
from app.agent.errors import ModelNotConfiguredError, SessionArchivedError, TurnActiveError
from app.agent.models import (
    TURN_CANCELLED,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    AgentMessage,
    AgentSession,
    AgentTurn,
)
from app.core.errors import ConflictError
from app.events.models import Event
from app.worker.models import Job
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

API_KEY = "sk-live-0123456789abcdefghij"
PUBLIC_URL = "https://api.example.com/v1"


async def _assign_model(db_session: AsyncSession, workspace_id: uuid.UUID) -> None:
    provider = await providers.create_provider(
        db_session,
        workspace_id=workspace_id,
        name="OpenAI",
        provider_type="openai_compatible",
        base_url=PUBLIC_URL,
        api_key=API_KEY,
    )
    model = await providers.create_model(
        db_session,
        provider=provider,
        model_id="gpt-4o-mini",
        display_name="GPT-4o mini",
        context_window=128000,
        max_output_tokens=4096,
    )
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[model.id]
    )


async def _session(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> AgentSession:
    return await sessions.create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )


async def _events(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(select(Event).where(Event.type == event_type))
    return list(result.scalars().all())


async def _count(
    db_session: AsyncSession, model: type[AgentMessage] | type[AgentTurn] | type[Job]
) -> int:
    result = await db_session.execute(select(func.count()).select_from(model))
    return int(result.scalar_one())


async def test_send_message_queues_turn_without_calling_a_model(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)

    result = await turns.send_message(
        db_session, agent_session=agent_session, content="Привет", client_message_id="client-1"
    )

    assert result.created is True
    assert result.turn.status == TURN_QUEUED
    assert result.turn.started_at is None
    assert result.message.role == "user"
    assert result.message.turn_id == result.turn.id
    job = await db_session.get(Job, result.turn.job_id)
    assert job is not None
    assert job.queue == "agent"
    assert job.type == "agent.run_turn"
    assert job.max_attempts == 1
    assert job.payload["turn_id"] == str(result.turn.id)
    # Ход только поставлен в очередь: события начала нет, модель не вызывалась.
    assert await _events(db_session, "agent.turn_started") == []
    assert len(await _events(db_session, "agent.message_added")) == 1


async def test_repeated_send_returns_the_same_message_and_turn(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    first = await turns.send_message(
        db_session, agent_session=agent_session, content="Привет", client_message_id="client-1"
    )

    second = await turns.send_message(
        db_session, agent_session=agent_session, content="Привет", client_message_id="client-1"
    )

    assert second.created is False
    assert second.message.id == first.message.id
    assert second.turn.id == first.turn.id
    assert await _count(db_session, AgentMessage) == 1
    assert await _count(db_session, AgentTurn) == 1
    assert await _count(db_session, Job) == 1


async def test_second_message_while_turn_is_active_is_rejected(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    await turns.send_message(
        db_session, agent_session=agent_session, content="Первое", client_message_id="client-1"
    )

    with pytest.raises(TurnActiveError):
        await turns.send_message(
            db_session, agent_session=agent_session, content="Второе", client_message_id="client-2"
        )

    assert await _count(db_session, AgentMessage) == 1
    assert await _count(db_session, AgentTurn) == 1
    assert await _count(db_session, Job) == 1


async def test_send_without_assigned_model_is_rejected(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    with pytest.raises(ModelNotConfiguredError):
        await turns.send_message(db_session, agent_session=agent_session, content="Привет")

    assert await _count(db_session, AgentMessage) == 0
    assert await _count(db_session, AgentTurn) == 0
    assert await _count(db_session, Job) == 0


async def test_send_to_archived_session_is_rejected(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    await sessions.archive_session(db_session, agent_session=agent_session)

    with pytest.raises(SessionArchivedError):
        await turns.send_message(db_session, agent_session=agent_session, content="Привет")

    assert await _count(db_session, AgentMessage) == 0


async def test_archive_is_blocked_while_turn_is_active(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    await turns.send_message(db_session, agent_session=agent_session, content="Привет")

    with pytest.raises(TurnActiveError):
        await sessions.archive_session(db_session, agent_session=agent_session)

    assert agent_session.status == "active"


async def test_transitions_publish_events(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    result = await turns.send_message(db_session, agent_session=agent_session, content="Привет")
    turn = result.turn
    message_id = uuid.uuid4()

    await turns.mark_running(db_session, turn=turn)
    assert turn.status == TURN_RUNNING
    assert turn.started_at is not None
    started = await _events(db_session, "agent.turn_started")
    assert len(started) == 1
    assert started[0].payload["entity_id"] == str(turn.id)
    assert started[0].payload["job_id"] == str(turn.job_id)

    await turns.complete_turn(db_session, turn=turn, message_id=message_id, content_length=120)
    assert turn.status == TURN_SUCCEEDED
    assert turn.finished_at is not None
    completed = await _events(db_session, "agent.turn_completed")
    assert len(completed) == 1
    assert completed[0].payload["message_id"] == str(message_id)
    assert completed[0].payload["content_length"] == 120
    assert completed[0].payload["attempts"] == 1

    # Итоговое состояние не меняется: повторный переход и отмена отклоняются.
    with pytest.raises(ConflictError):
        await turns.complete_turn(db_session, turn=turn)
    with pytest.raises(ConflictError):
        await turns.request_cancel(db_session, turn=turn)
    assert len(await _events(db_session, "agent.turn_completed")) == 1


async def test_cancel_of_queued_turn_is_immediate(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    result = await turns.send_message(db_session, agent_session=agent_session, content="Привет")

    await turns.request_cancel(db_session, turn=result.turn)

    assert result.turn.status == TURN_CANCELLED
    assert result.turn.cancel_requested is True
    cancelled = await _events(db_session, "agent.turn_cancelled")
    assert len(cancelled) == 1
    assert cancelled[0].payload["content_length"] == 0


async def test_cancel_request_keeps_running_turn_until_worker_stops(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    result = await turns.send_message(db_session, agent_session=agent_session, content="Привет")
    await turns.mark_running(db_session, turn=result.turn)

    await turns.request_cancel(db_session, turn=result.turn)

    assert result.turn.status == TURN_RUNNING
    assert result.turn.cancel_requested is True
    assert await _events(db_session, "agent.turn_cancelled") == []


async def test_failed_turn_publishes_error_code_without_text(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _assign_model(db_session, workspace_id)
    agent_session = await _session(db_session, workspace_id, project_id)
    result = await turns.send_message(db_session, agent_session=agent_session, content="Привет")
    await turns.mark_running(db_session, turn=result.turn)

    await turns.fail_turn(
        db_session,
        turn=result.turn,
        error_code="provider_timeout",
        error_message="тело ответа провайдера",
        content_length=42,
    )

    assert result.turn.error_code == "provider_timeout"
    failed = await _events(db_session, "agent.turn_failed")
    assert len(failed) == 1
    assert failed[0].payload["error_code"] == "provider_timeout"
    assert failed[0].payload["content_length"] == 42
    assert "error_message" not in failed[0].payload
    assert "тело ответа провайдера" not in str(failed[0].payload)
