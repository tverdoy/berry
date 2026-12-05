"""HTTP-чтение журнала: история сущности и активность workspace с пометкой свежести."""

from __future__ import annotations

import uuid

from app.events.projections import catch_up, workspace_activity_projection
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, create_team, csrf_headers


async def test_entity_history_returns_ordered_events(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    owner = team.owner
    workspace_id = team.workspace_id

    created = await owner.client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Проект"},
        headers=csrf_headers(owner.csrf),
    )
    assert created.status_code == 201
    project_id = created.json()["id"]

    updated = await owner.client.patch(
        f"/api/workspaces/{workspace_id}/projects/{project_id}",
        json={"name": "Новое имя"},
        headers=csrf_headers(owner.csrf),
    )
    assert updated.status_code == 200

    response = await owner.client.get(
        f"/api/events/entities/project/{project_id}?workspace_id={workspace_id}"
    )

    assert response.status_code == 200
    events = response.json()
    assert [item["type"] for item in events] == ["project.created", "project.updated"]
    assert [item["seq"] for item in events] == sorted(item["seq"] for item in events)


async def test_entity_history_of_foreign_workspace_is_not_revealed(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    created = await team.owner.client.post(
        "/api/workspaces", json={"name": "Чужой"}, headers=csrf_headers(team.owner.csrf)
    )
    assert created.status_code == 201
    foreign_id = created.json()["id"]

    response = await member.client.get(
        f"/api/events/entities/project/{uuid.uuid4()}?workspace_id={foreign_id}"
    )

    assert response.status_code == 404


async def test_activity_marks_stale_projection_as_eventual(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    owner = team.owner
    workspace_id = team.workspace_id

    created = await owner.client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Проект"},
        headers=csrf_headers(owner.csrf),
    )
    assert created.status_code == 201

    stale = await owner.client.get(f"/api/workspaces/{workspace_id}/activity")
    assert stale.status_code == 200
    stale_body = stale.json()
    assert stale_body["consistency"] == "eventual"
    assert stale_body["lag_events"] >= 1
    assert stale_body["items"] == []

    await catch_up(db_session, workspace_activity_projection)
    await db_session.commit()

    fresh = await owner.client.get(f"/api/workspaces/{workspace_id}/activity")
    assert fresh.status_code == 200
    fresh_body = fresh.json()
    assert fresh_body["consistency"] == "current"
    assert fresh_body["lag_events"] == 0
    assert "project.created" in {item["event_type"] for item in fresh_body["items"]}


async def test_activity_of_foreign_workspace_is_not_revealed(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    created = await team.owner.client.post(
        "/api/workspaces", json={"name": "Чужой"}, headers=csrf_headers(team.owner.csrf)
    )
    assert created.status_code == 201

    response = await member.client.get(f"/api/workspaces/{created.json()['id']}/activity")

    assert response.status_code == 404
