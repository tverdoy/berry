"""Integration-тесты исполнителя вызовов тулзов: статусы, события, ошибки, отмена.

Проверяется запись вызовов, порядок `seq`, редакция секретов, обрезка результата и
перевод открытых вызовов в отмену при завершении хода (D2, D3, D10, D11).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.agent.adapters import ToolDefinition
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    TURN_RUNNING,
    AgentMessage,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
    ModelProvider,
)
from app.agent.providers import provider_v2_aad
from app.core.config import Settings
from app.core.crypto import encrypt_secret, mask_secret
from app.core.db import session_scope
from app.events.models import Event
from app.identity.models import Workspace
from app.office.approvals import (
    DECISION_APPROVE,
    DECISION_DENY,
    cancel_pending_approvals,
    create_approval,
    decide_approval,
)
from app.office.models import Approval
from app.tools.contracts import (
    MCP_TRANSPORT_HTTP,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_BUILTIN,
    TOOL_KIND_MCP,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ApprovalExpired,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolResult,
    ToolRunContext,
    ToolServices,
    ToolSpec,
    TurnSuspendRequested,
    TurnToolScope,
)
from app.tools.events import TOOL_CALL_COMPLETED, TOOL_CALL_STARTED
from app.tools.executor import TurnToolExecutor
from app.tools.models import AgentToolCall, McpServer, ProjectToolPolicy
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER_SECRET = "sk-live-0123456789abcdefghij"


class FakeTool:
    """Встроенный тулз под тест: считает вызовы и возвращает заданный результат."""

    def __init__(
        self,
        spec: ToolSpec,
        *,
        content: str = "результат тулза",
        is_error: bool = False,
        error_code: str | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.name = spec.name
        self.spec = spec
        self.content = content
        self.is_error = is_error
        self.error_code = error_code
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        self.calls.append(arguments)
        if self.raises is not None:
            raise self.raises
        return ToolResult(content=self.content, is_error=self.is_error, error_code=self.error_code)


class FakeMcp:
    """MCP-сервис под тест: фиксирует вызовы и возвращает результат сервера."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        """Реестр хода уже собран: обнаружение в исполнителе не используется."""
        return ()

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        self.calls.append((binding.name, arguments))
        return ToolResult(content="ответ сервера")

    async def aclose(self) -> None:
        """Закрывать нечего: транспортов у фейка нет."""


class FakeRegistry:
    """Реестр хода под тест: привязки тулзов по имени."""

    def __init__(self, bindings: tuple[ToolBinding, ...]) -> None:
        self._bindings = {binding.name: binding for binding in bindings}

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(binding.definition() for binding in self._bindings.values())

    def get(self, name: str) -> ToolBinding | None:
        return self._bindings.get(name)


def _spec(name: str = "fs_read", *, mode: str = TOOL_MODE_ALLOWED) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="Чтение файла",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        kind=TOOL_KIND_BUILTIN,
        default_mode=mode,
    )


async def _seed_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn]:
    """Сессия и ход агента: вызовы тулзов принадлежат ходу (D2)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Ход с тулзом",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return agent_session, turn


def _executor(
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    registry: FakeRegistry,
    settings: Settings | None = None,
    deadline: datetime | None = None,
    services: ToolServices | None = None,
) -> TurnToolExecutor:
    scope = TurnToolScope(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        deadline=deadline,
    )
    return TurnToolExecutor(scope=scope, services=services, settings=settings)


def _request(name: str = "fs_read", *, arguments: dict[str, Any] | None = None) -> ToolCallRequest:
    return ToolCallRequest(
        name=name,
        arguments=arguments if arguments is not None else {"path": "a.txt"},
        iteration=1,
        position=1,
        call_id="call-1",
    )


async def _reload_call(db_session: AsyncSession, call_id: uuid.UUID) -> AgentToolCall:
    """Читает вызов заново: отмена могла прийти из другой сессии."""

    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.id == call_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _calls(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentToolCall]:
    result = await db_session.execute(
        select(AgentToolCall).where(AgentToolCall.session_id == session_id)
    )
    return list(result.scalars().all())


