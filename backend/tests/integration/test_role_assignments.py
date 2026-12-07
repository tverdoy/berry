"""Integration-тесты назначения модели на роль: права, откат к проекту и workspace.

Запрет удаления провайдера, чья модель стоит в назначении роли, проверяется здесь же:
маршрут удаления отвечает 409 и оставляет провайдера на месте.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"
ROLE = "developer"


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


def _assignment_url(project_id: str, role_key: str = ROLE) -> str:
    return f"/api/projects/{project_id}/roles/{role_key}/assignment"


async def _assign_workspace(team: Team, model_ids: list[str]) -> Any:
    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": model_ids},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 200, response.text
    return response


async def _assign_project(team: Team, project_id: str, model_ids: list[str]) -> Any:
    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments",
        json={"model_ids": model_ids},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 200, response.text
    return response


async def test_owner_assigns_model_to_role(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _assignment_url(project_id),
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == "role"
    assert body["role_key"] == ROLE
    assert body["project_id"] == project_id
    assert body["model_ids"] == [model["id"]]
    assert body["effective_model_ids"] == [model["id"]]
    assert body["effective_scope"] == "role"

    read = await team.owner.client.get(_assignment_url(project_id))
    assert read.status_code == 200
    assert read.json()["model_ids"] == [model["id"]]

    events = await read_events(db_session, event_type="model.assignment_updated")
    assert len(events) == 1
    assert events[0].payload["scope"] == "role"
    assert events[0].payload["role_key"] == ROLE
    assert events[0].payload["project_id"] == project_id
    assert events[0].payload["new_model_ids"] == [model["id"]]
    assert events[0].payload["previous_model_ids"] == []


async def test_role_without_assignment_falls_back_to_project(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)
    await _assign_project(team, project_id, [model["id"]])

    response = await team.owner.client.get(_assignment_url(project_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model_ids"] == []
    assert body["effective_model_ids"] == [model["id"]]
    assert body["effective_scope"] == "project"


async def test_role_without_assignment_falls_back_to_workspace(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)
    await _assign_workspace(team, [model["id"]])

    response = await team.owner.client.get(_assignment_url(project_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model_ids"] == []
    assert body["effective_model_ids"] == [model["id"]]
    assert body["effective_scope"] == "workspace"


async def test_role_assignment_overrides_project_chain(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    project_model = await _create_model(team, str(provider["id"]), "model-a")
    role_model = await _create_model(team, str(provider["id"]), "model-b")
    project_id = await _create_project(team)
    await _assign_project(team, project_id, [project_model["id"]])

    response = await team.owner.client.put(
        _assignment_url(project_id),
        json={"model_ids": [role_model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model_ids"] == [role_model["id"]]
    assert body["effective_model_ids"] == [role_model["id"]]
    assert body["effective_scope"] == "role"

    project_chain = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments"
    )
    assert project_chain.status_code == 200
    assert project_chain.json()["model_ids"] == [project_model["id"]]


async def test_member_cannot_change_role_assignment(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)

    response = await member.client.put(
        _assignment_url(project_id),
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "provider.manage"


async def test_unknown_role_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(_assignment_url(project_id, "unknown_role"))

    assert response.status_code == 404


async def test_role_assignment_of_foreign_project_is_not_found(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201
    foreign_workspace = other.json()["id"]
    project = await team.owner.client.post(
        f"/api/workspaces/{foreign_workspace}/projects",
        json={"name": "Foreign"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201

    response = await member.client.get(_assignment_url(str(project.json()["id"])))

    assert response.status_code == 404


async def test_provider_with_model_in_role_assignment_cannot_be_deleted(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]), "model-a")
    project_id = await _create_project(team)
    assigned = await team.owner.client.put(
        _assignment_url(project_id),
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert assigned.status_code == 200

    deleted = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert deleted.status_code == 409
    remaining = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}"
    )
    assert remaining.status_code == 200
    assert not await read_events(db_session, event_type="provider.deleted")


async def test_role_assignment_is_rejected_for_model_of_another_workspace(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _assignment_url(project_id),
        json={"model_ids": [str(uuid.uuid4())]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400
