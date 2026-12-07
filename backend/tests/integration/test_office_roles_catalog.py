"""Integration-тесты каталога ролей офиса: состав ответа, права и неразглашение чужого проекта.

Каталог задаётся кодом и в рантайме не меняется: тест сверяет ответ с `app.office.roles`
и проверяет, что для каждой роли видны эффективная цепочка моделей и область, из которой
она взята (D2, D8, D13).
"""

from __future__ import annotations

from typing import Any

from app.office.roles import ROLES
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"


async def _create_provider(team: Team, *, name: str = "OpenAI") -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": name,
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _create_model(team: Team, provider_id: str, model_id: str) -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider_id}/models",
        json={
            "model_id": model_id,
            "display_name": model_id,
            "context_window": 128000,
            "max_output_tokens": 4096,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _catalog_url(project_id: str) -> str:
    return f"/api/projects/{project_id}/roles"


async def _assign_project(team: Team, project_id: str, model_ids: list[str]) -> Any:
    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments",
        json={"model_ids": model_ids},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 200, response.text
    return response


async def _assign_role(team: Team, project_id: str, role_key: str, model_ids: list[str]) -> Any:
    response = await team.owner.client.put(
        f"/api/projects/{project_id}/roles/{role_key}/assignment",
        json={"model_ids": model_ids},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 200, response.text
    return response


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def test_catalog_returns_six_builtin_roles(client_factory: ClientFactory) -> None:
    """Каталог отдаёт шесть встроенных ролей с полным контрактом каждой роли."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(_catalog_url(project_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["role_key"] for item in body] == list(ROLES)
    assert len(body) == 6
    for item in body:
        role = ROLES[item["role_key"]]
        assert item["name"] == role.name
        assert item["purpose"] == role.purpose
        assert item["instructions"] == role.instructions
        assert item["instructions"]
        assert sorted(item["tool_names"]) == sorted(role.tool_names)
        assert item["allow_mcp"] is role.allow_mcp
        assert sorted(item["handoff_targets"]) == sorted(role.handoff_targets)
        assert item["can_request_acceptance"] is role.can_request_acceptance
        assert item["effective_model_ids"] == []
        assert item["effective_scope"] is None


async def test_catalog_matches_design_tool_sets(client_factory: ClientFactory) -> None:
    """Наборы тулзов, MCP и handoff ролей совпадают с таблицей D2."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(_catalog_url(project_id))

    assert response.status_code == 200, response.text
    roles = {item["role_key"]: item for item in response.json()}
    assert roles["ceo"]["tool_names"] == [
        "artifact_list",
        "handoff",
        "open_surface",
        "task_comment",
        "task_create",
    ]
    assert roles["ceo"]["handoff_targets"] == ["team_lead"]
    assert roles["ceo"]["allow_mcp"] is False
    assert roles["ceo"]["can_request_acceptance"] is False
    assert sorted(roles["team_lead"]["handoff_targets"]) == ["analyst", "developer", "tester"]
    assert sorted(roles["analyst"]["handoff_targets"]) == ["developer", "team_lead"]
    assert sorted(roles["developer"]["handoff_targets"]) == ["analyst", "tester"]
    assert sorted(roles["tester"]["handoff_targets"]) == ["developer", "team_lead"]
    assert roles["coo"]["handoff_targets"] == []
    assert roles["developer"]["allow_mcp"] is True
    assert roles["tester"]["allow_mcp"] is True
    assert roles["tester"]["can_request_acceptance"] is True
    assert "request_acceptance" in roles["tester"]["tool_names"]
    assert "subagent_spawn" in roles["developer"]["tool_names"]


async def test_catalog_shows_effective_chain_of_project(client_factory: ClientFactory) -> None:
    """Назначение проекта видно в каталоге: область `project` у всех ролей."""

    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)
    await _assign_project(team, project_id, [model["id"]])

    response = await team.owner.client.get(_catalog_url(project_id))

    assert response.status_code == 200, response.text
    for item in response.json():
        assert item["effective_scope"] == "project"
        assert item["effective_model_ids"] == [model["id"]]


async def test_catalog_shows_role_chain_over_project_chain(client_factory: ClientFactory) -> None:
    """Назначение роли важнее назначения проекта: область `role` только у этой роли."""

    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    project_model = await _create_model(team, str(provider["id"]), "model-a")
    role_model = await _create_model(team, str(provider["id"]), "model-b")
    project_id = await _create_project(team)
    await _assign_project(team, project_id, [project_model["id"]])
    await _assign_role(team, project_id, "developer", [role_model["id"]])

    response = await team.owner.client.get(_catalog_url(project_id))

    assert response.status_code == 200, response.text
    roles = {item["role_key"]: item for item in response.json()}
    assert roles["developer"]["effective_scope"] == "role"
    assert roles["developer"]["effective_model_ids"] == [role_model["id"]]
    assert roles["tester"]["effective_scope"] == "project"
    assert roles["tester"]["effective_model_ids"] == [project_model["id"]]


async def test_catalog_falls_back_to_workspace_chain(client_factory: ClientFactory) -> None:
    """Без назначений роли и проекта цепочка берётся из workspace."""

    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)
    assigned = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert assigned.status_code == 200, assigned.text

    response = await team.owner.client.get(_catalog_url(project_id))

    assert response.status_code == 200, response.text
    for item in response.json():
        assert item["effective_scope"] == "workspace"
        assert item["effective_model_ids"] == [model["id"]]


async def test_catalog_of_foreign_project_is_not_found(client_factory: ClientFactory) -> None:
    """Проект чужого workspace не раскрывается: 404."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201, other.text
    project = await team.owner.client.post(
        f"/api/workspaces/{other.json()['id']}/projects",
        json={"name": "Foreign"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201, project.text

    response = await member.client.get(_catalog_url(str(project.json()["id"])))

    assert response.status_code == 404


async def test_token_without_roles_read_scope_is_forbidden(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области `roles:read` получает 403 и событие отказа в доступе."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    token = await _issue_token(team, scopes=["workspaces:read"], name="no-roles")

    api = await client_factory()
    response = await api.get(
        _catalog_url(project_id),
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "role.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_token_with_roles_read_scope_reads_catalog(client_factory: ClientFactory) -> None:
    """Токен с областью `roles:read` читает каталог."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    token = await _issue_token(team, scopes=["roles:read"], name="reader")

    api = await client_factory()
    response = await api.get(
        _catalog_url(project_id),
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert len(response.json()) == 6
