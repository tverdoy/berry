"""Integration-тесты безопасности API: аутентификация всех маршрутов."""

from __future__ import annotations

import re
import uuid

from app.main import app

from tests.helpers import ClientFactory, bootstrap_owner

# Публичные маршруты: bootstrap, вход, регистрация по приглашению, его просмотр и HMAC-вебхуки git.
PUBLIC_PATHS = frozenset(
    {
        "/api/auth/bootstrap",
        "/api/auth/bootstrap/status",
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/invites/{token}",
        "/api/webhooks/git/{provider}",
    }
)


# Phase 8 (4.1, 4.2): набор маршрутов API не расширен. Перечень зафиксирован по
# состоянию после Phase 7 (до Phase 8). Операции обслуживания (бэкап, восстановление,
# обновление) выполняет оператор через CLI и контейнеры, сетевого интерфейса для них нет.
PHASE_EIGHT_API_PATHS: tuple[str, ...] = (
    "/api/approvals",
    "/api/approvals/{approval_id}/decide",
    "/api/artifacts/{artifact_id}",
    "/api/auth/bootstrap",
    "/api/auth/bootstrap/status",
    "/api/auth/invites/{token}",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/auth/register",
    "/api/auth/sessions/{session_id}",
    "/api/diagnostics/{correlation_id}",
    "/api/events",
    "/api/events/entities/{entity_type}/{entity_id}",
    "/api/events/stream",
    "/api/improvements",
    "/api/improvements/{imp_id}",
    "/api/improvements/{imp_id}/convert",
    "/api/improvements/{imp_id}/decision",
    "/api/notifications",
    "/api/notifications/read-all",
    "/api/notifications/unread-count",
    "/api/notifications/{notification_id}/read",
    "/api/projects/{project_id}/coo/analysis",
    "/api/projects/{project_id}/coo/findings",
    "/api/projects/{project_id}/coo/metrics",
    "/api/projects/{project_id}/questions",
    "/api/projects/{project_id}/roles",
    "/api/projects/{project_id}/roles/{role_key}/assignment",
    "/api/projects/{project_id}/surfaces",
    "/api/projects/{project_id}/tasks",
    "/api/questions/{question_id}/answer",
    "/api/tasks/{task_id}",
    "/api/tasks/{task_id}/artifacts",
    "/api/tasks/{task_id}/cancel",
    "/api/tasks/{task_id}/comments",
    "/api/tasks/{task_id}/improvements",
    "/api/tasks/{task_id}/steps",
    "/api/tasks/{task_id}/workflow",
    "/api/tasks/{task_id}/workflow/budget",
    "/api/tasks/{task_id}/workflow/restart",
    "/api/tasks/{task_id}/workflow/run",
    "/api/tasks/{task_id}/workflow/versions",
    "/api/tokens",
    "/api/tokens/{token_id}",
    "/api/workspaces",
    "/api/workspaces/{workspace_id}",
    "/api/workspaces/{workspace_id}/activity",
    "/api/workspaces/{workspace_id}/invites",
    "/api/workspaces/{workspace_id}/invites/{invite_id}",
    "/api/workspaces/{workspace_id}/members",
    "/api/workspaces/{workspace_id}/members/{user_id}",
    "/api/workspaces/{workspace_id}/model-assignments",
    "/api/workspaces/{workspace_id}/projects",
    "/api/workspaces/{workspace_id}/projects/{project_id}",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/archive",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/sandbox",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/stream",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/tool-calls",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/totals",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/turns/{turn_id}/cancel",
    "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/usage",
    "/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers",
    "/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}",
    "/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}/check",
    "/api/workspaces/{workspace_id}/projects/{project_id}/model-assignments",
    "/api/workspaces/{workspace_id}/projects/{project_id}/pull-requests",
    "/api/workspaces/{workspace_id}/projects/{project_id}/repository",
    "/api/workspaces/{workspace_id}/projects/{project_id}/tools",
    "/api/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}",
    "/api/workspaces/{workspace_id}/providers",
    "/api/workspaces/{workspace_id}/providers/{provider_id}",
    "/api/workspaces/{workspace_id}/providers/{provider_id}/check",
    "/api/workspaces/{workspace_id}/providers/{provider_id}/models",
    "/api/workspaces/{workspace_id}/providers/{provider_id}/models/{model_pk}",
    "/api/workspaces/{workspace_id}/queues",
    "/api/workspaces/{workspace_id}/sessions",
    "/api/workspaces/{workspace_id}/sessions/{session_id}",
    "/health/live",
    "/health/ready",
)

# Слова, по которым в маршруте узнаётся операция обслуживания.
MAINTENANCE_PATH_PARTS = ("backup", "restore", "dump", "maintenance", "operator", "upgrade")


def test_api_route_set_is_not_extended() -> None:
    """Базовые маршруты сохранены; новые маршруты v2 не открывают maintenance-операций."""

    paths = set(app.openapi()["paths"])
    assert set(PHASE_EIGHT_API_PATHS) <= paths
    assert "/api/admin/users/{user_id}/deactivate" in paths
    assert "/api/auth/password" in paths
    assert "/api/projects/{project_id}/members" in paths


def test_no_backup_or_restore_routes_are_exposed() -> None:
    """Маршрутов бэкапа и восстановления в API нет (4.2)."""

    for path in app.openapi()["paths"]:
        lowered = path.lower()
        assert not any(part in lowered for part in MAINTENANCE_PATH_PARTS), path


async def test_every_api_route_requires_authentication(client_factory: ClientFactory) -> None:
    """Ни один маршрут API не отвечает без аутентификации, кроме публичных."""

    client = await client_factory()
    schema = app.openapi()
    checked = 0

    for path, methods in schema["paths"].items():
        if not path.startswith("/api/") or path in PUBLIC_PATHS:
            continue
        concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        for method, operation in methods.items():
            if method not in {"get", "post", "patch", "put", "delete"}:
                continue
            has_body = bool(operation.get("requestBody"))
            response = await client.request(
                method.upper(),
                concrete,
                json={} if has_body else None,
            )
            assert response.status_code == 401, (method, path, response.status_code)
            checked += 1

    assert checked > 10


async def test_every_mutating_route_requires_csrf_token(
    client_factory: ClientFactory,
) -> None:
    """Изменяющие маршруты, кроме публичных, отклоняют запрос сессии без CSRF-токена.

    Проверяется владелец: у него есть все права, поэтому 403 может означать только отказ CSRF.
    """

    client = await client_factory()
    await bootstrap_owner(client)
    schema = app.openapi()
    checked = 0

    for path, methods in schema["paths"].items():
        if not path.startswith("/api/") or path in PUBLIC_PATHS:
            continue
        concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        for method, operation in methods.items():
            if method not in {"post", "patch", "put", "delete"}:
                continue
            has_body = bool(operation.get("requestBody"))
            response = await client.request(
                method.upper(),
                concrete,
                json={} if has_body else None,
            )
            assert response.status_code == 403, (method, path, response.status_code)
            assert response.json()["error"]["message"] == "Недействительный CSRF-токен", (
                method,
                path,
            )
            checked += 1

    assert checked > 10
