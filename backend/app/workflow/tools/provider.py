"""Провайдер тулзов движка workflow для `app.bootstrap` (v2, D7)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.office.roles import OFFICE_TOOL_REQUEST_ACCEPTANCE
from app.tools.contracts import ToolRegistryBuilder, ToolSpec, TurnBootstrapContext
from app.workflow.contracts import ATTEMPT_ACTIVE_STATUSES
from app.workflow.models import NodeAttempt
from app.workflow.tools.handoff import WorkflowHandoffTool
from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC, WorkflowPlanTool


async def is_step_in_workflow_run(session: AsyncSession, step_id: uuid.UUID | None) -> bool:
    """Возвращает True, если шаг принадлежит активной попытке прогона workflow."""

    if step_id is None:
        return False
    attempt_id = (
        await session.execute(
            select(NodeAttempt.id)
            .where(
                NodeAttempt.step_id == step_id,
                NodeAttempt.status.in_(ATTEMPT_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return attempt_id is not None


class WorkflowToolProvider:
    """Регистрация тулзов движка workflow (`workflow_plan`, графовый `handoff`)."""

    name = "workflow"

    def specs(self) -> Sequence[ToolSpec]:
        return (WORKFLOW_PLAN_SPEC,)

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        builder.register(WorkflowPlanTool())
        if ctx.in_workflow_run:
            # В прогоне `handoff` маршрутизирует по рёбрам плана, а приёмка идёт через ноду.
            builder.register(WorkflowHandoffTool())
            builder.exclude(OFFICE_TOOL_REQUEST_ACCEPTANCE)
