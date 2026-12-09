"""Policy-слой RBAC: единственное место проверки прав на workspace, project и суперадмина.

Обработчики не проверяют роли напрямую. Отказ в доступе публикуется событием
`identity.access_denied`, а запрос к чужому workspace или недоступному `restricted`-проекту
не раскрывает их существование (404).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import Actor, bind_workspace
from app.core.errors import NotFoundError, PermissionDeniedError
from app.identity.audit import publish_audit
from app.identity.events import ACCESS_DENIED
from app.identity.models import Membership, Project, ProjectMember
from app.identity.roles import Role


class Action(StrEnum):
    WORKSPACE_READ = "workspace.read"
    WORKSPACE_CREATE = "workspace.create"
    WORKSPACE_UPDATE = "workspace.update"
    WORKSPACE_DELETE = "workspace.delete"
    MEMBER_READ = "member.read"
    MEMBER_INVITE = "member.invite"
    MEMBER_UPDATE_ROLE = "member.update_role"
    MEMBER_REMOVE = "member.remove"
    SESSION_READ = "session.read"
    SESSION_REVOKE = "session.revoke"
    PROJECT_READ = "project.read"
    PROJECT_CREATE = "project.create"
    PROJECT_UPDATE = "project.update"
    PROJECT_DELETE = "project.delete"
    PROJECT_MEMBER_MANAGE = "project_member.manage"
    TASK_CREATE = "task.create"
    EVENTS_READ = "events.read"
    PROVIDER_READ = "provider.read"
    PROVIDER_MANAGE = "provider.manage"
    AGENT_SESSION_READ = "agent_session.read"
    AGENT_SESSION_WRITE = "agent_session.write"
    TOOL_READ = "tool.read"
    TOOL_MANAGE = "tool.manage"
    APPROVAL_READ = "approval.read"
    APPROVAL_DECIDE = "approval.decide"
    APPROVAL_DECIDE_TOOL = "approval.decide_tool"
    APPROVAL_DECIDE_PLAN = "approval.decide_plan"
    APPROVAL_DECIDE_ACCEPTANCE = "approval.decide_acceptance"
    REPOSITORY_READ = "repository.read"
    REPOSITORY_MANAGE = "repository.manage"
    MCP_READ = "mcp.read"
    MCP_MANAGE = "mcp.manage"
    ENVIRONMENT_READ = "environment.read"
    ENVIRONMENT_MANAGE = "environment.manage"
    TASK_READ = "task.read"
    TASK_WRITE = "task.write"
    QUESTION_READ = "question.read"
    QUESTION_ANSWER = "question.answer"
    ROLE_READ = "role.read"
    ROLE_MANAGE = "role.manage"
    ARTIFACT_READ = "artifact.read"
    ARTIFACT_WRITE = "artifact.write"
    NOTIFICATION_READ = "notification.read"
    NOTIFICATION_WRITE = "notification.write"
    WORKFLOW_READ = "workflow.read"
    WORKFLOW_WRITE = "workflow.write"
    WORKFLOW_BUDGET_UNCAP = "workflow.budget_uncap"
    COO_READ = "coo.read"
    COO_RUN = "coo.run"
    IMP_READ = "imp.read"
    IMP_TRIAGE = "imp.triage"
    SURFACE_READ = "surface.read"
    DIAGNOSTICS_READ = "diagnostics.read"
    ADMIN_USER_MANAGE = "admin.user_manage"


_ALL_ROLES = frozenset(Role)
_MANAGERS = frozenset({Role.OWNER, Role.ADMIN})
_WRITERS = frozenset({Role.OWNER, Role.ADMIN, Role.MEMBER})

# Таблица прав: действие -> роли, которым оно разрешено по умолчанию.
# Исключение: `APPROVAL_DECIDE_ACCEPTANCE` дополнительно разрешает `member`, если у проекта
# явно включён флаг `projects.allow_member_acceptance = true`.
ROLE_PERMISSIONS: dict[Action, frozenset[Role]] = {
    Action.WORKSPACE_READ: _ALL_ROLES,
    Action.WORKSPACE_CREATE: _ALL_ROLES,
    Action.WORKSPACE_UPDATE: _MANAGERS,
    Action.WORKSPACE_DELETE: frozenset({Role.OWNER}),
    Action.MEMBER_READ: _ALL_ROLES,
    Action.MEMBER_INVITE: _MANAGERS,
    Action.MEMBER_UPDATE_ROLE: _MANAGERS,
    Action.MEMBER_REMOVE: _MANAGERS,
    Action.SESSION_READ: _MANAGERS,
    Action.SESSION_REVOKE: _MANAGERS,
    Action.PROJECT_READ: _ALL_ROLES,
    Action.PROJECT_CREATE: _MANAGERS,
    Action.PROJECT_UPDATE: _MANAGERS,
    Action.PROJECT_DELETE: _MANAGERS,
    Action.PROJECT_MEMBER_MANAGE: _MANAGERS,
    Action.TASK_CREATE: _WRITERS,
    Action.EVENTS_READ: _ALL_ROLES,
    Action.PROVIDER_READ: _ALL_ROLES,
    Action.PROVIDER_MANAGE: _MANAGERS,
    Action.AGENT_SESSION_READ: _ALL_ROLES,
    Action.AGENT_SESSION_WRITE: _WRITERS,
    Action.TOOL_READ: _ALL_ROLES,
    Action.TOOL_MANAGE: _MANAGERS,
    Action.APPROVAL_READ: _ALL_ROLES,
    Action.APPROVAL_DECIDE: _MANAGERS,
    Action.APPROVAL_DECIDE_TOOL: _MANAGERS,
    Action.APPROVAL_DECIDE_PLAN: _MANAGERS,
    Action.APPROVAL_DECIDE_ACCEPTANCE: _MANAGERS,
    Action.REPOSITORY_READ: _ALL_ROLES,
    Action.REPOSITORY_MANAGE: _MANAGERS,
    Action.MCP_READ: _ALL_ROLES,
    Action.MCP_MANAGE: _MANAGERS,
    Action.ENVIRONMENT_READ: _ALL_ROLES,
    Action.ENVIRONMENT_MANAGE: _MANAGERS,
    Action.TASK_READ: _ALL_ROLES,
    Action.TASK_WRITE: _WRITERS,
    Action.QUESTION_READ: _ALL_ROLES,
    Action.QUESTION_ANSWER: _WRITERS,
    Action.ROLE_READ: _ALL_ROLES,
    Action.ROLE_MANAGE: _MANAGERS,
    Action.ARTIFACT_READ: _ALL_ROLES,
    Action.ARTIFACT_WRITE: _WRITERS,
    Action.NOTIFICATION_READ: _ALL_ROLES,
    Action.NOTIFICATION_WRITE: _ALL_ROLES,
    Action.WORKFLOW_READ: _ALL_ROLES,
    Action.WORKFLOW_WRITE: _WRITERS,
    Action.WORKFLOW_BUDGET_UNCAP: _MANAGERS,
    Action.COO_READ: _ALL_ROLES,
    Action.COO_RUN: _MANAGERS,
    Action.IMP_READ: _ALL_ROLES,
    Action.IMP_TRIAGE: _MANAGERS,
    Action.SURFACE_READ: _ALL_ROLES,
    # Системные действия суперадмина: через обычную роль workspace не выдаются.
    Action.DIAGNOSTICS_READ: frozenset(),
    Action.ADMIN_USER_MANAGE: frozenset(),
}

# Область прав personal access token, требуемая для действия.
ACTION_SCOPES: dict[Action, str] = {
    Action.WORKSPACE_READ: "workspaces:read",
    Action.WORKSPACE_CREATE: "workspaces:write",
    Action.WORKSPACE_UPDATE: "workspaces:write",
    Action.WORKSPACE_DELETE: "workspaces:write",
    Action.MEMBER_READ: "members:read",
    Action.MEMBER_INVITE: "members:write",
    Action.MEMBER_UPDATE_ROLE: "members:write",
    Action.MEMBER_REMOVE: "members:write",
    Action.SESSION_READ: "sessions:read",
    Action.SESSION_REVOKE: "sessions:write",
    Action.PROJECT_READ: "projects:read",
    Action.PROJECT_CREATE: "projects:write",
    Action.PROJECT_UPDATE: "projects:write",
    Action.PROJECT_DELETE: "projects:write",
    Action.PROJECT_MEMBER_MANAGE: "projects:write",
    Action.TASK_CREATE: "tasks:write",
    Action.EVENTS_READ: "events:read",
    Action.PROVIDER_READ: "providers:read",
    Action.PROVIDER_MANAGE: "providers:write",
    Action.AGENT_SESSION_READ: "agent_sessions:read",
    Action.AGENT_SESSION_WRITE: "agent_sessions:write",
    Action.TOOL_READ: "tools:read",
    Action.TOOL_MANAGE: "tools:write",
    Action.APPROVAL_READ: "approvals:read",
    Action.APPROVAL_DECIDE: "approvals:write",
    Action.APPROVAL_DECIDE_TOOL: "approvals:write",
    Action.APPROVAL_DECIDE_PLAN: "approvals:write",
    Action.APPROVAL_DECIDE_ACCEPTANCE: "approvals:write",
    Action.REPOSITORY_READ: "repositories:read",
    Action.REPOSITORY_MANAGE: "repositories:write",
    Action.MCP_READ: "mcp:read",
    Action.MCP_MANAGE: "mcp:write",
    Action.ENVIRONMENT_READ: "environments:read",
    Action.ENVIRONMENT_MANAGE: "environments:write",
    Action.TASK_READ: "tasks:read",
    Action.TASK_WRITE: "tasks:write",
    Action.QUESTION_READ: "questions:read",
    Action.QUESTION_ANSWER: "questions:write",
    Action.ROLE_READ: "roles:read",
    Action.ROLE_MANAGE: "roles:write",
    Action.ARTIFACT_READ: "artifacts:read",
    Action.ARTIFACT_WRITE: "artifacts:write",
    Action.NOTIFICATION_READ: "notifications:read",
    Action.NOTIFICATION_WRITE: "notifications:write",
    Action.WORKFLOW_READ: "workflows:read",
    Action.WORKFLOW_WRITE: "workflows:write",
    Action.WORKFLOW_BUDGET_UNCAP: "workflows:write",
    Action.COO_READ: "coo:read",
    Action.COO_RUN: "coo:write",
    Action.IMP_READ: "imp:read",
    Action.IMP_TRIAGE: "imp:write",
    Action.SURFACE_READ: "surfaces:read",
    Action.DIAGNOSTICS_READ: "diagnostics:read",
    Action.ADMIN_USER_MANAGE: "admin:write",
}

TOKEN_SCOPES: frozenset[str] = frozenset(ACTION_SCOPES.values())


@dataclass(frozen=True, slots=True)
class ActorContext:
    """Аутентифицированный субъект запроса."""

    user_id: uuid.UUID
    username: str
    session_id: uuid.UUID | None = None
    csrf_token: str | None = None
    token_scopes: frozenset[str] | None = None
    token_id: uuid.UUID | None = None
    is_superadmin: bool = False

    @property
    def is_token(self) -> bool:
        return self.token_scopes is not None

    def as_actor(self) -> Actor:
        return Actor(type="user", id=str(self.user_id))


@dataclass(frozen=True, slots=True)
class Authorization:
    membership: Membership
    project: Project | None = None

    @property
    def role(self) -> Role:
        return Role(self.membership.role)


def role_allows(role: Role, action: Action) -> bool:
    return role in ROLE_PERMISSIONS[action]


def scope_allows(scopes: frozenset[str] | None, action: Action) -> bool:
    if scopes is None:
        return True
    return ACTION_SCOPES[action] in scopes


async def get_membership(
    session: AsyncSession, *, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Membership | None:
    result = await session.execute(
        select(Membership).where(
            Membership.workspace_id == workspace_id, Membership.user_id == user_id
        )
    )
    return result.scalar_one_or_none()


async def get_project_for_actor(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> Project | None:
    """Возвращает проект, если он доступен участнику workspace."""

    project = (
        await session.execute(
            select(Project).where(Project.id == project_id, Project.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if project is None:
        return None
    if project.visibility == "workspace" or role in _MANAGERS:
        return project
    grant = (
        await session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id, ProjectMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    return project if grant is not None else None


async def _deny(
    *,
    actor: ActorContext,
    action: Action,
    resource_type: str,
    resource_id: uuid.UUID | None,
    reason: str,
    workspace_id: uuid.UUID | None = None,
    role: Role | None = None,
    error: Exception,
) -> NoReturn:
    await publish_audit(
        event_type=ACCESS_DENIED,
        payload={
            "action": action.value,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "reason": reason,
            "role": role.value if role is not None else None,
        },
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    raise error


async def authorize_token_scope(
    actor: ActorContext,
    action: Action,
    *,
    resource_type: str = "global",
    resource_id: uuid.UUID | None = None,
) -> None:
    """Проверяет область PAT для маршрутов вне конкретного workspace (с аудитом отказа)."""

    if not scope_allows(actor.token_scopes, action):
        await _deny(
            actor=actor,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            reason="missing_token_scope",
            error=PermissionDeniedError("Токен не покрывает область прав действия"),
        )


async def authorize_superadmin(
    actor: ActorContext,
    action: Action,
    *,
    resource_type: str = "system",
    resource_id: uuid.UUID | None = None,
) -> None:
    """Проверяет статус суперадминистратора установки и область PAT (с аудитом отказа)."""

    if not actor.is_superadmin:
        await _deny(
            actor=actor,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            reason="not_superadmin",
            error=PermissionDeniedError("Действие доступно только суперадминистратору установки"),
        )
    if not scope_allows(actor.token_scopes, action):
        await _deny(
            actor=actor,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            reason="missing_token_scope",
            error=PermissionDeniedError("Токен не покрывает область прав действия"),
        )


async def authorize(
    session: AsyncSession,
    actor: ActorContext,
    action: Action,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> Authorization:
    """Проверяет право на действие в workspace (и проекте).

    Отсутствие членства скрывает существование workspace: возвращается 404.
    Недостаточная роль или область прав токена — 403. Любой отказ публикуется событием.
    """

    membership = await get_membership(session, workspace_id=workspace_id, user_id=actor.user_id)
    if membership is None:
        await _deny(
            actor=actor,
            action=action,
            resource_type="workspace",
            resource_id=workspace_id,
            reason="not_a_member",
            error=NotFoundError("Workspace не найден"),
        )

    bind_workspace(workspace_id)
    role = Role(membership.role)
    project: Project | None = None
    if project_id is not None:
        project = await get_project_for_actor(
            session,
            project_id=project_id,
            workspace_id=workspace_id,
            user_id=actor.user_id,
            role=role,
        )
        if project is None:
            await _deny(
                actor=actor,
                action=action,
                resource_type="project",
                resource_id=project_id,
                reason="project_not_accessible",
                workspace_id=workspace_id,
                role=role,
                error=NotFoundError("Проект не найден"),
            )

    allowed = role_allows(role, action)
    if (
        not allowed
        and action == Action.APPROVAL_DECIDE_ACCEPTANCE
        and role == Role.MEMBER
        and project is not None
        and project.allow_member_acceptance
    ):
        allowed = True

    if not allowed:
        await _deny(
            actor=actor,
            action=action,
            resource_type="project" if project_id is not None else "workspace",
            resource_id=project_id if project_id is not None else workspace_id,
            reason="insufficient_role",
            workspace_id=workspace_id,
            role=role,
            error=PermissionDeniedError("Недостаточно прав для действия"),
        )

    if not scope_allows(actor.token_scopes, action):
        await _deny(
            actor=actor,
            action=action,
            resource_type="project" if project_id is not None else "workspace",
            resource_id=project_id if project_id is not None else workspace_id,
            reason="missing_token_scope",
            workspace_id=workspace_id,
            role=role,
            error=PermissionDeniedError("Токен не покрывает область прав действия"),
        )

    return Authorization(membership=membership, project=project)
