"""Integration-тесты аудита действий доступа: события для всех операций доступа."""

from __future__ import annotations

import time
import uuid

from app.core.context import Actor
from app.events.publisher import publish
from app.identity.audit import publish_audit
from app.identity.events import ACCESS_DENIED
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    create_team,
    csrf_headers,
    first_workspace_id,
    issue_invite,
    read_events,
)

AUDIT_TYPES = (
    "identity.login_succeeded",
    "identity.login_failed",
    "identity.logout",
    "identity.session_revoked",
    "identity.access_denied",
    "identity.role_changed",
    "identity.invite_issued",
    "identity.invite_revoked",
    "identity.token_issued",
    "identity.token_revoked",
    "identity.membership_removed",
    "identity.login_blocked",
    "identity.invite_accepted",
    "identity.bootstrap_completed",
)


async def test_all_access_actions_are_audited(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    owner = team.owner
    member = team.by_role("member")
    workspace_id = team.workspace_id

    # Неудачная попытка входа.
    await member.client.post(
        "/api/auth/login", json={"username": "owner", "password": "wrong-password-value"}
    )

    # Отказ в доступе: member не управляет участниками.
    denied = await member.client.post(
        f"/api/workspaces/{workspace_id}/invites",
        json={"role": "member"},
        headers=csrf_headers(member.csrf),
    )
    assert denied.status_code == 403

    # Выпуск и отзыв приглашения.
    invite = await issue_invite(owner.client, workspace_id=workspace_id, csrf=owner.csrf)
    revoked = await owner.client.delete(
        f"/api/workspaces/{workspace_id}/invites/{invite['id']}",
        headers=csrf_headers(owner.csrf),
    )
    assert revoked.status_code == 204

    # Изменение роли.
    role_change = await owner.client.patch(
        f"/api/workspaces/{workspace_id}/members/{member.user_id}",
        json={"role": "viewer"},
        headers=csrf_headers(owner.csrf),
    )
    assert role_change.status_code == 200

    # Выпуск и отзыв токена.
    issued = await owner.client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["workspaces:read"]},
        headers=csrf_headers(owner.csrf),
    )
    assert issued.status_code == 201
    token_revoked = await owner.client.delete(
        f"/api/tokens/{issued.json()['id']}", headers=csrf_headers(owner.csrf)
    )
    assert token_revoked.status_code == 204

    # Отзыв сессии участника администратором.
    sessions = await owner.client.get(f"/api/workspaces/{workspace_id}/sessions")
    target = next(item for item in sessions.json() if item["username"] == member.username)
    session_revoked = await owner.client.delete(
        f"/api/workspaces/{workspace_id}/sessions/{target['id']}",
        headers=csrf_headers(owner.csrf),
    )
    assert session_revoked.status_code == 204

    # Блокировка входа: серия неудачных попыток из нового источника.
    blocked_client = await client_factory()
    for _ in range(5):
        await blocked_client.post(
            "/api/auth/login", json={"username": "owner", "password": "wrong-password-value"}
        )
    blocked = await blocked_client.post(
        "/api/auth/login", json={"username": "owner", "password": DEFAULT_PASSWORD}
    )
    assert blocked.status_code == 429

    # Удаление участника из workspace.
    removed = await owner.client.delete(
        f"/api/workspaces/{workspace_id}/members/{member.user_id}",
        headers=csrf_headers(owner.csrf),
    )
    assert removed.status_code == 204

    # Выход владельца.
    logout = await owner.client.post("/api/auth/logout", headers=csrf_headers(owner.csrf))
    assert logout.status_code == 200

    events = await read_events(db_session)
    types = {event.type for event in events}
    for expected in AUDIT_TYPES:
        assert expected in types, expected

    audit_events = [event for event in events if event.type in AUDIT_TYPES]
    assert all(event.retention_class == "audit" for event in audit_events)

    # Секреты не попадают в события аудита.
    assert DEFAULT_PASSWORD not in str([event.payload for event in events])


async def test_audit_publication_does_not_block_on_concurrent_publish(
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
) -> None:
    """Без глобальной advisory-блокировки параллельный аудит не ждёт другие транзакции."""

    async with session_factory() as holder:
        await publish(
            holder,
            event_type=ACCESS_DENIED,
            payload={
                "action": "workspace.read",
                "resource_type": "workspace",
                "reason": "other_tx_in_flight",
            },
            idempotency_key=f"concurrent-holder-{uuid.uuid4()}",
            actor=Actor(type="user", id=str(uuid.uuid4())),
        )
        started = time.monotonic()

        await publish_audit(
            event_type=ACCESS_DENIED,
            payload={
                "action": "workspace.read",
                "resource_type": "workspace",
                "reason": "independent_audit",
            },
            actor=Actor(type="user", id=str(uuid.uuid4())),
        )

        assert time.monotonic() - started < 2.0
        await holder.rollback()


async def test_role_change_event_contains_actor_and_roles(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    response = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        json={"role": "admin"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 200

    events = await read_events(db_session, event_type="identity.role_changed")
    assert len(events) == 1
    event = events[0]
    assert event.actor_id == str(team.owner.user_id)
    assert event.payload["user_id"] == str(member.user_id)
    assert event.payload["previous_role"] == "member"
    assert event.payload["new_role"] == "admin"


async def test_login_events_contain_source(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    events = await read_events(db_session, event_type="identity.login_succeeded")
    assert len(events) == 1
    assert events[0].payload["source"]
    assert events[0].correlation_id
    assert events[0].workspace_id is None


async def test_workspace_events_are_readable_by_members(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    response = await member.client.get(f"/api/events?workspace_id={team.workspace_id}")

    assert response.status_code == 200
    types = {item["type"] for item in response.json()}
    assert "workspace.created" in types
    assert "identity.invite_accepted" in types


async def test_bootstrap_workspace_is_created_for_first_user(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()
    await bootstrap_owner(client, workspace_name="Первый")

    workspace_id = await first_workspace_id(client)
    response = await client.get(f"/api/workspaces/{workspace_id}")

    assert response.status_code == 200
    assert response.json()["name"] == "Первый"
    assert response.json()["role"] == "owner"
