"""Integration-тесты bootstrap первого пользователя и закрытой регистрации."""

from __future__ import annotations

from app.identity.models import Invite, Membership, User
from app.identity.roles import Role
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    csrf_headers,
    first_workspace_id,
    issue_invite,
    read_events,
    register,
)


async def test_bootstrap_creates_owner_and_workspace(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()

    csrf = await bootstrap_owner(client, username="Owner", workspace_name="Acme")

    assert csrf
    me = await client.get("/api/auth/me")
    assert me.status_code == 200
    body = me.json()
    assert body["user"]["username"] == "owner"
    assert body["workspaces"][0]["role"] == Role.OWNER.value

    membership = (await db_session.execute(select(Membership))).scalar_one()
    assert membership.role == Role.OWNER.value

    types = {event.type for event in await read_events(db_session)}
    assert "identity.bootstrap_completed" in types
    assert "workspace.created" in types


async def test_bootstrap_is_closed_after_first_user(client_factory: ClientFactory) -> None:
    first = await client_factory()
    await bootstrap_owner(first)

    second = await client_factory()
    response = await second.post(
        "/api/auth/bootstrap",
        json={"username": "second", "password": DEFAULT_PASSWORD, "workspace_name": "Other"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


async def test_bootstrap_status_reports_open_installation(client_factory: ClientFactory) -> None:
    client = await client_factory()

    open_before = await client.get("/api/auth/bootstrap/status")
    assert open_before.json()["open"] is True

    await bootstrap_owner(client)

    open_after = await client.get("/api/auth/bootstrap/status")
    assert open_after.json()["open"] is False


async def test_registration_without_invite_is_rejected(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    stranger = await client_factory()
    response = await stranger.post(
        "/api/auth/register",
        json={"invite_token": "", "username": "intruder", "password": DEFAULT_PASSWORD},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


async def test_registration_with_unknown_invite_is_rejected(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    stranger = await client_factory()
    response = await register(stranger, invite_token="unknown-token", username="intruder")

    assert response.status_code == 403


async def test_invite_registers_member_in_workspace(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf, role="member")

    member = await client_factory()
    response = await register(member, invite_token=str(invite["token"]), username="alice")

    assert response.status_code == 201
    assert response.json()["user"]["username"] == "alice"
    me = await member.get("/api/auth/me")
    assert me.json()["workspaces"][0]["workspace_id"] == str(workspace_id)
    assert me.json()["workspaces"][0]["role"] == "member"

    stored = (await db_session.execute(select(Invite))).scalar_one()
    assert stored.used_at is not None
    assert stored.used_by is not None

    accepted = await read_events(db_session, event_type="identity.invite_accepted")
    assert len(accepted) == 1
    assert accepted[0].payload["user_id"] == response.json()["user"]["id"]


async def test_invite_cannot_be_used_twice(client_factory: ClientFactory) -> None:
    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf)

    first = await client_factory()
    assert (
        await register(first, invite_token=str(invite["token"]), username="alice")
    ).status_code == 201

    second = await client_factory()
    response = await register(second, invite_token=str(invite["token"]), username="bob")

    assert response.status_code == 409


async def test_expired_invite_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf)

    stored = (await db_session.execute(select(Invite))).scalar_one()
    stored.expires_at = stored.expires_at.replace(year=stored.expires_at.year - 1)
    await db_session.commit()

    stranger = await client_factory()
    response = await register(stranger, invite_token=str(invite["token"]), username="late")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"


async def test_revoked_invite_is_rejected(client_factory: ClientFactory) -> None:
    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf)

    revoke = await owner.delete(
        f"/api/workspaces/{workspace_id}/invites/{invite['id']}",
        headers=csrf_headers(csrf),
    )
    assert revoke.status_code == 204

    stranger = await client_factory()
    response = await register(stranger, invite_token=str(invite["token"]), username="late")

    assert response.status_code == 409


async def test_password_is_never_stored_in_plaintext(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    user = (await db_session.execute(select(User))).scalar_one()
    assert user.password_hash.startswith("$argon2id$")
    assert DEFAULT_PASSWORD not in user.password_hash

    events = await read_events(db_session)
    assert DEFAULT_PASSWORD not in str([event.payload for event in events])
