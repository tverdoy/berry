"""Unit-тесты policy-слоя: таблица прав RBAC и области прав токенов."""

from __future__ import annotations

import pytest
from app.identity.policy import (
    ACTION_SCOPES,
    ROLE_PERMISSIONS,
    TOKEN_SCOPES,
    Action,
    role_allows,
    scope_allows,
)
from app.identity.roles import Role

# Ожидаемая матрица прав по спецификации identity-access.
SPEC_MATRIX: dict[Action, set[Role]] = {
    Action.WORKSPACE_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.WORKSPACE_UPDATE: {Role.OWNER, Role.ADMIN},
    Action.WORKSPACE_DELETE: {Role.OWNER},
    Action.MEMBER_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.MEMBER_INVITE: {Role.OWNER, Role.ADMIN},
    Action.MEMBER_UPDATE_ROLE: {Role.OWNER, Role.ADMIN},
    Action.MEMBER_REMOVE: {Role.OWNER, Role.ADMIN},
    Action.SESSION_READ: {Role.OWNER, Role.ADMIN},
    Action.SESSION_REVOKE: {Role.OWNER, Role.ADMIN},
    Action.PROJECT_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.PROJECT_CREATE: {Role.OWNER, Role.ADMIN},
    Action.PROJECT_UPDATE: {Role.OWNER, Role.ADMIN},
    Action.PROJECT_DELETE: {Role.OWNER, Role.ADMIN},
    Action.TASK_CREATE: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    Action.EVENTS_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.PROVIDER_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.PROVIDER_MANAGE: {Role.OWNER, Role.ADMIN},
    Action.AGENT_SESSION_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.AGENT_SESSION_WRITE: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    # Phase 3 (D13): чтение — всем ролям, управление — owner и admin.
    Action.TOOL_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.TOOL_MANAGE: {Role.OWNER, Role.ADMIN},
    Action.APPROVAL_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.APPROVAL_DECIDE: {Role.OWNER, Role.ADMIN},
    Action.REPOSITORY_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.REPOSITORY_MANAGE: {Role.OWNER, Role.ADMIN},
    Action.MCP_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.MCP_MANAGE: {Role.OWNER, Role.ADMIN},
    # Phase 4 (D12): чтение — всем ролям, запись — owner, admin и member.
    Action.TASK_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.TASK_WRITE: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    Action.QUESTION_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.QUESTION_ANSWER: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    Action.ROLE_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.ARTIFACT_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.NOTIFICATION_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.NOTIFICATION_WRITE: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    # Phase 5 (D14): чтение — всем ролям, запись — owner, admin и member.
    Action.WORKFLOW_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.WORKFLOW_WRITE: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    # Phase 7 (D14): метрики и находки — всем ролям, запуск анализа — owner и admin,
    # триаж IMP — owner, admin и member.
    Action.COO_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.COO_RUN: {Role.OWNER, Role.ADMIN},
    Action.IMP_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
    Action.IMP_TRIAGE: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    # Phase 6: реестр поверхностей проекта читают все роли (D14).
    Action.SURFACE_READ: {Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VIEWER},
}

READ_ACTIONS = {
    Action.WORKSPACE_READ,
    Action.MEMBER_READ,
    Action.PROJECT_READ,
    Action.EVENTS_READ,
    Action.PROVIDER_READ,
    Action.AGENT_SESSION_READ,
    Action.TOOL_READ,
    Action.APPROVAL_READ,
    Action.REPOSITORY_READ,
    Action.MCP_READ,
    Action.TASK_READ,
    Action.QUESTION_READ,
    Action.ROLE_READ,
    Action.ARTIFACT_READ,
    Action.NOTIFICATION_READ,
    Action.WORKFLOW_READ,
    Action.COO_READ,
    Action.IMP_READ,
    Action.SURFACE_READ,
}

# Отметка своих уведомлений прочитанными — личное состояние участника, поэтому она
# доступна и viewer: прав на задачи и вопросы это не даёт (D10).
VIEWER_WRITE_ACTIONS = {Action.NOTIFICATION_WRITE}


ALL_ACTIONS: list[Action] = list(Action)


@pytest.mark.parametrize("action", ALL_ACTIONS)
def test_role_matrix_matches_spec(action: Action) -> None:
    expected = SPEC_MATRIX[action]
    for role in Role:
        assert role_allows(role, action) is (role in expected), (role, action)


def test_matrix_covers_every_action() -> None:
    assert set(ROLE_PERMISSIONS) == set(Action)
    assert set(SPEC_MATRIX) == set(Action)