async def _journal(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(select(Event).where(Event.type == event_type))
    return list(result.scalars().all())


async def _stream(db_session: AsyncSession, event_type: str) -> list[dict[str, object]]:
    result = await db_session.execute(
        select(AgentStreamEvent).where(AgentStreamEvent.type == event_type)
    )
    return [dict(item.data) for item in result.scalars().all()]


async def test_successful_call_is_recorded_and_published(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Успешный вызов переходит в succeeded, результат сохранён, события опубликованы."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec())
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request())

    assert outcome.status == TOOL_CALL_SUCCEEDED
    assert outcome.content == "результат тулза"
    assert outcome.is_error is False
    assert tool.calls == [{"path": "a.txt"}]

    calls = await _calls(db_session, agent_session.id)
    assert len(calls) == 1
    assert calls[0].status == TOOL_CALL_SUCCEEDED
    assert calls[0].result == "результат тулза"
    assert calls[0].duration_ms is not None

    started = await _journal(db_session, TOOL_CALL_STARTED)
    completed = await _journal(db_session, TOOL_CALL_COMPLETED)
    assert len(started) == 1
    assert len(completed) == 1
    assert completed[0].payload["status"] == TOOL_CALL_SUCCEEDED
    assert completed[0].payload["result_length"] == len("результат тулза")
    assert "arguments" not in completed[0].payload

    stream_started = await _stream(db_session, STREAM_TOOL_CALL_STARTED)
    stream_completed = await _stream(db_session, STREAM_TOOL_CALL_COMPLETED)
    assert len(stream_started) == 1
    assert len(stream_completed) == 1
    assert stream_completed[0]["tool_call_id"] == str(calls[0].id)


async def test_mcp_call_is_linked_to_server(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Вызов тулза MCP-сервера связан с сервером в записи и в итоге (D2, D14)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    server = McpServer(
        project_id=project_id,
        name="docs",
        transport=MCP_TRANSPORT_HTTP,
        url="https://mcp.example.com/mcp",
    )
    db_session.add(server)
    await db_session.commit()
    spec = ToolSpec(
        name="mcp__docs__echo",
        description="Эхо",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
        kind=TOOL_KIND_MCP,
    )
    mcp = FakeMcp()
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=FakeRegistry(
            (ToolBinding(spec=spec, mcp_server_id=server.id, mcp_tool_name="echo"),)
        ),
        services=ToolServices(mcp=mcp),
    )

    outcome = await executor.execute(_request("mcp__docs__echo", arguments={"text": "привет"}))

    assert outcome.status == TOOL_CALL_SUCCEEDED
    assert outcome.mcp_server_id == server.id
    assert mcp.calls == [("mcp__docs__echo", {"text": "привет"})]

    # Отключённый тулз MCP не исполняется, но запись остаётся связанной с сервером.
    # Политики кэшируются на ход (v2, D7), поэтому новый исполнитель видит обновлённую политику.
    db_session.add(
        ProjectToolPolicy(project_id=project_id, tool_name=spec.name, mode=TOOL_MODE_DISABLED)
    )
    await db_session.commit()
    executor_after_disable = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=FakeRegistry(
            (ToolBinding(spec=spec, mcp_server_id=server.id, mcp_tool_name="echo"),)
        ),
        services=ToolServices(mcp=mcp),
    )
    rejected = await executor_after_disable.execute(
        _request("mcp__docs__echo", arguments={"text": "ещё"})
    )

    assert rejected.status == TOOL_CALL_FAILED
    assert rejected.mcp_server_id == server.id
    assert len(mcp.calls) == 1
    calls = sorted(await _calls(db_session, agent_session.id), key=lambda call: call.seq)
    assert [call.kind for call in calls] == [TOOL_KIND_MCP, TOOL_KIND_MCP]
    assert [call.mcp_server_id for call in calls] == [server.id, server.id]


