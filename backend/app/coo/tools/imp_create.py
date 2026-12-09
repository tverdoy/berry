"""Тулз `imp_create`: доказательное предложение улучшения с проверкой `analysis_id` (v2, D12)."""

from __future__ import annotations

import uuid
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
    """Создаёт предложение улучшения по находкам текущего анализа (v2, D12)."""

    name = "imp_create"
    spec = IMP_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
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
            analysis_id: uuid.UUID | None = None
            raw_analysis_id = arguments.get("analysis_id")
            if raw_analysis_id is not None and str(raw_analysis_id).strip():
                try:
                    analysis_id = uuid.UUID(str(raw_analysis_id).strip())
                except ValueError as exc:
                    raise CooValidationError(
                        "Некорректный идентификатор analysis_id",
                        coo_code=ERROR_INVALID_ARGUMENTS,
                    ) from exc

            raw_category = arguments.get("category")
            category = str(raw_category).strip() if raw_category is not None else None
            raw_proposed = arguments.get("proposed_change")
            proposed_change = str(raw_proposed).strip() if raw_proposed is not None else None
            raw_dedup = arguments.get("dedup_key")
            dedup_key = str(raw_dedup).strip() if raw_dedup is not None else None

            async with coo_session() as session:
                improvement = await create_improvement(
                    session,
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    title=title,
                    summary=summary,
                    problem=problem,
                    finding_ids=finding_ids,
                    analysis_id=analysis_id,
                    category=category or None,
                    proposed_change=proposed_change or None,
                    dedup_key=dedup_key or None,
                    created_by_session_id=ctx.session_id,
                )
                return tool_success(
                    {
                        "imp_id": str(improvement.id),
                        "status": improvement.status,
                        "severity": improvement.severity,
                        "category": improvement.category,
                        "findings_count": len(improvement.finding_ids),
                    }
                )
        except CooError as exc:
            return tool_failure(exc)
