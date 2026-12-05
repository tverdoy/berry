"""Граница транзакции: запись видна другим соединениям до отправки ответа."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
from app.identity.models import Invite, Session
from app.main import create_app
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    csrf_headers,
    first_workspace_id,
    register,
)

ResponseStartCallback = Callable[[str], Awaitable[None]]


class ResponseStartProbe:
    """ASGI-обёртка: вызывает callback в момент отправки заголовков ответа.

    В этот момент клиент получает cookie и тело ответа, поэтому запись, сделанная запросом,
    обязана быть уже закоммиченной.
    """

    def __init__(self, app: ASGIApp, on_response_start: ResponseStartCallback) -> None:
        self.app = app
        self.on_response_start = on_response_start

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                await self.on_response_start(str(scope.get("path", "")))
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def _count_rows(
    session_factory: async_sessionmaker[AsyncSession], model: type[Session] | type[Invite]
) -> int:
    """Число строк в таблице на отдельном соединении: видны только закоммиченные записи."""

    async with session_factory() as probe:
        result = await probe.execute(select(func.count()).select_from(model))
        return int(result.scalar_one())


async def test_login_session_is_committed_before_response_is_sent(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Сессия входа видна другим соединениям в момент ответа: иначе следующий запрос даёт 401."""

    client = await client_factory()
    await bootstrap_owner(client)
    before = await _count_rows(session_factory, Session)
    observed: dict[str, int] = {}

    async def on_response_start(path: str) -> None:
        observed[path] = await _count_rows(session_factory, Session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ResponseStartProbe(create_app(), on_response_start)),
        base_url="http://testserver",
    ) as login_client:
        response = await login_client.post(
            "/api/auth/login", json={"username": "owner", "password": DEFAULT_PASSWORD}
        )

    assert response.status_code == 200
    assert observed == {"/api/auth/login": before + 1}


async def test_issued_invite_is_committed_before_response_is_sent(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Приглашение видно другому соединению в момент ответа: регистрация сразу после выпуска."""

    client = await client_factory()
    await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)
    before = await _count_rows(session_factory, Invite)
    observed: dict[str, int] = {}
    invite_path = f"/api/workspaces/{workspace_id}/invites"

    async def on_response_start(path: str) -> None:
        observed[path] = await _count_rows(session_factory, Invite)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ResponseStartProbe(create_app(), on_response_start)),
        base_url="http://testserver",
    ) as owner_client:
        login = await owner_client.post(
            "/api/auth/login", json={"username": "owner", "password": DEFAULT_PASSWORD}
        )
        assert login.status_code == 200
        csrf = str(login.json()["csrf_token"])
        invite = await owner_client.post(
            invite_path, json={"role": "member"}, headers=csrf_headers(csrf)
        )

    assert invite.status_code == 201
    assert observed[invite_path] == before + 1

    member = await client_factory()
    registered = await register(member, invite_token=str(invite.json()["token"]), username="member")
    assert registered.status_code == 201