async def test_call_seq_continues_session_numbering(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """`seq` вызова продолжает нумерацию сообщений сессии (D2)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    db_session.add(
        AgentMessage(
            session_id=agent_session.id,
            role="user",
            content="Привет",
            seq=1,
            turn_id=turn.id,
        )
    )
    await db_session.commit()
    tool = FakeTool(_spec())
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    await executor.execute(_request())

    calls = await _calls(db_session, agent_session.id)
    assert calls[0].seq == 2


async def test_tool_error_marks_call_failed(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Ошибка тулза не роняет ход: вызов failed, модель получает результат с ошибкой."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec(), content="нет такого файла", is_error=True, error_code="tool_failed")
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request())

    assert outcome.is_error is True
    assert outcome.error_code == "tool_failed"
    calls = await _calls(db_session, agent_session.id)
    assert calls[0].status == TOOL_CALL_FAILED
    assert calls[0].is_error is True


async def test_raised_exception_becomes_tool_failed(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Исключение тулза превращается в результат с ошибкой `tool_failed`."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec(), raises=RuntimeError("сбой тулза"))
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request())

    assert outcome.is_error is True
    assert outcome.error_code == "tool_failed"
    calls = await _calls(db_session, agent_session.id)
    assert calls[0].status == TOOL_CALL_FAILED


async def test_unknown_tool_is_not_executed(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Вызов тулза вне реестра хода даёт ошибку `tool_not_found` (D3)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec())
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request("shell_exec", arguments={"command": "ls"}))

    assert outcome.error_code == "tool_not_found"
    assert tool.calls == []
    calls = await _calls(db_session, agent_session.id)
    assert calls[0].status == TOOL_CALL_FAILED
    assert calls[0].error_code == "tool_not_found"


async def test_disabled_tool_is_not_executed(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Тулз в режиме disabled не исполняется (D3)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec())
    db_session.add(
        ProjectToolPolicy(project_id=project_id, tool_name=tool.spec.name, mode=TOOL_MODE_DISABLED)
    )
    await db_session.commit()
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request())

    assert outcome.error_code == "tool_disabled"
    assert tool.calls == []
    calls = await _calls(db_session, agent_session.id)
    assert calls[0].error_code == "tool_disabled"


async def test_invalid_arguments_are_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Аргументы вне схемы дают ошибку `invalid_arguments` (D3)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec())
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request(arguments={"path": 42}))

    assert outcome.error_code == "invalid_arguments"
    assert tool.calls == []


async def test_approval_is_required_before_execution(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Тулз в режиме approval_required ждёт решения человека и только затем исполняется."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    session_id = agent_session.id
    tool = FakeTool(_spec("shell_exec", mode=TOOL_MODE_APPROVAL_REQUIRED))
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn.id,
        registry=registry,
        settings=Settings(agent_approval_poll_seconds=0.05),
    )

    with pytest.raises(TurnSuspendRequested) as suspended:
        await executor.execute(_request("shell_exec"))
    assert tool.calls == []

    calls = await _calls(db_session, session_id)
    assert len(calls) == 1
    assert calls[0].id == suspended.value.call_id
    assert calls[0].status == TOOL_CALL_PENDING_APPROVAL

    async with session_scope() as scope:
        approval = await create_approval(
            scope,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn.id,
            tool_call_id=calls[0].id,
            tool_name="shell_exec",
            arguments={"path": "a.txt"},
        )
        stored_call = await scope.get(AgentToolCall, calls[0].id)
        assert stored_call is not None
        stored_call.approval_id = approval.id
        await scope.flush()
        await decide_approval(
            scope,
            workspace_id=workspace_id,
            approval=approval,
            decision=DECISION_APPROVE,
            decided_by=await workspace_owner_id(db_session, workspace_id),
        )

    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    outcome = await executor.resume_suspended_call(calls[0])

    assert outcome is not None
    assert outcome.status == TOOL_CALL_SUCCEEDED
    assert tool.calls == [{"path": "a.txt"}]


async def test_denied_approval_stops_execution(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Отказ человека возвращает модели ошибку `approval_denied` (D4)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    session_id = agent_session.id
    tool = FakeTool(_spec("shell_exec", mode=TOOL_MODE_APPROVAL_REQUIRED))
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn.id,
        registry=registry,
        settings=Settings(agent_approval_poll_seconds=0.05),
    )

    with pytest.raises(TurnSuspendRequested):
        await executor.execute(_request("shell_exec"))

    calls = await _calls(db_session, session_id)
    async with session_scope() as scope:
        approval = await create_approval(
            scope,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn.id,
            tool_call_id=calls[0].id,
            tool_name="shell_exec",
            arguments={"path": "a.txt"},
        )
        stored_call = await scope.get(AgentToolCall, calls[0].id)
        assert stored_call is not None
        stored_call.approval_id = approval.id
        await scope.flush()
        await decide_approval(
            scope,
            workspace_id=workspace_id,
            approval=approval,
            decision=DECISION_DENY,
            decided_by=await workspace_owner_id(db_session, workspace_id),
            comment="не нужно",
        )

    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    outcome = await executor.resume_suspended_call(calls[0])

    assert outcome is not None
    assert outcome.status == TOOL_CALL_DENIED
    assert outcome.error_code == "approval_denied"
    assert outcome.content == "не нужно"
    assert tool.calls == []


async def workspace_owner_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """Идентификатор владельца workspace: он принимает решение по запросу."""

    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    assert workspace.created_by is not None
    return workspace.created_by


async def test_expired_approval_fails_the_call(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Истечение срока подтверждения отказывает в вызове и останавливает ход (D4)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    session_id = agent_session.id
    tool = FakeTool(_spec("shell_exec", mode=TOOL_MODE_APPROVAL_REQUIRED))
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn.id,
        registry=registry,
        settings=Settings(agent_approval_poll_seconds=0.05),
        deadline=datetime.now(UTC) + timedelta(milliseconds=100),
    )

    with pytest.raises(TurnSuspendRequested):
        await executor.execute(_request("shell_exec"))

    calls = await _calls(db_session, session_id)
    async with session_scope() as scope:
        approval = await create_approval(
            scope,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn.id,
            tool_call_id=calls[0].id,
            tool_name="shell_exec",
            arguments={"path": "a.txt"},
            deadline=datetime.now(UTC) - timedelta(seconds=1),
        )
        stored_call = await scope.get(AgentToolCall, calls[0].id)
        assert stored_call is not None
        stored_call.approval_id = approval.id
        await scope.flush()

    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    with pytest.raises(ApprovalExpired):
        await executor.resume_suspended_call(calls[0])

    assert tool.calls == []
    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    assert calls[0].status == TOOL_CALL_FAILED
    assert calls[0].error_code == "approval_timeout"


async def test_cancelled_turn_stops_the_call(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Отмена хода во время ожидания подтверждения отменяет вызов (D4)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    session_id = agent_session.id
    tool = FakeTool(_spec("shell_exec", mode=TOOL_MODE_APPROVAL_REQUIRED))
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn.id,
        registry=registry,
        settings=Settings(agent_approval_poll_seconds=0.05),
    )

    with pytest.raises(TurnSuspendRequested):
        await executor.execute(_request("shell_exec"))

    calls = await _calls(db_session, session_id)
    async with session_scope() as scope:
        approval = await create_approval(
            scope,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn.id,
            tool_call_id=calls[0].id,
            tool_name="shell_exec",
            arguments={"path": "a.txt"},
        )
        stored_call = await scope.get(AgentToolCall, calls[0].id)
        assert stored_call is not None
        stored_call.approval_id = approval.id
        await scope.flush()
        await cancel_pending_approvals(
            scope,
            workspace_id=workspace_id,
            turn_id=turn.id,
        )

    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    with pytest.raises(ToolCancelled):
        await executor.resume_suspended_call(calls[0])

    assert tool.calls == []
    db_session.expire_all()
    calls = await _calls(db_session, session_id)
    assert calls[0].status == TOOL_CALL_CANCELLED


async def test_result_is_truncated_to_limit(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Результат тулза обрезается до лимита размера (D2)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec(), content="x" * 500)
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
        settings=Settings(tool_result_max_bytes=120),
    )

    outcome = await executor.execute(_request())

    assert len(outcome.content.encode("utf-8")) <= 120
    assert "[... truncated" in outcome.content
    calls = await _calls(db_session, agent_session.id)
    assert len((calls[0].result or "").encode("utf-8")) <= 120
    assert "[... truncated" in (calls[0].result or "")


async def test_secret_in_result_is_masked(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Секрет проекта не попадает в сохранённый результат (D2, D10)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    provider_id = uuid.uuid4()
    db_session.add(
        ModelProvider(
            id=provider_id,
            workspace_id=workspace_id,
            name="OpenAI",
            type="openai_compatible",
            base_url="https://api.example.com/v1",
            encrypted_key=encrypt_secret(
                PROVIDER_SECRET,
                aad=provider_v2_aad(workspace_id=workspace_id, provider_id=provider_id),
            ),
            key_mask=mask_secret(PROVIDER_SECRET),
            enabled=True,
        )
    )
    await db_session.commit()

    tool = FakeTool(_spec(), content=f"ключ провайдера: {PROVIDER_SECRET}")
    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    outcome = await executor.execute(_request())

    assert PROVIDER_SECRET not in outcome.content
    calls = await _calls(db_session, agent_session.id)
    assert PROVIDER_SECRET not in (calls[0].result or "")


async def test_open_call_is_cancelled_with_turn(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Завершение хода переводит открытый вызов и запрос подтверждения в отмену (D2, D4)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    tool = FakeTool(_spec())
    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name=tool.spec.name,
        kind=TOOL_KIND_BUILTIN,
        arguments={"path": "a.txt"},
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name=tool.spec.name,
        arguments={"path": "a.txt"},
        status="pending",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(approval)
    await db_session.commit()

    registry = FakeRegistry((ToolBinding(spec=tool.spec, builtin=tool),))
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        registry=registry,
    )

    await executor.aclose()

    stored = await _reload_call(db_session, call.id)
    assert stored.status == TOOL_CALL_CANCELLED
    stored_approval = (
        await db_session.execute(
            select(Approval)
            .where(Approval.id == approval.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_approval.status == "cancelled"
    completed = await _journal(db_session, TOOL_CALL_COMPLETED)
    assert len(completed) == 1
    assert completed[0].payload["status"] == TOOL_CALL_CANCELLED
