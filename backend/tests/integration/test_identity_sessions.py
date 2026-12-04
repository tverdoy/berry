"""Integration-тесты входа, выхода, серверных сессий, httpOnly-cookie и CSRF."""

from __future__ import annotations

from app.identity.models import LoginAttempt, Session, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    create_team,
    csrf_headers,
    first_workspace_id,
    login,
)


async def test_login_sets_httponly_session_cookie(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    response = await fresh.post(
        "/api/auth/login", json={"username": "owner", "password": DEFAULT_PASSWORD}
    )

    assert response.status_code == 200
    set_cookie = response.headers.get_list("set-cookie")
    session_cookie = next(item for item in set_cookie if item.startswith("berry_session="))
    csrf_cookie = next(item for item in set_cookie if item.startswith("berry_csrf="))
    assert "HttpOnly" in session_cookie
    assert "HttpOnly" not in csrf_cookie
    assert "SameSite=lax" in session_cookie

    me = await fresh.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["username"] == "owner"


async def test_invalid_credentials_are_rejected_without_disclosure(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    wrong_password = await fresh.post(
        "/api/auth/login", json={"username": "owner", "password": "wrong-password-value"}
    )
    unknown_user = await fresh.post(
        "/api/auth/login", json={"username": "nobody", "password": "wrong-password-value"}
    )

    assert wrong_password.status_code == 401
    assert unknown_user.status_code == 401
    assert wrong_password.json()["error"]["message"] == unknown_user.json()["error"]["message"]


async def test_logout_invalidates_session(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)

    logout = await client.post("/api/auth/logout", headers=csrf_headers(csrf))
    assert logout.status_code == 200

    after = await client.get("/api/auth/me")
    assert after.status_code == 401

    row = (await db_session.execute(select(Session))).scalar_one()
    assert row.revoked_at is not None


async def test_mutating_request_without_csrf_token_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)

    response = await client.post(
        f"/api/workspaces/{workspace_id}/projects", json={"name": "Без CSRF"}
    )

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Недействительный CSRF-токен"
    assert (await db_session.execute(select(User))).scalars().all()


async def test_mutating_request_with_csrf_token_succeeds(client_factory: ClientFactory) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)

    response = await client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "С CSRF"},
        headers=csrf_headers(csrf),
    )

    assert response.status_code == 201


async def test_admin_can_revoke_member_session(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    sessions = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/sessions")
    assert sessions.status_code == 200
    target = next(item for item in sessions.json() if item["username"] == member.username)

    revoked = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/sessions/{target['id']}",
        headers=csrf_headers(team.owner.csrf),
    )
    assert revoked.status_code == 204

    after = await member.client.get("/api/auth/me")
    assert after.status_code == 401


async def test_user_can_revoke_own_session(client_factory: ClientFactory) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)

    sessions = await client.get(f"/api/workspaces/{workspace_id}/sessions")
    assert sessions.status_code == 200
    own = next(item for item in sessions.json() if item["username"] == "owner")

    response = await client.delete(f"/api/auth/sessions/{own['id']}", headers=csrf_headers(csrf))

    assert response.status_code == 204
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_expired_session_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    row = (await db_session.execute(select(Session))).scalar_one()
    row.expires_at = row.expires_at.replace(year=row.expires_at.year - 1)
    await db_session.commit()

    response = await client.get("/api/auth/me")

    assert response.status_code == 401


async def test_login_attempts_are_recorded(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    await fresh.post(
        "/api/auth/login", json={"username": "owner", "password": "wrong-password-value"}
    )

    attempts = (await db_session.execute(select(LoginAttempt))).scalars().all()
    assert len(attempts) == 1
    assert attempts[0].succeeded is False
    assert attempts[0].username == "owner"

    await login(fresh, username="owner")
    assert (await fresh.get("/api/auth/me")).status_code == 200


async def test_session_cookie_is_not_accepted_as_bearer(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    raw = client.cookies.get("berry_session")
    assert raw is not None

    api = await client_factory()
    response = await api.get("/api/auth/me", headers={"Authorization": f"Bearer {raw}"})

    assert response.status_code == 401


async def test_client_without_cookies_is_unauthenticated(client_factory: ClientFactory) -> None:
    await bootstrap_owner(await client_factory())

    anonymous = await client_factory()
    response = await anonymous.get("/api/auth/me")

    assert response.status_code == 401
