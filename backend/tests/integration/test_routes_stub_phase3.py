"""Маршруты Phase 3: схема URL из design.md (D14).

Тест фиксирует пути и методы: они не должны меняться при реализации обработчиков.
Ответ 501 проверялся, пока маршруты были заглушками; реализованные маршруты
проверяются своими тестами (tests/integration/test_tools_routes.py,
tests/integration/test_mcp_servers_api.py и другие).

Подтверждения Phase 3 перешли в общую очередь офиса (D13): маршруты
`GET /api/approvals` и `POST /api/approvals/{approval_id}/decide` живут без префикса
workspace и проверяются отдельно.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest_asyncio
from app.api.deps import get_actor
from app.identity.models import Membership, Workspace
from app.identity.policy import ActorContext
from app.main import create_app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT_PREFIX = "/api/workspaces/{workspace_id}/projects/{project_id}"

# Схема URL из design.md (D14): путь -> методы.
EXPECTED_ROUTES: dict[str, set[str]] = {
    f"{PROJECT_PREFIX}/tools": {"GET"},
    f"{PROJECT_PREFIX}/tools/{{tool_name}}": {"PUT"},
    f"{PROJECT_PREFIX}/repository": {"GET", "PUT", "DELETE"},
    f"{PROJECT_PREFIX}/repository/check": {"POST"},
    f"{PROJECT_PREFIX}/mcp-servers": {"GET", "POST"},
    f"{PROJECT_PREFIX}/mcp-servers/{{id}}": {"PATCH", "DELETE"},
    f"{PROJECT_PREFIX}/mcp-servers/{{id}}/check": {"POST"},
    f"{PROJECT_PREFIX}/agent-sessions/{{session_id}}/tool-calls": {"GET"},
    f"{PROJECT_PREFIX}/agent-sessions/{{session_id}}/sandbox": {"GET"},
    f"{PROJECT_PREFIX}/pull-requests": {"GET"},
}

# Общая очередь подтверждений офиса (D13): путь -> методы.
OFFICE_ROUTES: dict[str, set[str]] = {
    "/api/approvals": {"GET"},
    "/api/approvals/{approval_id}/decide": {"POST"},
}

# Области токена владельца: заглушки проверяют право через policy-слой перед ответом 501.
OWNER_SCOPES = frozenset(
    {
        "tools:read",
        "tools:write",
        "approvals:read",
        "approvals:write",
        "repositories:read",
        "repositories:write",
        "mcp:read",
        "mcp:write",
        "agent_sessions:read",
    }
)


def _routes_by_path() -> dict[str, set[str]]:
    paths = create_app().openapi().get("paths", {})
    allowed = {"GET", "POST", "PUT", "PATCH", "DELETE"}
    return {
        path: {method.upper() for method in operations if method.upper() in allowed}
        for path, operations in paths.items()
    }


def test_phase_three_routes_match_design_schema() -> None:
    routes = _routes_by_path()

    for path, methods in EXPECTED_ROUTES.items():
        assert path in routes, path
        assert methods <= routes[path], (path, routes[path])


def test_phase_three_routes_have_no_extra_paths() -> None:
    routes = _routes_by_path()
    phase_three = {
        path
        for path in routes
        if path.startswith(PROJECT_PREFIX)
        and (
            "/tools" in path
            or "/approvals" in path
            or "/repository" in path
            or "/mcp-servers" in path
            or "/pull-requests" in path
            or "/sandbox" in path
            or "/tool-calls" in path
        )
    }

    assert phase_three == set(EXPECTED_ROUTES)


def test_office_approval_routes_match_design_schema() -> None:
    """Общая очередь подтверждений: путь и методы из design.md (D13)."""

    routes = _routes_by_path()

    for path, methods in OFFICE_ROUTES.items():
        assert path in routes, path
        assert methods <= routes[path], (path, routes[path])

    project_approvals = {
        path for path in routes if path.startswith(PROJECT_PREFIX) and "approvals" in path
    }
    assert project_approvals == set()


@dataclass(frozen=True, slots=True)
class Owner:
    """Владелец workspace с проектом: заглушки проходят проверку права."""

    actor: ActorContext
    workspace_id: uuid.UUID
    project_id: uuid.UUID


@pytest_asyncio.fixture
async def owner(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> AsyncIterator[Owner]:
    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    user_id = workspace.created_by
    assert user_id is not None
    db_session.add(Membership(workspace_id=workspace_id, user_id=user_id, role="owner"))
    await db_session.commit()

    yield Owner(
        actor=ActorContext(
            user_id=user_id,
            username="owner",
            token_scopes=OWNER_SCOPES,
        ),
        workspace_id=workspace_id,
        project_id=project_id,
    )


@pytest_asyncio.fixture
async def client(owner: Owner) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()
    app.dependency_overrides[get_actor] = lambda: owner.actor
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http_client:
        yield http_client


async def test_stub_denies_insufficient_role(
    client: httpx.AsyncClient, owner: Owner, db_session: AsyncSession
) -> None:
    """Заглушка не обходит policy-слой: viewer не меняет политику тулзов."""

    membership = (
        await db_session.execute(
            select(Membership).where(Membership.workspace_id == owner.workspace_id)
        )
    ).scalar_one()
    membership.role = "viewer"
    await db_session.commit()

    base = PROJECT_PREFIX.format(workspace_id=owner.workspace_id, project_id=owner.project_id)
    response = await client.put(f"{base}/tools/fs_read", json={"mode": "allowed"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"
