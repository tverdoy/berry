"""Провайдер тулзов и доменных хуков слоя офиса для `app.bootstrap` (v2, D1, D7)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import ASSISTANT_MODE_PAIR, AgentSession
from app.core.logging import get_logger
from app.office.approvals import (
    cancel_pending_approvals,
    create_approval,
    expire_approval,
)
from app.office.artifacts import MAX_TITLE_LENGTH, MAX_URL_LENGTH, create_artifact
from app.office.context import turn_system_prompt
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ARTIFACT_PULL_REQUEST,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_APPROVAL_REQUESTED,
    TASK_AWAITING_ACCEPTANCE,
    TASK_DONE,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
    RoleContext,
)
from app.office.models import Approval, Artifact, Question, Task, TaskStep
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.profiles import resolve_profile
from app.office.prompts import GraphNodeContext
from app.office.questions import (
    cancel_pending_questions,
    create_question,
    expire_question,
)
from app.office.roles import ROLE_COORDINATOR, pair_mode_role_context
from app.office.tasks import change_task_status
from app.office.tools.artifacts import ArtifactCreateTool, ArtifactListTool
from app.office.tools.ask_human import AskHumanTool
from app.office.tools.open_surface import OpenSurfaceTool
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.office.tools.specs import OFFICE_TOOL_SPECS
from app.office.tools.tasks import HandoffTool, TaskCommentTool, TaskCreateTool
from app.tools.contracts import (
    ApprovalDecisionInfo,
    QuestionDecisionInfo,
    ResolvedTurnContext,
    ToolRegistryBuilder,
    ToolSpec,
    TurnBootstrapContext,
)
from app.tools.executor import collect_project_secrets
from app.tools.sandbox.git import task_branch

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ActiveWorkflowNodeInfo:
    """Данные активного узла DAG для сборки промпта и динамического `handoff`."""

    in_workflow_run: bool = False
    node_execution_id: uuid.UUID | None = None
    graph_context: GraphNodeContext | None = None
    allowed_outcomes: tuple[str, ...] = ()
    output_schema: dict[str, Any] | None = None


WorkflowContextResolverFn = Callable[
    [AsyncSession, AgentSession], Awaitable[ActiveWorkflowNodeInfo]
]
TurnWaitingHumanHook = Callable[[AsyncSession, uuid.UUID, str], Awaitable[None]]
TurnResumedHook = Callable[[AsyncSession, uuid.UUID], Awaitable[None]]


async def resolve_session_role(
    session: AsyncSession, agent_session: AgentSession
) -> RoleContext | None:
    """Разрешает профиль агента из БД (или `Coordinator` / `Direct Pair Mode`)."""

    if agent_session.role_key is None:
        if agent_session.assistant_mode == ASSISTANT_MODE_PAIR:
            return pair_mode_role_context()
        profile = await resolve_profile(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
            role_key=ROLE_COORDINATOR,
        )
        return profile.to_context() if profile is not None else None
    profile = await resolve_profile(
        session,
        workspace_id=agent_session.workspace_id,
        project_id=agent_session.project_id,
        role_key=agent_session.role_key,
    )
    if profile is None:
        log.warning("wiring.role_unknown", role_key=agent_session.role_key)
        return None
    return profile.to_context()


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
    """Реализация `ApprovalBackend` поверх durable suspend/resume офиса (без polling)."""

    def __init__(
        self,
        *,
        on_waiting_human: TurnWaitingHumanHook | None = None,
        on_resumed: TurnResumedHook | None = None,
    ) -> None:
        self._on_waiting_human = on_waiting_human
        self._on_resumed = on_resumed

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
        agent_session = await session.get(AgentSession, session_id)
        task_id = agent_session.task_id if agent_session is not None else None
        step_id = agent_session.step_id if agent_session is not None else None
        node_execution_id = agent_session.node_execution_id if agent_session is not None else None
        execution_run_id = await _lookup_execution_run_id(session, node_execution_id)

        approval = await create_approval(
            session,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments=arguments,
            task_id=task_id,
            step_id=step_id,
            execution_run_id=execution_run_id,
            node_execution_id=node_execution_id,
            deadline=deadline,
        )
        if agent_session is not None and get_recipient_resolver() is not None:
            await create_notifications(
                session,
                workspace_id=workspace_id,
                project_id=agent_session.project_id,
                kind=NOTIFICATION_APPROVAL_REQUESTED,
                task_id=task_id,
                approval_id=approval.id,
            )
        return approval.id

    async def create_acceptance_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        summary: str,
        deadline: datetime | None,
    ) -> uuid.UUID:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None or agent_session.task_id is None:
            raise ValueError("Приёмка требует задачу в контексте сессии")
        task = await session.get(Task, agent_session.task_id)
        if task is None:
            raise ValueError("Задача для приёмки не найдена")
        node_execution_id = agent_session.node_execution_id
        execution_run_id = await _lookup_execution_run_id(session, node_execution_id)

        approval = await create_approval(
            session,
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id=turn_id,
            kind=APPROVAL_KIND_TASK_ACCEPTANCE,
            task_id=task.id,
            step_id=agent_session.step_id,
            execution_run_id=execution_run_id,
            node_execution_id=node_execution_id,
            summary=summary,
            deadline=deadline,
        )
        if task.status not in TASK_FINAL_STATUSES:
            await change_task_status(
                session,
                workspace_id=workspace_id,
                task=task,
                new_status=TASK_AWAITING_ACCEPTANCE,
            )
        if get_recipient_resolver() is not None:
            await create_notifications(
                session,
                workspace_id=workspace_id,
                project_id=task.project_id,
                kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
                task_id=task.id,
                approval_id=approval.id,
            )
        return approval.id

    async def create_question(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        question: str,
        context: str | None,
        deadline: datetime | None,
    ) -> uuid.UUID:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None or agent_session.task_id is None:
            raise ValueError("Вопрос человеку требует задачу в контексте сессии")
        task = await session.get(Task, agent_session.task_id)
        if task is None:
            raise ValueError("Задача для вопроса не найдена")
        step = await session.get(TaskStep, agent_session.step_id) if agent_session.step_id else None
        record = await create_question(
            session,
            workspace_id=workspace_id,
            task=task,
            step=step,
            node_execution_id=agent_session.node_execution_id,
            session_id=session_id,
            turn_id=turn_id,
            question=question,
            context=context,
            deadline=deadline,
        )
        return record.id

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

    async def get_question(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
    ) -> QuestionDecisionInfo | None:
        question = (
            await session.execute(
                select(Question)
                .where(Question.turn_id == turn_id)
                .order_by(Question.asked_at.desc(), Question.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if question is None:
            return None
        return QuestionDecisionInfo(
            id=question.id,
            status=question.status,
            answer=question.answer,
            answered_by=question.answered_by,
            expires_at=question.expires_at,
        )

    async def expire_question(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        question_id: uuid.UUID,
    ) -> QuestionDecisionInfo | None:
        question = await session.get(Question, question_id)
        if question is None:
            return None
        _ = workspace_id
        updated = await expire_question(session, question=question)
        return QuestionDecisionInfo(
            id=updated.id,
            status=updated.status,
            answer=updated.answer,
            answered_by=updated.answered_by,
            expires_at=updated.expires_at,
        )

    async def finalize_acceptance_decision(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        approval_id: uuid.UUID,
    ) -> dict[str, Any]:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return {
                "approval_id": str(approval_id),
                "status": APPROVAL_DENIED,
                "task_status": TASK_IN_PROGRESS,
                "comment": "",
            }
        task = await session.get(Task, approval.task_id) if approval.task_id else None
        task_status = task.status if task is not None else TASK_IN_PROGRESS
        if approval.status == APPROVAL_APPROVED:
            if task is not None and task.status not in TASK_FINAL_STATUSES:
                await change_task_status(
                    session,
                    workspace_id=workspace_id,
                    task=task,
                    new_status=TASK_DONE,
                )
                task_status = task.status
        elif approval.status == APPROVAL_DENIED:
            if task is not None and task.status == TASK_AWAITING_ACCEPTANCE:
                await change_task_status(
                    session,
                    workspace_id=workspace_id,
                    task=task,
                    new_status=TASK_IN_PROGRESS,
                )
                task_status = task.status
        return {
            "approval_id": str(approval.id),
            "status": approval.status,
            "task_status": task_status,
            "comment": approval.comment or "",
        }

    async def on_turn_waiting_human(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
        wait_kind: str,
    ) -> None:
        if self._on_waiting_human is not None:
            await self._on_waiting_human(session, turn_id, wait_kind)

    async def on_turn_resumed(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
    ) -> None:
        if self._on_resumed is not None:
            await self._on_resumed(session, turn_id)

    async def cancel_pending_approvals(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        turn_id: uuid.UUID,
    ) -> int:
        count = await cancel_pending_approvals(
            session,
            workspace_id=workspace_id,
            turn_id=turn_id,
        )
        count += await cancel_pending_questions(
            session,
            turn_id=turn_id,
        )
        return count


class OfficeTaskGitHook:
    """`TaskGitHook`: ветки узлов/задач/`Direct Pair Mode`, коммиты и идемпотентные PR."""

    async def resolve_task_branch(
        self, session: AsyncSession, *, session_id: uuid.UUID
    ) -> str | None:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None:
            return None
        # В параллельной ветке DAG ветка задаётся на `node_executions.git_branch`.
        if agent_session.node_execution_id is not None:
            node_branch = (
                await session.execute(
                    text("SELECT git_branch FROM node_executions WHERE id = :exec_id"),
                    {"exec_id": agent_session.node_execution_id},
                )
            ).scalar_one_or_none()
            if isinstance(node_branch, str) and node_branch.strip():
                return node_branch.strip()
        if agent_session.task_id is None:
            if agent_session.assistant_mode == ASSISTANT_MODE_PAIR:
                return f"berry/session-{agent_session.id}"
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
        if agent_session is None:
            return
        if agent_session.node_execution_id is not None:
            await session.execute(
                text(
                    "UPDATE node_executions "
                    "SET git_branch = COALESCE(git_branch, :branch), head_commit_sha = :sha "
                    "WHERE id = :exec_id"
                ),
                {
                    "branch": branch,
                    "sha": commit_sha,
                    "exec_id": agent_session.node_execution_id,
                },
            )
        if agent_session.task_id is None:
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
        if agent_session is None or agent_session.task_id is None:
            return
        task = await session.get(Task, agent_session.task_id)
        if task is None:
            return
        step = await session.get(TaskStep, agent_session.step_id) if agent_session.step_id else None
        title = (row.title or "").strip()
        if not title:
            title = f"Pull request #{row.number}" if row.number is not None else "Pull request"
        number = f"#{row.number}" if row.number is not None else ""
        location = (
            f"Pull request {number} в {row.repository}: {row.head_branch} -> {row.base_branch}"
        )
        metadata = {
            "provider": row.provider,
            "repository": row.repository,
            "number": row.number,
            "head_branch": row.head_branch,
            "base_branch": row.base_branch,
        }
        # Идемпотентное обновление существующего PR-артефакта при повторной публикации.
        existing = await _find_existing_pr_artifact(
            session,
            task_id=task.id,
            provider=row.provider,
            repository=row.repository,
            number=row.number,
        )
        if existing is not None:
            existing.title = title[:MAX_TITLE_LENGTH]
            existing.content = None if row.url else location
            existing.url = row.url[:MAX_URL_LENGTH] if row.url else None
            existing.metadata_ = metadata
            existing.updated_at = datetime.now(UTC)
            await session.flush()
            return
        await create_artifact(
            session,
            workspace_id=task.workspace_id,
            task=task,
            step=step,
            node_execution_id=agent_session.node_execution_id,
            kind=ARTIFACT_PULL_REQUEST,
            title=title[:MAX_TITLE_LENGTH],
            content=None if row.url else location,
            url=row.url[:MAX_URL_LENGTH] if row.url else None,
            metadata=metadata,
        )


class OfficeTurnContextResolver:
    """Резолвер профиля, системного промпта и контекста активного узла DAG (v2, D1, D7)."""

    def __init__(self, *, workflow_resolver: WorkflowContextResolverFn | None = None) -> None:
        self._workflow_resolver = workflow_resolver

    async def resolve(
        self, session: AsyncSession, *, agent_session: AgentSession
    ) -> ResolvedTurnContext:
        role = await resolve_session_role(session, agent_session)
        wf_info = ActiveWorkflowNodeInfo()
        if self._workflow_resolver is not None:
            wf_info = await self._workflow_resolver(session, agent_session)
        secrets = await collect_project_secrets(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
        )
        system_prompt = await turn_system_prompt(
            session,
            agent_session=agent_session,
            graph_context=wf_info.graph_context,
            available_tools=sorted(role.tool_names) if role is not None else (),
            secrets=secrets,
        )
        return ResolvedTurnContext(
            role=role,
            system_prompt=system_prompt,
            in_workflow_run=wf_info.in_workflow_run,
            node_execution_id=wf_info.node_execution_id or agent_session.node_execution_id,
            allowed_outcomes=wf_info.allowed_outcomes,
            output_schema=wf_info.output_schema,
        )


async def _lookup_execution_run_id(
    session: AsyncSession, node_execution_id: uuid.UUID | None
) -> uuid.UUID | None:
    if node_execution_id is None:
        return None
    raw = (
        await session.execute(
            text("SELECT run_id FROM node_executions WHERE id = :exec_id"),
            {"exec_id": node_execution_id},
        )
    ).scalar_one_or_none()
    return uuid.UUID(str(raw)) if raw is not None else None


async def _find_existing_pr_artifact(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    provider: Any,
    repository: Any,
    number: Any,
) -> Artifact | None:
    if number is None:
        return None
    artifacts = list(
        (
            await session.execute(
                select(Artifact).where(
                    Artifact.task_id == task_id,
                    Artifact.kind == ARTIFACT_PULL_REQUEST,
                )
            )
        )
        .scalars()
        .all()
    )
    for item in artifacts:
        meta = item.metadata_ or {}
        if (
            meta.get("provider") == provider
            and meta.get("repository") == repository
            and meta.get("number") == number
        ):
            return item
    return None