def test_viewer_is_read_only() -> None:
    for action in Action:
        if action in READ_ACTIONS or action in VIEWER_WRITE_ACTIONS:
            assert role_allows(Role.VIEWER, action)
        else:
            assert not role_allows(Role.VIEWER, action)


def test_member_works_with_tasks_but_does_not_manage_members() -> None:
    assert role_allows(Role.MEMBER, Action.TASK_CREATE)
    assert not role_allows(Role.MEMBER, Action.MEMBER_INVITE)
    assert not role_allows(Role.MEMBER, Action.MEMBER_UPDATE_ROLE)
    assert not role_allows(Role.MEMBER, Action.MEMBER_REMOVE)
    assert not role_allows(Role.MEMBER, Action.PROJECT_CREATE)


def test_member_writes_agent_sessions_but_not_authentication_sessions() -> None:
    assert role_allows(Role.MEMBER, Action.AGENT_SESSION_WRITE)
    assert role_allows(Role.MEMBER, Action.AGENT_SESSION_READ)
    # Сессии аутентификации остаются в ведении owner и admin.
    assert not role_allows(Role.MEMBER, Action.SESSION_READ)
    assert not role_allows(Role.MEMBER, Action.SESSION_REVOKE)


def test_member_does_not_manage_model_providers() -> None:
    assert role_allows(Role.MEMBER, Action.PROVIDER_READ)
    assert not role_allows(Role.MEMBER, Action.PROVIDER_MANAGE)


def test_phase_three_read_actions_are_open_to_every_role() -> None:
    for role in Role:
        assert role_allows(role, Action.TOOL_READ)
        assert role_allows(role, Action.APPROVAL_READ)
        assert role_allows(role, Action.REPOSITORY_READ)
        assert role_allows(role, Action.MCP_READ)


def test_phase_three_manage_actions_belong_to_owner_and_admin() -> None:
    for role in (Role.OWNER, Role.ADMIN):
        assert role_allows(role, Action.TOOL_MANAGE)
        assert role_allows(role, Action.APPROVAL_DECIDE)
        assert role_allows(role, Action.REPOSITORY_MANAGE)
        assert role_allows(role, Action.MCP_MANAGE)
    for role in (Role.MEMBER, Role.VIEWER):
        assert not role_allows(role, Action.TOOL_MANAGE)
        assert not role_allows(role, Action.APPROVAL_DECIDE)
        assert not role_allows(role, Action.REPOSITORY_MANAGE)
        assert not role_allows(role, Action.MCP_MANAGE)


def test_phase_three_token_scopes() -> None:
    assert ACTION_SCOPES[Action.TOOL_READ] == "tools:read"
    assert ACTION_SCOPES[Action.TOOL_MANAGE] == "tools:write"
    assert ACTION_SCOPES[Action.APPROVAL_READ] == "approvals:read"
    assert ACTION_SCOPES[Action.APPROVAL_DECIDE] == "approvals:write"
    assert ACTION_SCOPES[Action.REPOSITORY_READ] == "repositories:read"
    assert ACTION_SCOPES[Action.REPOSITORY_MANAGE] == "repositories:write"
    assert ACTION_SCOPES[Action.MCP_READ] == "mcp:read"
    assert ACTION_SCOPES[Action.MCP_MANAGE] == "mcp:write"
    # Токен с областью чтения тулзов не выполняет управление политикой.
    assert not scope_allows(frozenset({"tools:read"}), Action.TOOL_MANAGE)
    assert not scope_allows(frozenset({"approvals:read"}), Action.APPROVAL_DECIDE)


def test_office_read_actions_are_open_to_every_role() -> None:
    for role in Role:
        assert role_allows(role, Action.TASK_READ)
        assert role_allows(role, Action.QUESTION_READ)
        assert role_allows(role, Action.ROLE_READ)
        assert role_allows(role, Action.ARTIFACT_READ)
        assert role_allows(role, Action.NOTIFICATION_READ)


def test_office_write_actions_belong_to_owner_admin_and_member() -> None:
    for role in (Role.OWNER, Role.ADMIN, Role.MEMBER):
        assert role_allows(role, Action.TASK_WRITE)
        assert role_allows(role, Action.QUESTION_ANSWER)
    for role in (Role.VIEWER,):
        assert not role_allows(role, Action.TASK_WRITE)
        assert not role_allows(role, Action.QUESTION_ANSWER)
    # Приёмка задачи решается существующим правом: member и viewer её не решают.
    for role in (Role.MEMBER, Role.VIEWER):
        assert not role_allows(role, Action.APPROVAL_DECIDE)


