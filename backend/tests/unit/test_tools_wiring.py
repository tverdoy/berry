"""Сборка хода: состав встроенных тулзов, роль сессии и границы маршрутизации (D3, D4, D9)."""

from __future__ import annotations

import uuid
from typing import Any

from app.agent.models import SESSION_ACTIVE, AgentSession
from app.bootstrap import all_builtin_tools, all_tool_specs
from app.office.prompts import TASK_HEADING
from app.office.roles import ROLE_CEO, ROLE_DEVELOPER
from app.office.runner import assistant_system_prompt
from app.office.tools.provider import resolve_session_role
from app.tools.contracts import ToolBinding, ToolRunContext, ToolServices, ToolSpec
from app.tools.wiring import (
    _TurnMcp,
    _TurnSandbox,
)


def test_builtin_tools_cover_catalog() -> None:
    """У каждого тулза каталога есть реализация с той же спецификацией (D3).

    Тулзы офиса добавлены в каталог задачей 2.3 change `office-core`; их реализации
    подключены задачами 3.4, 5.2, 6.1, 7.1 и 8.3, поэтому состав реализаций совпадает
    с каталогом целиком.
    """

    tools = all_builtin_tools()
    catalog = {spec.name: spec for spec in all_tool_specs()}

    assert set(tools) == set(catalog)
    for name, tool in tools.items():
        assert tool.spec is catalog[name]


def _agent_session(*, role_key: str | None) -> AgentSession:
    """Сессия агента под тест: основная или сессия роли офиса."""

    return AgentSession(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Диалог",
        status=SESSION_ACTIVE,
        role_key=role_key,
    )


def test_main_session_runs_as_assistant_role() -> None:
    """Основная сессия проекта исполняется в роли ceo (D4, «Роль ассистента»)."""

    role = resolve_session_role(_agent_session(role_key=None))

    assert role is not None
    assert role.role_key == ROLE_CEO


def test_role_session_keeps_own_role() -> None:
    """Сессия роли офиса: реестр хода собирается по набору своей роли (D2, D4)."""

    role = resolve_session_role(_agent_session(role_key=ROLE_DEVELOPER))

    assert role is not None
    assert role.role_key == ROLE_DEVELOPER


def test_unknown_role_key_leaves_session_without_role() -> None:
    """Неизвестный ключ роли: роль не определяется, ход остаётся без роли (D2)."""

    role = resolve_session_role(_agent_session(role_key="marketing"))

    assert role is None


def test_assistant_prompt_has_no_task_block() -> None:
    """Промпт основной сессии: инструкция CEO и нет блока задачи (D4)."""

    prompt = assistant_system_prompt()

    assert "Ты — CEO команды" in prompt
    assert TASK_HEADING not in prompt


class _RecordingSandbox:
    """Песочница под тест: запоминает контексты вызовов."""

    def __init__(self) -> None:
        self.contexts: list[ToolRunContext] = []

    async def ensure(self, ctx: ToolRunContext) -> None:
        self.contexts.append(ctx)


class _RecordingMcp:
    """MCP-сервис под тест: запоминает контексты вызовов."""

    def __init__(self) -> None:
        self.contexts: list[ToolRunContext] = []

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> None:
        self.contexts.append(ctx)


def _context(session_id: uuid.UUID, turn_id: uuid.UUID) -> ToolRunContext:
    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )


async def test_subagent_calls_are_routed_to_the_root_turn() -> None:
    """Песочница и stdio-серверы MCP принадлежат ходу родителя (D9)."""

    session_id = uuid.uuid4()
    turn_id = uuid.uuid4()
    sandbox = _RecordingSandbox()
    mcp = _RecordingMcp()
    turn_sandbox = _TurnSandbox(sandbox, session_id=session_id, turn_id=turn_id)  # type: ignore[arg-type]
    turn_mcp = _TurnMcp(mcp, session_id=session_id, turn_id=turn_id)  # type: ignore[arg-type]
    binding = ToolBinding(spec=ToolSpec(name="mcp__server__tool", description="Тулз"))
    parent = _context(session_id, turn_id)
    child = _context(uuid.uuid4(), turn_id)

    await turn_sandbox.ensure(parent)
    await turn_sandbox.ensure(child)
    await turn_mcp.call(binding, {}, parent)
    await turn_mcp.call(binding, {}, child)

    assert sandbox.contexts[0] is parent
    assert sandbox.contexts[1].session_id == session_id
    assert sandbox.contexts[1].turn_id == turn_id
    assert sandbox.contexts[1].tool_call_id == child.tool_call_id
    assert mcp.contexts[0] is parent
    assert mcp.contexts[1].session_id == session_id
