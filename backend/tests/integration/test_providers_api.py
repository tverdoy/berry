"""Integration-тесты API провайдеров: права, изоляция, ключ только в маске."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.connection import ConnectionCheck
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"


async def _create_provider(
    team: Team, *, name: str = "OpenAI", workspace_id: uuid.UUID | None = None
) -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{workspace_id or team.workspace_id}/providers",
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


async def _create_model(team: Team, provider_id: str, model_id: str = "gpt-4o") -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider_id}/models",
        json={
            "model_id": model_id,
            "display_name": model_id,
            "context_window": 128000,
            "max_output_tokens": 4096,
            "input_price_per_million": "2.50",
            "output_price_per_million": "10.00",
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def test_owner_creates_provider_and_gets_only_the_mask(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())

    provider = await _create_provider(team)

    assert provider["key_mask"].endswith(API_KEY[-4:])
    assert API_KEY not in str(provider)
    assert "encrypted_key" not in provider

    created = await read_events(db_session, event_type="provider.created")
    assert len(created) == 1
    assert API_KEY not in str(created[0].payload)
    assert created[0].payload["base_url"] == BASE_URL


async def test_update_publishes_changed_fields_without_the_key(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)

    response = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        json={"api_key": "sk-live-rotated-9999"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200
    assert response.json()["key_mask"].endswith("9999")
    assert "sk-live-rotated-9999" not in response.text

    updated = await read_events(db_session, event_type="provider.updated")
    assert len(updated) == 1
    assert updated[0].payload["changed_fields"] == ["api_key"]
    assert "sk-live-rotated-9999" not in str(updated[0].payload)


async def test_member_cannot_manage_providers_and_denial_is_audited(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    response = await member.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Forbidden",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "provider.manage"


async def test_viewer_reads_providers_without_keys(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    await _create_provider(team)
    viewer = team.by_role("viewer")

    response = await viewer.client.get(f"/api/workspaces/{team.workspace_id}/providers")

    assert response.status_code == 200
    assert response.json()[0]["name"] == "OpenAI"
    assert API_KEY not in response.text
    assert "encrypted_key" not in response.text


async def test_provider_of_foreign_workspace_is_not_revealed(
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
    foreign_workspace = uuid.UUID(other.json()["id"])
    provider = await _create_provider(team, name="Foreign", workspace_id=foreign_workspace)

    response = await member.client.get(
        f"/api/workspaces/{foreign_workspace}/providers/{provider['id']}"
    )

    assert response.status_code == 404


async def test_duplicate_provider_name_conflicts(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    await _create_provider(team)

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409


async def test_unknown_provider_type_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Custom",
            "type": "custom_llm",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_private_base_url_is_rejected(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = await create_team(client_factory, roles=())

    async def private_resolve(host: str) -> list[str]:
        return ["10.0.0.5"]

    monkeypatch.setattr("app.agent.urls.resolve_host", private_resolve)

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Internal",
            "type": "openai_compatible",
            "base_url": "https://provider.internal/v1",
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_delete_provider_in_use_conflicts(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))

    assigned = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert assigned.status_code == 200

    response = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409
    remaining = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}"
    )
    assert remaining.status_code == 200


async def test_unused_provider_is_deleted_with_its_models(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    await _create_model(team, str(provider["id"]))

    response = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 204
    assert await read_events(db_session, event_type="provider.deleted")


async def test_model_update_and_delete(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))

    updated = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/models/{model['id']}",
        json={"enabled": False, "display_name": "GPT-4o mini"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert updated.status_code == 200
    assert updated.json()["enabled"] is False
    assert updated.json()["display_name"] == "GPT-4o mini"
    assert updated.json()["input_price_per_million"] == 2.5

    deleted = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/models/{model['id']}",
        headers=csrf_headers(team.owner.csrf),
    )
    assert deleted.status_code == 204


async def test_project_assignment_overrides_workspace_chain(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    workspace_model = await _create_model(team, str(provider["id"]), "model-a")
    project_model = await _create_model(team, str(provider["id"]), "model-b")

    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201
    project_id = project.json()["id"]

    workspace_chain = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [workspace_model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    project_chain = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments",
        json={"model_ids": [project_model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert workspace_chain.status_code == 200
    assert project_chain.status_code == 200
    assert project_chain.json()["model_ids"] == [project_model["id"]]
    assert project_chain.json()["effective_model_ids"] == [project_model["id"]]

    effective = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments"
    )
    assert effective.json()["effective_model_ids"] == [project_model["id"]]

    events = await read_events(db_session, event_type="model.assignment_updated")
    assert len(events) == 2
    assert events[0].payload["scope"] == "workspace"
    assert events[1].payload["scope"] == "project"
    assert events[1].payload["previous_model_ids"] == []


async def test_project_without_assignment_inherits_workspace_chain(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))
    await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(team.owner.csrf),
    )

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project.json()['id']}/model-assignments"
    )

    assert response.status_code == 200
    assert response.json()["model_ids"] == []
    assert response.json()["effective_model_ids"] == [model["id"]]


async def test_chain_longer_than_five_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [str(uuid.uuid4()) for _ in range(6)]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_connection_check_returns_error_type_without_the_key(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = await create_team(client_factory, roles=("member",))
    provider = await _create_provider(team)
    member = team.by_role("member")

    async def fake_check(**kwargs: object) -> ConnectionCheck:
        return ConnectionCheck(ok=False, error="provider_auth")

    monkeypatch.setattr("app.api.routes.providers.check_connection", fake_check)

    denied = await member.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/check",
        headers=csrf_headers(member.csrf),
    )
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/check",
        headers=csrf_headers(team.owner.csrf),
    )

    assert denied.status_code == 403
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": "provider_auth"}
    assert API_KEY not in response.text