def test_office_token_scopes() -> None:
    assert ACTION_SCOPES[Action.TASK_READ] == "tasks:read"
    assert ACTION_SCOPES[Action.TASK_WRITE] == "tasks:write"
    assert ACTION_SCOPES[Action.QUESTION_READ] == "questions:read"
    assert ACTION_SCOPES[Action.QUESTION_ANSWER] == "questions:write"
    assert ACTION_SCOPES[Action.ROLE_READ] == "roles:read"
    assert ACTION_SCOPES[Action.ARTIFACT_READ] == "artifacts:read"
    assert ACTION_SCOPES[Action.NOTIFICATION_READ] == "notifications:read"
    assert ACTION_SCOPES[Action.NOTIFICATION_WRITE] == "notifications:write"
    # Токен на чтение задач не комментирует их, токен на чтение вопросов не отвечает.
    assert not scope_allows(frozenset({"tasks:read"}), Action.TASK_WRITE)
    assert not scope_allows(frozenset({"questions:read"}), Action.QUESTION_ANSWER)
    assert scope_allows(frozenset({"tasks:write"}), Action.TASK_CREATE)


def test_workflow_read_is_open_to_every_role() -> None:
    """Чтение плана, версий, прогона и попыток доступно всем ролям (D14)."""

    for role in Role:
        assert role_allows(role, Action.WORKFLOW_READ)


def test_workflow_write_belongs_to_owner_admin_and_member() -> None:
    """Создание версии, перезапуск прогона и изменение бюджета — owner, admin и member."""

    for role in (Role.OWNER, Role.ADMIN, Role.MEMBER):
        assert role_allows(role, Action.WORKFLOW_WRITE)
    assert not role_allows(Role.VIEWER, Action.WORKFLOW_WRITE)


def test_workflow_token_scopes() -> None:
    assert ACTION_SCOPES[Action.WORKFLOW_READ] == "workflows:read"
    assert ACTION_SCOPES[Action.WORKFLOW_WRITE] == "workflows:write"
    # Область чтения не даёт права на изменение: области не взаимозаменяемы.
    assert not scope_allows(frozenset({"workflows:read"}), Action.WORKFLOW_WRITE)
    assert scope_allows(frozenset({"workflows:write"}), Action.WORKFLOW_WRITE)
    assert scope_allows(frozenset({"workflows:read"}), Action.WORKFLOW_READ)


def test_coo_and_imp_permissions() -> None:
    """Метрики и находки видны всем, запуск анализа — owner и admin, триаж — без viewer (D14)."""

    for role in Role:
        assert role_allows(role, Action.COO_READ)
        assert role_allows(role, Action.IMP_READ)
    for role in (Role.OWNER, Role.ADMIN):
        assert role_allows(role, Action.COO_RUN)
    for role in (Role.MEMBER, Role.VIEWER):
        assert not role_allows(role, Action.COO_RUN)
    for role in (Role.OWNER, Role.ADMIN, Role.MEMBER):
        assert role_allows(role, Action.IMP_TRIAGE)
    assert not role_allows(Role.VIEWER, Action.IMP_TRIAGE)


def test_coo_and_imp_token_scopes() -> None:
    assert ACTION_SCOPES[Action.COO_READ] == "coo:read"
    assert ACTION_SCOPES[Action.COO_RUN] == "coo:write"
    assert ACTION_SCOPES[Action.IMP_READ] == "imp:read"
    assert ACTION_SCOPES[Action.IMP_TRIAGE] == "imp:write"
    # Область чтения не даёт права на запуск анализа и триаж: области не взаимозаменяемы.
    assert not scope_allows(frozenset({"coo:read"}), Action.COO_RUN)
    assert not scope_allows(frozenset({"imp:read"}), Action.IMP_TRIAGE)
    assert {"coo:read", "coo:write", "imp:read", "imp:write"} <= TOKEN_SCOPES


def test_surface_read_scope_is_separate_from_stream_scope() -> None:
    # Реестр поверхностей читают все роли; поток поверхностей остаётся потоком журнала.
    for role in Role:
        assert role_allows(role, Action.SURFACE_READ)
    assert ACTION_SCOPES[Action.SURFACE_READ] == "surfaces:read"
    assert ACTION_SCOPES[Action.EVENTS_READ] == "events:read"
    # Область реестра не открывает поток и наоборот.
    assert not scope_allows(frozenset({"surfaces:read"}), Action.EVENTS_READ)
    assert not scope_allows(frozenset({"events:read"}), Action.SURFACE_READ)
    assert "surfaces:read" in TOKEN_SCOPES


