"""Integration-тесты RBAC через API: роли, изоляция workspace, события чтения."""

from __future__ import annotations

import uuid

from app.identity.policy import get_project_for_actor
from app.identity.roles import Role
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    ClientFactory,
    create_team,
    csrf_headers,
    read_events,
)


async def test_viewer_cannot_create_project_and_denial_is_audited(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")

    response = await viewer.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Запрещено"},
        headers=csrf_headers(viewer.csrf),
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"

    denied = await read_events(db_session, event_type="identity.access_denied")
    assert len(denied) == 1
    assert denied[0].payload["action"] == "project.create"
    assert denied[0].payload["reason"] == "insufficient_role"
    assert denied[0].payload["role"] == Role.VIEWER.value
    assert denied[0].workspace_id == team.workspace_id


async def test_viewer_can_read_workspace(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")

    response = await viewer.client.get(f"/api/workspaces/{team.workspace_id}")

    assert response.status_code == 200
    assert response.json()["role"] == "viewer"


async def test_member_cannot_manage_members(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    invite = await member.client.post(
        f"/api/workspaces/{team.workspace_id}/invites",
        json={"role": "member"},
        headers=csrf_headers(member.csrf),
    )
    role_change = await member.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{team.owner.user_id}",
        json={"role": "viewer"},
        headers=csrf_headers(member.csrf),
    )

    assert invite.status_code == 403
    assert role_change.status_code == 403


async def test_admin_can_manage_members_and_projects(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("admin",))
    admin = team.by_role("admin")

    project = await admin.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Проект админа"},
        headers=csrf_headers(admin.csrf),
    )
    invite = await admin.client.post(
        f"/api/workspaces/{team.workspace_id}/invites",
        json={"role": "member"},
        headers=csrf_headers(admin.csrf),
    )

    assert project.status_code == 201
    assert invite.status_code == 201


async def test_admin_cannot_delete_workspace(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("admin",))
    admin = team.by_role("admin")

    response = await admin.client.delete(
        f"/api/workspaces/{team.workspace_id}", headers=csrf_headers(admin.csrf)
    )

    assert response.status_code == 403


async def test_foreign_workspace_is_not_revealed(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    created = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201
    foreign_workspace = uuid.UUID(created.json()["id"])

    response = await member.client.get(f"/api/workspaces/{foreign_workspace}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"

    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["reason"] == "not_a_member"
    assert denied[-1].payload["resource_id"] == str(foreign_workspace)


async def test_role_change_publishes_event_and_respects_owner_rules(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("admin", "member"))
    admin = team.by_role("admin")
    member = team.by_role("member")

    promote_to_owner = await admin.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        json={"role": "owner"},
        headers=csrf_headers(admin.csrf),
    )
    assert promote_to_owner.status_code == 403

    demote = await admin.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        json={"role": "viewer"},
        headers=csrf_headers(admin.csrf),
    )
    assert demote.status_code == 200
    assert demote.json()["role"] == "viewer"

    events = await read_events(db_session, event_type="identity.role_changed")
    assert len(events) == 1
    assert events[0].payload["previous_role"] == "member"
    assert events[0].payload["new_role"] == "viewer"
    assert events[0].payload["user_id"] == str(member.user_id)
    assert events[0].workspace_id == team.workspace_id


async def test_admin_cannot_demote_or_remove_owner(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("admin", "member"))
    owner = team.owner
    admin = team.by_role("admin")
    member = team.by_role("member")

    promote = await owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        json={"role": "owner"},
        headers=csrf_headers(owner.csrf),
    )
    assert promote.status_code == 200
    assert promote.json()["username"] == member.username
    assert promote.json()["role"] == "owner"

    demote = await admin.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        json={"role": "viewer"},
        headers=csrf_headers(admin.csrf),
    )
    remove = await admin.client.delete(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        headers=csrf_headers(admin.csrf),
    )

    assert demote.status_code == 403
    assert remove.status_code == 403


async def test_last_owner_cannot_be_removed(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))

    response = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/members/{team.owner.user_id}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409


async def test_restricted_project_is_visible_only_to_granted_members(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    created = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Секретный", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201
    project_id = uuid.UUID(created.json()["id"])

    from app.identity.models import Project
    from sqlalchemy import select

    project = (await db_session.execute(select(Project))).scalar_one()
    assert project.visibility == "restricted"

    assert (
        await get_project_for_actor(
            db_session,
            project_id=project_id,
            workspace_id=team.workspace_id,
            user_id=member.user_id,
            role=Role.MEMBER,
        )
        is None
    )
    assert (
        await get_project_for_actor(
            db_session,
            project_id=project_id,
            workspace_id=team.workspace_id,
            user_id=team.owner.user_id,
            role=Role.OWNER,
        )
        is not None
    )

    hidden = await member.client.get(f"/api/workspaces/{team.workspace_id}/projects/{project_id}")
    assert hidden.status_code == 404


async def test_events_api_isolates_workspaces(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    own = await member.client.get(f"/api/events?workspace_id={team.workspace_id}")
    assert own.status_code == 200
    assert own.json()
    assert all(item["workspace_id"] == str(team.workspace_id) for item in own.json())

    created = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201
    foreign_workspace = uuid.UUID(created.json()["id"])

    foreign = await member.client.get(f"/api/events?workspace_id={foreign_workspace}")
    assert foreign.status_code == 404


async def test_events_api_global_visibility(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    failed = await member.client.post(
        "/api/auth/login", json={"username": "nobody", "password": "wrong-password-value"}
    )
    assert failed.status_code == 401

    own_events = await member.client.get("/api/events")
    own_types = {item["type"] for item in own_events.json()}
    assert "identity.login_succeeded" in own_types
    assert "identity.login_failed" not in own_types

    owner_events = await team.owner.client.get("/api/events")
    owner_types = {item["type"] for item in owner_events.json()}
    assert "identity.login_failed" in owner_types
