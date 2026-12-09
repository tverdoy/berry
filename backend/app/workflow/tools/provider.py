"""Провайдер тулзов и контекста активного узла DAG для `app.bootstrap` (v2, D1, D3, D7)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.office.prompts import GraphNodeContext
from app.office.roles import OFFICE_TOOL_REQUEST_ACCEPTANCE
from app.office.tools.provider import ActiveWorkflowNodeInfo
from app.tools.contracts import ToolRegistryBuilder, ToolSpec, TurnBootstrapContext
from app.workflow.catalog import AgentNode, PlanDefinition
from app.workflow.contracts import ATTEMPT_ACTIVE_STATUSES
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from app.workflow.tools.handoff import WorkflowHandoffTool
from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC, WorkflowPlanTool


async def resolve_active_node_context(
    session: AsyncSession, agent_session: AgentSession
) -> ActiveWorkflowNodeInfo:
    """Определяет активный `NodeExecution` сессии, допустимые `outcome` и `output_schema`."""

    execution: NodeExecution | None = None
    if agent_session.node_execution_id is not None:
        execution = await session.get(NodeExecution, agent_session.node_execution_id)
    if execution is None:
        execution = (
            await session.execute(
                select(NodeExecution)
                .where(
                    NodeExecution.session_id == agent_session.id,
                    NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
                )
                .order_by(NodeExecution.created_at.desc(), NodeExecution.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if execution is None or execution.status not in ATTEMPT_ACTIVE_STATUSES:
        return ActiveWorkflowNodeInfo(in_workflow_run=False)

    run = await session.get(ExecutionRun, execution.run_id)
    if run is None:
        return ActiveWorkflowNodeInfo(in_workflow_run=False)
    version_id: uuid.UUID = execution.plan_version_id or run.version_id
    version = await session.get(WorkflowVersion, version_id)
    if version is None:
        return ActiveWorkflowNodeInfo(
            in_workflow_run=True,
            node_execution_id=execution.id,
        )

    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node(execution.node_key)
    outcomes = definition.allowed_agent_outcomes(execution.node_key)
    output_schema = node.output_schema if isinstance(node, AgentNode) else None
    node_instructions = node.instructions if isinstance(node, AgentNode) else None
    graph_context = GraphNodeContext(
        node_key=execution.node_key,
        allowed_outcomes=outcomes,
        output_schema=output_schema,
        node_instructions=node_instructions,
        git_branch=execution.git_branch,
    )
    return ActiveWorkflowNodeInfo(
        in_workflow_run=True,
        node_execution_id=execution.id,
        graph_context=graph_context,
        allowed_outcomes=outcomes,
        output_schema=output_schema,
    )


class WorkflowToolProvider:
    """Регистрация тулзов движка workflow (`workflow_plan`, динамический графовый `handoff`)."""

    name = "workflow"

    def specs(self) -> Sequence[ToolSpec]:
        return (WORKFLOW_PLAN_SPEC,)

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        builder.register(WorkflowPlanTool())
        if ctx.in_workflow_run:
            # В прогоне `handoff` маршрутизирует по рёбрам плана с динамической схемой,
            # а приёмка идёт через безмодельный узел `human_approval`.
            builder.register(
                WorkflowHandoffTool(
                    allowed_outcomes=ctx.allowed_outcomes,
                    output_schema=ctx.output_schema,
                )
            )
            builder.exclude(OFFICE_TOOL_REQUEST_ACCEPTANCE)
