"""Заглушки маршрутов Phase 3: пути, методы и ответ 501 (D14).

Другие воркеры перепишут обработчики, поэтому тест фиксирует схему URL: пути и методы
из design.md (D14) не должны меняться.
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
    f"{PROJECT_PREFIX}/approvals": {"GET"},
    f"{PROJECT_PREFIX}/approvals/{{id}}/approve": {"POST"},
    f"{PROJECT_PREFIX}/approvals/{{id}}/deny": {"POST"},
    f"{PROJECT_PREFIX}/repository": {"GET", "PUT", "DELETE"},
    f"{PROJECT_PREFIX}/mcp-servers": {"GET", "POST"},
    f"{PROJECT_PREFIX}/mcp-servers/{{id}}": {"PATCH", "DELETE"},
    f"{PROJECT_PREFIX}/mcp-servers/{{id}}/check": {"POST"},
    f"{PROJECT_PREFIX}/agent-sessions/{{session_id}}/tool-calls": {"GET"},
    f"{PROJECT_PREFIX}/agent-sessions/{{session_id}}/sandbox": {"GET"},
    f"{PROJECT_PREFIX}/pull-requests": {"GET"},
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


async def test_read_stubs_return_not_implemented(client: httpx.AsyncClient, owner: Owner) -> None:
    base = PROJECT_PREFIX.format(workspace_id=owner.workspace_id, project_id=owner.project_id)
    for suffix in ("/tools", "/approvals", "/repository", "/mcp-servers", "/pull-requests"):
        response = await client.get(f"{base}{suffix}")

        assert response.status_code == 501, (suffix, response.text)


async def test_session_stubs_return_not_implemented(
    client: httpx.AsyncClient, owner: Owner
) -> None:
    base = PROJECT_PREFIX.format(workspace_id=owner.workspace_id, project_id=owner.project_id)
    for suffix in ("tool-calls", "sandbox"):
        response = await client.get(f"{base}/agent-sessions/{uuid.uuid4()}/{suffix}")

        assert response.status_code == 501, (suffix, response.text)


async def test_mutation_stubs_return_not_implemented(
    client: httpx.AsyncClient, owner: Owner
) -> None:
    base = PROJECT_PREFIX.format(workspace_id=owner.workspace_id, project_id=owner.project_id)
    cases = [
        ("PUT", f"{base}/tools/fs_read", {"mode": "allowed"}),
        ("POST", f"{base}/approvals/{uuid.uuid4()}/approve", {"comment": "ok"}),
        ("POST", f"{base}/approvals/{uuid.uuid4()}/deny", {"comment": "no"}),
        (
            "PUT",
            f"{base}/repository",
            {"url": "https://example.com/r.git", "default_branch": "main"},
        ),
        ("DELETE", f"{base}/repository", None),
        ("POST", f"{base}/mcp-servers", {"name": "srv", "transport": "http"}),
        ("PATCH", f"{base}/mcp-servers/{uuid.uuid4()}", {"enabled": False}),
        ("DELETE", f"{base}/mcp-servers/{uuid.uuid4()}", None),
        ("POST", f"{base}/mcp-servers/{uuid.uuid4()}/check", None),
    ]
    for method, path, body in cases:
        response = await client.request(method, path, json=body)

        assert response.status_code == 501, (method, path, response.text)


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
