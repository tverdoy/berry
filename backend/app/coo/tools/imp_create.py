"""Тулз `imp_create`: предложение улучшения по находкам анализа (D13).

Модель приносит только формулировку: название, сводку и описание проблемы. Числа, ссылки и
пороги собирает система из находок и агрегатов, поэтому подменить их в аргументах нельзя:
схема тулза не принимает лишних полей, а доказательства строит сервер.
"""

from __future__ import annotations

from typing import Any

from app.coo.improvements import (
    ERROR_INVALID_ARGUMENTS,
    CooError,
    CooValidationError,
    create_improvement,
)
from app.coo.tools.base import coo_session, tool_failure, tool_success
from app.coo.tools.provider import IMP_CREATE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext


class ImpCreateTool:
    """Создаёт предложение улучшения по находкам текущего анализа (D13)."""

    name = "imp_create"
    spec = IMP_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт предложение улучшения в статусе `proposed`."""

        try:
            title = str(arguments.get("title") or "").strip()
            summary = str(arguments.get("summary") or "").strip()
            problem = str(arguments.get("problem") or "").strip()
            finding_ids = arguments.get("finding_ids")
            if not isinstance(finding_ids, list) or not all(
                isinstance(item, str) for item in finding_ids
            ):
                raise CooValidationError(
                    "finding_ids должен быть списком идентификаторов находок",
                    coo_code=ERROR_INVALID_ARGUMENTS,
                )
            if not title or not summary or not problem:
                raise CooValidationError(
                    "Название, сводка и описание проблемы обязательны",
                    coo_code=ERROR_INVALID_ARGUMENTS,
                )
            async with coo_session() as session:
                improvement = await create_improvement(
                    session,
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    title=title,
                    summary=summary,
                    problem=problem,
                    finding_ids=finding_ids,
                    created_by_session_id=ctx.session_id,
                )
                return tool_success(
                    {
                        "imp_id": str(improvement.id),
                        "status": improvement.status,
                        "severity": improvement.severity,
                        "findings_count": len(improvement.finding_ids),
                    }
                )
        except CooError as exc:
            return tool_failure(exc)
