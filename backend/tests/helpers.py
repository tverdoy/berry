"""Вспомогательные функции integration-тестов API."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

import httpx
from app.events.models import Event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_PASSWORD = "correct-horse-battery"

# Фабрика HTTP-клиентов: у каждого клиента своя корзина cookie.
ClientFactory = Callable[[], Awaitable[httpx.AsyncClient]]


def csrf_headers(csrf_token: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf_token}


async def bootstrap_owner(
    client: httpx.AsyncClient,
    *,
    username: str = "owner",
    workspace_name: str = "Acme",
    password: str = DEFAULT_PASSWORD,
) -> str:
    """Создаёт первого пользователя установки и возвращает CSRF-токен его сессии."""

    response = await client.post(
        "/api/auth/bootstrap",
        json={"username": username, "password": password, "workspace_name": workspace_name},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["csrf_token"])


async def login(
    client: httpx.AsyncClient, *, username: str, password: str = DEFAULT_PASSWORD
) -> str:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return str(response.json()["csrf_token"])


async def first_workspace_id(client: httpx.AsyncClient) -> uuid.UUID:
    response = await client.get("/api/auth/me")
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["workspaces"][0]["workspace_id"])


async def issue_invite(
    client: httpx.AsyncClient, *, workspace_id: uuid.UUID, csrf: str, role: str = "member"
) -> dict[str, object]:
    response = await client.post(
        f"/api/workspaces/{workspace_id}/invites",
        json={"role": role},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def register(
    client: httpx.AsyncClient,
    *,
    invite_token: str,
    username: str,
    password: str = DEFAULT_PASSWORD,
) -> httpx.Response:
    return await client.post(
        "/api/auth/register",
        json={"invite_token": invite_token, "username": username, "password": password},
    )


async def read_events(
    session: AsyncSession,
    *,
    event_type: str | None = None,
    types: Sequence[str] | None = None,
) -> list[Event]:
    stmt = select(Event).order_by(Event.seq)
    if event_type is not None:
        stmt = stmt.where(Event.type == event_type)
    if types is not None:
        stmt = stmt.where(Event.type.in_(list(types)))
    return list((await session.execute(stmt)).scalars().all())


@dataclass(slots=True)
class Member:
    client: httpx.AsyncClient
    csrf: str
    user_id: uuid.UUID
    username: str


@dataclass(slots=True)
class Team:
    owner: Member
    workspace_id: uuid.UUID
    members: dict[str, Member]

    def by_role(self, role: str) -> Member:
        return self.members[role]


async def create_team(
    client_factory: ClientFactory,
    *,
    roles: Sequence[str] = ("member", "viewer"),
    owner_username: str = "owner",
) -> Team:
    """Создаёт workspace с владельцем и участниками с указанными ролями."""

    owner_client = await client_factory()
    owner_csrf = await bootstrap_owner(owner_client, username=owner_username)
    workspace_id = await first_workspace_id(owner_client)
    owner_id = uuid.UUID((await owner_client.get("/api/auth/me")).json()["user"]["id"])
    members: dict[str, Member] = {}

    for index, role in enumerate(roles):
        invite = await issue_invite(
            owner_client, workspace_id=workspace_id, csrf=owner_csrf, role=role
        )
        username = f"{role}{index}"
        client = await client_factory()
        response = await register(client, invite_token=str(invite["token"]), username=username)
        assert response.status_code == 201, response.text
        body = response.json()
        members[role] = Member(
            client=client,
            csrf=str(body["csrf_token"]),
            user_id=uuid.UUID(body["user"]["id"]),
            username=username,
        )

    return Team(
        owner=Member(
            client=owner_client, csrf=owner_csrf, user_id=owner_id, username=owner_username
        ),
        workspace_id=workspace_id,
        members=members,
    )
