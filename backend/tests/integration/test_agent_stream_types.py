"""Новые типы событий потока Phase 3: вызовы тулзов, подтверждения и саб-агенты (D11)."""

from __future__ import annotations

import uuid

import pytest
from app.agent.models import (
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    STREAM_EVENT_TYPES,
    STREAM_QUESTION_ANSWERED,
    STREAM_QUESTION_ASKED,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_SUBAGENT_STARTED,
    STREAM_SURFACE_OPEN,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    AgentSession,
    AgentTurn,
)
from app.agent.stream import (
    append_event,
    approval_requested_data,
    approval_resolved_data,
    question_answered_data,
    question_asked_data,
    read_events,
    subagent_completed_data,
    subagent_started_data,
    surface_open_data,
    tool_call_completed_data,
    tool_call_started_data,
    turn_completed_data,
)
from app.core.errors import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

PHASE3_STREAM_TYPES = (
    STREAM_TOOL_CALL_STARTED,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    STREAM_SUBAGENT_STARTED,
    STREAM_SUBAGENT_COMPLETED,
)

PHASE4_STREAM_TYPES = (
    STREAM_QUESTION_ASKED,
    STREAM_QUESTION_ANSWERED,
    STREAM_SURFACE_OPEN,
)


async def _session_and_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    turn = AgentTurn(session_id=session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()

    return session.id, turn.id


def test_phase3_types_are_allowed_by_the_stream() -> None:
    """Все новые типы входят в список типов потока."""

    for event_type in PHASE3_STREAM_TYPES:
        assert event_type in STREAM_EVENT_TYPES, event_type


def test_phase4_types_are_allowed_by_the_stream() -> None:
    """Вопрос, ответ и открытие поверхности входят в список типов потока (D11)."""

    for event_type in PHASE4_STREAM_TYPES:
        assert event_type in STREAM_EVENT_TYPES, event_type


async def test_phase4_events_are_appended(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """События Phase 4 записываются в поток сессии."""

    session_id, turn_id = await _session_and_turn(db_session, workspace_id, project_id)

    for event_type in PHASE4_STREAM_TYPES:
        await append_event(
            db_session,
            session_id=session_id,
            turn_id=turn_id,
            type=event_type,
            data={"status": "pending"},
        )

    events = await read_events(db_session, session_id=session_id)

    assert [event.type for event in events] == list(PHASE4_STREAM_TYPES)
    assert [event.seq for event in events] == [1, 2, 3]


async def test_phase3_events_are_appended(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """События Phase 3 записываются в поток с данными без аргументов и результатов."""

    session_id, turn_id = await _session_and_turn(db_session, workspace_id, project_id)

    for event_type in PHASE3_STREAM_TYPES:
        await append_event(
            db_session,
            session_id=session_id,
            turn_id=turn_id,
            type=event_type,
            data={"name": "fs_read", "status": "succeeded"},
        )

    events = await read_events(db_session, session_id=session_id)

    assert [event.type for event in events] == list(PHASE3_STREAM_TYPES)
    assert [event.seq for event in events] == [1, 2, 3, 4, 5, 6]
    assert events[0].data == {"name": "fs_read", "status": "succeeded"}


def test_tool_call_payload_uses_fixed_field_names() -> None:
    """Имена полей события вызова тулза зафиксированы D11."""

    started = tool_call_started_data(
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        name="fs_read",
        kind="builtin",
        iteration=1,
    )
    completed = tool_call_completed_data(
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        name="fs_read",
        kind="builtin",
        status="succeeded",
        duration_ms=12,
        result_length=34,
    )

    assert set(started) == {"tool_call_id", "turn_id", "name", "kind", "iteration"}
    assert set(completed) == {
        "tool_call_id",
        "turn_id",
        "name",
        "kind",
        "status",
        "duration_ms",
        "result_length",
    }
    assert "arguments" not in started
    assert "result" not in completed


def test_approval_payload_uses_fixed_field_names() -> None:
    """Имена полей события подтверждения зафиксированы D11; вид обязателен (D6)."""

    requested = approval_requested_data(
        approval_id=uuid.uuid4(),
        kind="tool_call",
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_name="git_push",
        status="pending",
        expires_at="2026-12-06T12:00:00+00:00",
    )
    resolved = approval_resolved_data(
        approval_id=uuid.uuid4(),
        kind="tool_call",
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_name="git_push",
        status="approved",
        decided_by="user-1",
        comment="можно",
    )

    assert set(requested) == {
        "approval_id",
        "kind",
        "tool_call_id",
        "turn_id",
        "tool_name",
        "status",
        "expires_at",
    }
    assert set(resolved) == {
        "approval_id",
        "kind",
        "tool_call_id",
        "turn_id",
        "tool_name",
        "status",
        "decided_by",
        "comment",
    }
    assert "arguments" not in requested


def test_task_acceptance_approval_has_no_tool_call_fields() -> None:
    """У подтверждения приёмки задачи вызова тулза нет: поля необязательны (D6)."""

    requested = approval_requested_data(
        approval_id=uuid.uuid4(),
        kind="task_acceptance",
        turn_id=uuid.uuid4(),
        status="pending",
        expires_at="2026-12-06T12:00:00+00:00",
    )

    assert set(requested) == {"approval_id", "kind", "turn_id", "status", "expires_at"}
    assert "tool_call_id" not in requested
    assert "tool_name" not in requested


def test_question_payload_keeps_text_in_the_stream_only() -> None:
    """Текст вопроса и ответа нужен карточке в чате и остаётся в потоке сессии (D11)."""

    asked = question_asked_data(
        question_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        question="Какой порт занять?",
        status="pending",
        expires_at="2026-12-06T12:00:00+00:00",
        context="контекст вопроса",
    )
    answered = question_answered_data(
        question_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        answer="Порт 8000",
        status="answered",
        answered_by="user-1",
    )

    assert set(asked) == {
        "question_id",
        "turn_id",
        "task_id",
        "step_id",
        "question",
        "status",
        "expires_at",
        "context",
    }
    assert set(answered) == {
        "question_id",
        "turn_id",
        "task_id",
        "step_id",
        "answer",
        "status",
        "answered_by",
    }


def test_surface_open_payload_carries_deep_link() -> None:
    """Открытие поверхности несёт адрес deep-link текущего проекта (D14)."""

    data = surface_open_data(
        surface="task",
        path="/workspaces/w1/projects/p1/tasks/t1",
        params={"tab": "artifacts"},
    )

    assert set(data) == {"surface", "path", "params"}
    assert data["params"] == {"tab": "artifacts"}
    assert surface_open_data(surface="board", path="/board") == {
        "surface": "board",
        "path": "/board",
    }


def test_subagent_payload_uses_fixed_field_names() -> None:
    """Имена полей события саб-агента зафиксированы D11."""

    started = subagent_started_data(
        subagent_session_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        name="subagent_spawn",
    )
    completed = subagent_completed_data(
        subagent_session_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        name="subagent_spawn",
        status="completed",
        iterations=2,
        result_length=120,
        duration_ms=900,
    )

    assert set(started) == {"subagent_session_id", "tool_call_id", "turn_id", "name"}
    assert set(completed) == {
        "subagent_session_id",
        "tool_call_id",
        "turn_id",
        "name",
        "status",
        "iterations",
        "result_length",
        "duration_ms",
    }
    assert "task" not in started
    assert "result" not in completed


def test_turn_completed_payload_carries_counters() -> None:
    """Итог хода дополняется числом вызовов тулзов и итераций (D11)."""

    assert turn_completed_data(tool_calls=3, iterations=2) == {"tool_calls": 3, "iterations": 2}
    assert turn_completed_data() == {}


async def test_unknown_stream_type_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Неизвестный тип события потока отклоняется."""

    session_id, turn_id = await _session_and_turn(db_session, workspace_id, project_id)

    with pytest.raises(ValidationError):
        await append_event(
            db_session,
            session_id=session_id,
            turn_id=turn_id,
            type="tool_call_unknown",
            data={},
        )
