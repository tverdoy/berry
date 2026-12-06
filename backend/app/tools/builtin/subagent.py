"""Тулз порождения саб-агента: дочерняя сессия с урезанным набором тулзов (D9).

Тулз работает через сервис саб-агентов хода. Если сервис не собран исполнителем,
используется зависимость текущего хода: она публикуется рантаймом хода на время
исполнения. Текст задания и ответ саб-агента в события не попадают (D10).
"""

from __future__ import annotations

from typing import Any

from app.agent.subagents.deps import current_subagent_deps
from app.agent.subagents.runner import SubagentRunner
from app.tools.contracts import (
    TOOL_KIND_SUBAGENT,
    TOOL_MODE_ALLOWED,
    ToolResult,
    ToolRunContext,
    ToolSpec,
)

SUBAGENT_TOOL_NAME = "subagent_spawn"

SUBAGENT_SPEC = ToolSpec(
    name=SUBAGENT_TOOL_NAME,
    description=(
        "Породить саб-агента: отдельный диалог с урезанным набором тулзов, который "
        "решает задачу и возвращает ответ. Вложенное порождение запрещено."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "Задание саб-агента: что именно ему нужно сделать.",
            },
            "allowed_tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Тулзы, доступные саб-агенту. Если список не задан, доступны тулзы "
                    "родителя без порождения саб-агентов."
                ),
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_SUBAGENT,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)


class SubagentSpawnTool:
    """Порождение саб-агента: дочерняя сессия, свой ход, ответ родителю."""

    name = SUBAGENT_TOOL_NAME
    spec = SUBAGENT_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запускает саб-агента и возвращает его ответ результатом тулза."""

        service = ctx.services.subagent
        if service is None:
            deps = current_subagent_deps()
            if deps is None or deps.executor_factory is None:
                return ToolResult(
                    content="Порождение саб-агента недоступно в этом ходе",
                    is_error=True,
                    error_code="subagent_unavailable",
                )
            service = SubagentRunner(deps)
        return await service.spawn(arguments, ctx)
