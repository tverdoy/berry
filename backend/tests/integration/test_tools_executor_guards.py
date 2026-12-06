"""Integration-тесты исполнителя: телеметрия без имён MCP, отмена вызова и её область.

Проверяется, что спаны и логи называют тулз служебным именем (D12), что отмена
хода не превращается в ошибку тулза (D2), и что отмена открытых вызовов не
задевает вызовы другой сессии (D2, D9).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.adapters import ToolDefinition
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.tools.contracts import (
    MCP_TRANSPORT_HTTP,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_RUNNING,
    TOOL_KIND_BUILTIN,
    TOOL_KIND_MCP,
    TOOL_MODE_ALLOWED,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolResult,
    ToolRunContext,
    ToolSpec,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor, cancel_open_tool_calls
from app.tools.models import AgentToolCall, McpServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class RecordingSpan:
    """Спан под тест: запоминает имя и атрибуты."""

    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes = attributes

    def __enter__(self) -> RecordingSpan:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class RecordingLogger:
    """Логгер под тест: запоминает предупреждения."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **kwargs: Any) -> None:
        self.records.append((event, kwargs))

    def info(self, event: str, **kwargs: Any) -> None:
        return None

    def debug(self, event: str, **kwargs: Any) -> None:
        return None

    def error(self, event: str, **kwargs: Any) -> None:
        return None

    def exception(self, event: str, **kwargs: Any) -> None:
        return None


class FakeRegistry:
    """Реестр под тест: одна привязка тулза."""

    def __init__(self, binding: ToolBinding) -> None:
        self._binding = binding

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return (self._binding.definition(),)

    def get(self, name: str) -> ToolBinding | None:
        return self._binding if self._binding.name == name else None


class RaisingTool:
    """Тулз под тест: поднимает заданное исключение."""

    def __init__(self, spec: ToolSpec, error: Exception) -> None:
        self.name = spec.name
        self.spec = spec
        self._error = error

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        raise self._error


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
    binding: ToolBinding,
) -> TurnToolExecutor:
    scope = TurnToolScope(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=FakeRegistry(binding),
    )
    return TurnToolExecutor(scope=scope)


def _request(name: str) -> ToolCallRequest:
    return ToolCallRequest(name=name, arguments={}, iteration=1, position=1, call_id="call-1")


async def _reload(db_session: AsyncSession, call_id: uuid.UUID) -> AgentToolCall:
    """Читает вызов заново: изменения могли прийти из другой транзакции."""

    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.id == call_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def test_span_and_log_use_service_tool_label(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Имя MCP-сервера и его тулза не попадают в спаны и логи (D12)."""

    spans: list[RecordingSpan] = []
    logger = RecordingLogger()

    def _span(name: str, attributes: dict[str, Any] | None = None) -> RecordingSpan:
        span = RecordingSpan(name, dict(attributes or {}))
        spans.append(span)
        return span

    monkeypatch.setattr("app.tools.executor.start_span", _span)
    monkeypatch.setattr("app.tools.executor.log", logger)

    spec = ToolSpec(
        name="mcp__echo__echo",
        description="Эхо",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        kind=TOOL_KIND_MCP,
        default_mode=TOOL_MODE_ALLOWED,
        approval_mandatory=False,
    )
    server = McpServer(
        project_id=project_id,
        name="echo",
        transport=MCP_TRANSPORT_HTTP,
        url="https://mcp.example.com/mcp",
    )
    db_session.add(server)
    await db_session.commit()
    binding = ToolBinding(
        spec=spec,
        builtin=RaisingTool(spec, RuntimeError("сбой")),
        mcp_server_id=server.id,
        mcp_tool_name="echo",
    )
    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        binding=binding,
    )

    await executor.execute(_request("mcp__echo__echo"))

    assert logger.records, "Ошибка тулза должна попасть в лог"
    event, fields = logger.records[-1]
    assert event == "tool.failed"
    assert fields["tool"] == "mcp"
    assert "mcp__echo__echo" not in str(fields)
    assert spans, "Вызов тулза должен иметь спан"
    assert spans[-1].name == "tool.call"
    assert spans[-1].attributes["tool"] == "mcp"
    assert "mcp__echo__echo" not in str(spans[-1].attributes)


async def test_builtin_tool_label_keeps_tool_name(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Встроенный тулз в спанах и логах называется своим именем (D12)."""

    logger = RecordingLogger()
    monkeypatch.setattr("app.tools.executor.log", logger)

    spec = ToolSpec(
        name="fs_read",
        description="Чтение файла",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_ALLOWED,
    )
    binding = ToolBinding(spec=spec, builtin=RaisingTool(spec, RuntimeError("сбой")))
    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        binding=binding,
    )

    await executor.execute(_request("fs_read"))

    assert logger.records[-1][1]["tool"] == "fs_read"


async def test_cancelled_tool_call_is_marked_cancelled(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена хода не становится ошибкой тулза: запись вызова отменена (D2)."""

    spec = ToolSpec(
        name="fs_read",
        description="Чтение файла",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_ALLOWED,
    )
    binding = ToolBinding(spec=spec, builtin=RaisingTool(spec, ToolCancelled("ход отменён")))
    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    executor = _executor(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        binding=binding,
    )

    with pytest.raises(ToolCancelled):
        await executor.execute(_request("fs_read"))
    await db_session.commit()

    calls = (
        (
            await db_session.execute(
                select(AgentToolCall).where(AgentToolCall.session_id == agent_session.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(calls) == 1
    assert calls[0].status == TOOL_CALL_CANCELLED
    assert calls[0].error_code != "tool_failed"


async def test_cancel_open_tool_calls_touches_only_own_session(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена открытых вызовов не задевает вызовы другой сессии (D2, D9)."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    other_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Другая сессия",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(other_session)
    await db_session.flush()
    own_call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="fs_read",
        kind=TOOL_KIND_BUILTIN,
        arguments={},
        status=TOOL_CALL_RUNNING,
    )
    foreign_call = AgentToolCall(
        session_id=other_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="fs_read",
        kind=TOOL_KIND_BUILTIN,
        arguments={},
        status=TOOL_CALL_RUNNING,
    )
    db_session.add_all([own_call, foreign_call])
    await db_session.commit()

    cancelled = await cancel_open_tool_calls(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
    )
    await db_session.commit()

    assert cancelled == 1
    assert (await _reload(db_session, own_call.id)).status == TOOL_CALL_CANCELLED
    assert (await _reload(db_session, foreign_call.id)).status == TOOL_CALL_RUNNING


async def test_cancel_open_tool_calls_resolves_session_from_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Без явной сессии отмена берёт владельца хода и не задевает чужую сессию (D2)."""

    _agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    other_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Другая сессия",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(other_session)
    await db_session.flush()
    foreign_call = AgentToolCall(
        session_id=other_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="fs_read",
        kind=TOOL_KIND_BUILTIN,
        arguments={},
        status=TOOL_CALL_RUNNING,
    )
    db_session.add(foreign_call)
    await db_session.commit()

    cancelled = await cancel_open_tool_calls(db_session, workspace_id=workspace_id, turn_id=turn.id)
    await db_session.commit()

    assert cancelled == 0
    assert (await _reload(db_session, foreign_call.id)).status == TOOL_CALL_RUNNING
