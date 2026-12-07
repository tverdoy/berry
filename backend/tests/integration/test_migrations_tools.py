"""Схема Phase 3: таблицы, столбцы и ограничения после миграций 0008 и 0009."""

from __future__ import annotations

import uuid

import pytest
from app.agent.models import (
    MESSAGE_ROLE_TOOL,
    STREAM_APPROVAL_REQUESTED,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    AgentMessage,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
    AgentUsage,
)
from app.office.models import Approval
from app.tools.models import AgentToolCall
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

NEW_TABLES = (
    "agent_tool_calls",
    "approvals",
    "project_tool_policies",
    "sandbox_runs",
    "project_repositories",
    "pull_requests",
    "mcp_servers",
)


async def _table_names(session: AsyncSession) -> set[str]:
    result = await session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    return {str(row[0]) for row in result}


async def _column_names(session: AsyncSession, table: str) -> set[str]:
    result = await session.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
        {"table": table},
    )
    return {str(row[0]) for row in result}


async def test_phase3_tables_exist(db_session: AsyncSession) -> None:
    """Все таблицы Phase 3 созданы миграциями 0008 и 0009."""

    tables = await _table_names(db_session)

    for table in NEW_TABLES:
        assert table in tables, table


async def test_phase3_columns_exist(db_session: AsyncSession) -> None:
    """Расширены agent_sessions, agent_usage и agent_tool_calls."""

    sessions = await _column_names(db_session, "agent_sessions")
    assert {"kind", "parent_session_id", "parent_turn_id"} <= sessions

    usage = await _column_names(db_session, "agent_usage")
    assert "subagent_session_id" in usage

    calls = await _column_names(db_session, "agent_tool_calls")
    assert "mcp_server_id" in calls


async def test_subagent_session_is_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Сессия саб-агента: kind = subagent и ссылка на родителя (D9)."""

    parent = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Родитель")
    db_session.add(parent)
    await db_session.flush()

    child = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Саб-агент",
        kind="subagent",
        parent_session_id=parent.id,
    )
    db_session.add(child)
    await db_session.flush()

    assert child.kind == "subagent"
    assert child.parent_session_id == parent.id


async def test_unknown_session_kind_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Ограничение значений kind работает."""

    db_session.add(
        AgentSession(
            workspace_id=workspace_id,
            project_id=project_id,
            title="Ошибка",
            kind="unknown",
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_subagent_usage_purpose_is_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Расход саб-агента пишется в сессию родителя с purpose = subagent (D9)."""

    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    usage = AgentUsage(
        session_id=session.id,
        provider_type="openai_compatible",
        model_identifier="gpt-4o-mini",
        input_tokens=10,
        output_tokens=5,
        purpose="subagent",
        subagent_session_id=session.id,
    )
    db_session.add(usage)
    await db_session.flush()

    assert usage.purpose == "subagent"
    assert usage.subagent_session_id == session.id


async def test_new_stream_event_types_are_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Поток принимает новые типы Phase 3 (D11)."""

    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    turn = AgentTurn(session_id=session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()

    types = (
        STREAM_TOOL_CALL_STARTED,
        STREAM_TOOL_CALL_COMPLETED,
        STREAM_APPROVAL_REQUESTED,
        STREAM_SUBAGENT_COMPLETED,
    )
    for index, event_type in enumerate(types, start=1):
        db_session.add(
            AgentStreamEvent(
                session_id=session.id,
                turn_id=turn.id,
                seq=index,
                type=event_type,
                data={},
            )
        )
    await db_session.flush()


async def test_tool_role_message_is_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Сообщение роли tool: результаты вызовов тулзов в контексте хода (D2)."""

    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    message = AgentMessage(
        session_id=session.id,
        role=MESSAGE_ROLE_TOOL,
        content="результат вызова",
        seq=1,
    )
    db_session.add(message)
    await db_session.flush()

    assert message.role == "tool"


async def test_unknown_message_role_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Ограничение ролей сообщения работает."""

    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    db_session.add(AgentMessage(session_id=session.id, role="system", content="что-то", seq=1))

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_tool_call_and_approval_are_linked(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Вызов тулза и запрос подтверждения связаны один к одному (D2, D4)."""

    session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(session)
    await db_session.flush()

    turn = AgentTurn(session_id=session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()

    call = AgentToolCall(
        session_id=session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="git_push",
        kind="builtin",
        arguments={"branch": "agent/abc"},
        status="pending_approval",
    )
    db_session.add(call)
    await db_session.flush()

    approval = Approval(
        session_id=session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="git_push",
        arguments={"branch": "agent/abc"},
        status="pending",
        expires_at=call.created_at,
    )
    db_session.add(approval)
    await db_session.flush()

    call.approval_id = approval.id
    await db_session.flush()

    assert call.approval_id == approval.id

    duplicate = Approval(
        session_id=session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="git_push",
        arguments={},
        status="pending",
        expires_at=call.created_at,
    )
    db_session.add(duplicate)

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()
