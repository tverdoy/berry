"""Сборка хода: состав встроенных тулзов и границы маршрутизации контекста (D3, D9)."""

from __future__ import annotations

import uuid
from typing import Any

from app.office.roles import OFFICE_TOOL_NAMES
from app.tools.catalog import BUILTIN_SPECS
from app.tools.contracts import ToolBinding, ToolRunContext, ToolServices, ToolSpec
from app.tools.wiring import _TurnMcp, _TurnSandbox, builtin_tools


def test_builtin_tools_cover_catalog() -> None:
    """У каждого тулза каталога есть реализация с той же спецификацией (D3).

    Тулзы офиса добавлены в каталог задачей 2.3 change `office-core`, а их реализации
    подключаются задачами 3.4, 5.2, 6.1, 7.1 и 8.3. До тех пор у них нет исполнителя,
    поэтому без реализации допускаются только тулзы офиса; после задачи 8.3 проверка
    возвращается к полному равенству состава.
    """

    tools = builtin_tools()
    catalog = {spec.name: spec for spec in BUILTIN_SPECS}

    assert set(tools) - OFFICE_TOOL_NAMES == set(catalog) - OFFICE_TOOL_NAMES
    assert set(catalog) - set(tools) <= OFFICE_TOOL_NAMES
    for name, tool in tools.items():
        assert tool.spec is catalog[name]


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