def test_repository_read_scope_is_separate_from_write() -> None:
    # Чтение настроек репозитория доступно всем ролям и требует отдельной области.
    for role in Role:
        assert role_allows(role, Action.REPOSITORY_READ)
    assert scope_allows(frozenset({"repositories:read"}), Action.REPOSITORY_READ)
    # Область чтения не даёт права на изменение и удаление настроек.
    assert not scope_allows(frozenset({"repositories:read"}), Action.REPOSITORY_MANAGE)
    assert not scope_allows(frozenset({"repositories:read"}), Action.TOOL_MANAGE)
    # Область записи не покрывает чтение: области не взаимозаменяемы.
    assert not scope_allows(frozenset({"repositories:write"}), Action.REPOSITORY_READ)
    assert "repositories:read" in TOKEN_SCOPES
    assert "repositories:write" in TOKEN_SCOPES


def test_viewer_reads_agent_sessions_and_providers() -> None:
    assert role_allows(Role.VIEWER, Action.AGENT_SESSION_READ)
    assert role_allows(Role.VIEWER, Action.PROVIDER_READ)
    assert not role_allows(Role.VIEWER, Action.AGENT_SESSION_WRITE)
    assert not role_allows(Role.VIEWER, Action.PROVIDER_MANAGE)


def test_agent_session_scopes_are_separate_from_authentication_scopes() -> None:
    assert ACTION_SCOPES[Action.AGENT_SESSION_READ] == "agent_sessions:read"
    assert ACTION_SCOPES[Action.AGENT_SESSION_WRITE] == "agent_sessions:write"
    assert ACTION_SCOPES[Action.PROVIDER_READ] == "providers:read"
    assert ACTION_SCOPES[Action.PROVIDER_MANAGE] == "providers:write"
    assert ACTION_SCOPES[Action.SESSION_READ] == "sessions:read"


def test_admin_manages_members_and_projects_but_cannot_delete_workspace() -> None:
    assert role_allows(Role.ADMIN, Action.MEMBER_INVITE)
    assert role_allows(Role.ADMIN, Action.PROJECT_CREATE)
    assert not role_allows(Role.ADMIN, Action.WORKSPACE_DELETE)


def test_only_owner_deletes_workspace() -> None:
    assert role_allows(Role.OWNER, Action.WORKSPACE_DELETE)
    for role in (Role.ADMIN, Role.MEMBER, Role.VIEWER):
        assert not role_allows(role, Action.WORKSPACE_DELETE)


# Phase 8 (4.1): фаза не заводит новых ролей и прав. Перечень зафиксирован
# по состоянию после Phase 7 (до Phase 8): расхождение означает, что доступ расширен
# без правки требований, и сборка должна это показать.
PHASE_EIGHT_ROLES: frozenset[str] = frozenset({"owner", "admin", "member", "viewer"})
PHASE_EIGHT_ACTIONS: frozenset[str] = frozenset(
    {
        "workspace.read",
        "workspace.update",
        "workspace.delete",
        "member.read",
        "member.invite",
        "member.update_role",
        "member.remove",
        "session.read",
        "session.revoke",
        "project.read",
        "project.create",
        "project.update",
        "project.delete",
        "task.create",
        "events.read",
        "provider.read",
        "provider.manage",
        "agent_session.read",
        "agent_session.write",
        "tool.read",
        "tool.manage",
        "approval.read",
        "approval.decide",
        "repository.read",
        "repository.manage",
        "mcp.read",
        "mcp.manage",
        "task.read",
        "task.write",
        "question.read",
        "question.answer",
        "role.read",
        "artifact.read",
        "notification.read",
        "notification.write",
        # Phase 5: движок workflow.
        "workflow.read",
        "workflow.write",
        # Phase 6: реестр поверхностей интерфейса.
        "surface.read",
        # Phase 7: метрики и находки COO, предложения улучшения.
        "coo.read",
        "coo.run",
        "imp.read",
        "imp.triage",
    }
)


def test_phase_eight_adds_no_roles_and_no_actions() -> None:
    """Phase 8 не добавляет ни ролей, ни прав (4.1)."""

    assert {role.value for role in Role} == PHASE_EIGHT_ROLES
    assert {action.value for action in Action} == PHASE_EIGHT_ACTIONS
    assert set(ROLE_PERMISSIONS) == set(Action)
    assert set(ACTION_SCOPES) == set(Action)


def test_every_action_has_token_scope() -> None:
    assert set(ACTION_SCOPES) == set(Action)
    assert TOKEN_SCOPES == set(ACTION_SCOPES.values())


def test_scope_allows_enforces_token_scope() -> None:
    assert scope_allows(None, Action.PROJECT_CREATE)
    assert scope_allows(frozenset({"projects:write"}), Action.PROJECT_CREATE)
    assert not scope_allows(frozenset({"projects:read"}), Action.PROJECT_CREATE)
    assert not scope_allows(frozenset(), Action.WORKSPACE_READ)
