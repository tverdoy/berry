"""Провайдер тулзов и доменных хуков слоя офиса для `app.bootstrap` (v2, D7)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.core.logging import get_logger
from app.office.approvals import (
    cancel_pending_approvals,
    create_approval,
    expire_approval,
    wait_for_decision,
)
from app.office.artifacts import MAX_TITLE_LENGTH, MAX_URL_LENGTH, create_artifact
from app.office.contracts import ARTIFACT_PULL_REQUEST, RoleContext
from app.office.models import Approval, Task, TaskStep
from app.office.roles import ROLE_CEO, get_role
from app.office.runner import turn_system_prompt
from app.office.tools.artifacts import ArtifactCreateTool, ArtifactListTool
from app.office.tools.ask_human import AskHumanTool
from app.office.tools.open_surface import OpenSurfaceTool
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.office.tools.specs import OFFICE_TOOL_SPECS
from app.office.tools.tasks import HandoffTool, TaskCommentTool, TaskCreateTool
from app.tools.contracts import (
    ApprovalDecisionInfo,
    ResolvedTurnContext,
    ToolRegistryBuilder,
    ToolSpec,
    TurnBootstrapContext,
)
from app.tools.sandbox.git import task_branch

log = get_logger(__name__)


def resolve_session_role(agent_session: AgentSession) -> RoleContext | None:
    """Контекст роли сессии хода: основная сессия получает роль `ceo`."""

    if agent_session.role_key is None:
        assistant = get_role(ROLE_CEO)
        return assistant.to_context() if assistant is not None else None
    definition = get_role(agent_session.role_key)
    if definition is None:
        log.warning("wiring.role_unknown", role_key=agent_session.role_key)
        return None
    return definition.to_context()


class OfficeToolProvider:
    """Регистрация 8 оркестрационных тулзов офиса через протокол `ToolProvider`."""

    name = "office"

    def specs(self) -> Sequence[ToolSpec]:
        return OFFICE_TOOL_SPECS

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        _ = ctx
        for tool in (
            TaskCreateTool(),
            TaskCommentTool(),
            HandoffTool(),
            AskHumanTool(),
            RequestAcceptanceTool(),
            ArtifactCreateTool(),
            ArtifactListTool(),
            OpenSurfaceTool(),
        ):
            builder.register(tool)


class OfficeApprovalBackend:
    """Реализация `ApprovalBackend` поверх сервиса подтверждений офиса."""

    async def create_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        tool_call_id: uuid.UUID,
        tool_name: str,
        arguments: dict[str, Any],
        deadline: datetime | None,
    ) -> uuid.UUID:
        approval = await create_approval(
            session,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments=arguments,
            deadline=deadline,
        )
        return approval.id

    async def get_approval(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
    ) -> ApprovalDecisionInfo | None:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return None
        return ApprovalDecisionInfo(
            id=approval.id,
            status=approval.status,
            comment=approval.comment,
            expires_at=approval.expires_at,
        )

    async def expire_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        approval_id: uuid.UUID,
    ) -> ApprovalDecisionInfo | None:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return None
        updated = await expire_approval(session, workspace_id=workspace_id, approval=approval)
        return ApprovalDecisionInfo(
            id=updated.id,
            status=updated.status,
            comment=updated.comment,
            expires_at=updated.expires_at,
        )

    async def wait_for_decision(
        self,
        *,
        approval_id: uuid.UUID,
        turn_id: uuid.UUID,
        workspace_id: uuid.UUID,
        poll_seconds: float,
    ) -> ApprovalDecisionInfo:
        decision = await wait_for_decision(
            approval_id=approval_id,
            turn_id=turn_id,
            workspace_id=workspace_id,
            poll_seconds=poll_seconds,
        )
        return ApprovalDecisionInfo(
            id=decision.id,
            status=decision.status,
            comment=decision.comment,
        )

    async def cancel_pending_approvals(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        turn_id: uuid.UUID,
    ) -> int:
        return await cancel_pending_approvals(
            session,
            workspace_id=workspace_id,
            turn_id=turn_id,
        )


class OfficeTaskGitHook:
    """Реализация `TaskGitHook`: связывает ветки/коммиты/PR с задачами и артефактами офиса."""

    async def resolve_task_branch(
        self, session: AsyncSession, *, session_id: uuid.UUID
    ) -> str | None:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None or agent_session.task_id is None:
            return None
        task = await session.get(Task, agent_session.task_id)
        if task is None:
            return task_branch(agent_session.task_id)
        if not task.git_branch:
            task.git_branch = task_branch(task.id)
            await session.flush()
        return task.git_branch

    async def update_task_head_commit(
        self,
        session: AsyncSession,
        *,
        session_id: uuid.UUID,
        branch: str,
        commit_sha: str,
    ) -> None:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None or agent_session.task_id is None:
            return
        task = await session.get(Task, agent_session.task_id)
        if task is None:
            return
        task.git_branch = branch
        task.head_commit_sha = commit_sha

    async def on_pull_request_recorded(self, session: AsyncSession, *, row: Any) -> None:
        if row.session_id is None:
            return
        agent_session = await session.get(AgentSession, row.session_id)
        if agent_session is None or agent_session.task_id is None or agent_session.step_id is None:
            return
        task = await session.get(Task, agent_session.task_id)
        step = await session.get(TaskStep, agent_session.step_id)
        if task is None or step is None:
            return
        title = (row.title or "").strip()
        if not title:
            title = f"Pull request #{row.number}" if row.number is not None else "Pull request"
        number = f"#{row.number}" if row.number is not None else ""
        location = (
            f"Pull request {number} в {row.repository}: {row.head_branch} -> {row.base_branch}"
        )
        await create_artifact(
            session,
            workspace_id=task.workspace_id,
            task=task,
            step=step,
            kind=ARTIFACT_PULL_REQUEST,
            title=title[:MAX_TITLE_LENGTH],
            content=None if row.url else location,
            url=row.url[:MAX_URL_LENGTH] if row.url else None,
            metadata={
                "provider": row.provider,
                "repository": row.repository,
                "number": row.number,
                "head_branch": row.head_branch,
                "base_branch": row.base_branch,
            },
        )


WorkflowCheckFn = Callable[[AsyncSession, uuid.UUID | None], Awaitable[bool]]


class OfficeTurnContextResolver:
    """Резолвер роли, системного промпта и состояния прогона хода (v2, D7)."""

    def __init__(self, *, workflow_check: WorkflowCheckFn | None = None) -> None:
        self._workflow_check = workflow_check

    async def resolve(
        self, session: AsyncSession, *, agent_session: AgentSession
    ) -> ResolvedTurnContext:
        role = resolve_session_role(agent_session)
        system_prompt = await turn_system_prompt(session, agent_session=agent_session)
        in_workflow_run = False
        if self._workflow_check is not None:
            in_workflow_run = await self._workflow_check(session, agent_session.step_id)
        return ResolvedTurnContext(
            role=role,
            system_prompt=system_prompt,
            in_workflow_run=in_workflow_run,
        )
