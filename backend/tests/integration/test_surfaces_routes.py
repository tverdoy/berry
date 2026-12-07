"""Маршрут реестра поверхностей проекта: состав, права и изоляция проекта (D11, D14).

Реестр поверхностей отдаётся правом `surface.read` с областью токена `surfaces:read`:
чужой проект недоступен и не раскрывается (404), а запрос без области отклоняется
(403) с событием отказа в доступе.
"""

from __future__ import annotations

import uuid

import httpx
from app.office.surfaces import SURFACE_DEFINITIONS
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, create_team, csrf_headers, read_events


async def _create_project(
    owner_client: httpx.AsyncClient, *, workspace_id: uuid.UUID, csrf: str
) -> uuid.UUID:
    response = await owner_client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Проект поверхностей"},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def test_surfaces_route_returns_registry(
    client_factory: ClientFactory,
) -> None:
    """Ответ маршрута повторяет реестр: ключ, область, маршрут, право и параметры."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    project_id = await _create_project(
        team.owner.client, workspace_id=team.workspace_id, csrf=team.owner.csrf
    )

    response = await team.owner.client.get(f"/api/projects/{project_id}/surfaces")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["key"] for item in body] == [d.key for d in SURFACE_DEFINITIONS]
    for item, definition in zip(body, SURFACE_DEFINITIONS, strict=True):
        assert item["scope"] == definition.scope
        assert item["route"] == definition.route
        assert item["read_permission"] == definition.read_permission
        assert item["params"] == list(definition.params)


async def test_viewer_reads_surface_registry(client_factory: ClientFactory) -> None:
    """Чтение реестра доступно всем ролям workspace."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    project_id = await _create_project(
        team.owner.client, workspace_id=team.workspace_id, csrf=team.owner.csrf
    )

    response = await team.by_role("viewer").client.get(f"/api/projects/{project_id}/surfaces")

    assert response.status_code == 200, response.text
    assert response.json()


async def test_surfaces_route_without_scope_is_denied(
    client_factory: ClientFactory,
    db_session: AsyncSession,
) -> None:
    """Токен без области surfaces:read не читает реестр: 403 и событие отказа."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(
        team.owner.client, workspace_id=team.workspace_id, csrf=team.owner.csrf
    )
    issued = await team.owner.client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["events:read"]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert issued.status_code == 201, issued.text

    api = await client_factory()
    response = await api.get(
        f"/api/projects/{project_id}/surfaces",
        headers={"Authorization": f"Bearer {issued.json()['token']}"},
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied
    assert denied[-1].payload["action"] == "surface.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_surfaces_route_of_foreign_project_is_not_found(
    client_factory: ClientFactory,
) -> None:
    """Чужой проект недоступен и не раскрывается: 404."""

    team = await create_team(client_factory, roles=("member",))
    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Чужой workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201, other.text
    foreign_project_id = await _create_project(
        team.owner.client, workspace_id=uuid.UUID(str(other.json()["id"])), csrf=team.owner.csrf
    )

    response = await team.by_role("member").client.get(
        f"/api/projects/{foreign_project_id}/surfaces"
    )

    assert response.status_code == 404


async def test_surfaces_route_of_unknown_project_is_not_found(
    client_factory: ClientFactory,
) -> None:
    """Несуществующий проект не раскрывается: 404."""

    team = await create_team(client_factory, roles=("member",))

    response = await team.owner.client.get(f"/api/projects/{uuid.uuid4()}/surfaces")

    assert response.status_code == 404
