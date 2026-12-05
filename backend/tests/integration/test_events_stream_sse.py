"""Integration-тест подписки SSE на реальном HTTP-сервере.

httpx.ASGITransport буферизует ответ целиком, поэтому бесконечный поток проверяется
через uvicorn: так проверяется настоящий путь клиент -> сервер, включая Last-Event-ID.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from typing import Any, cast

import httpx
import pytest_asyncio
import uvicorn
from app.core.db import get_engine
from app.main import create_app

from tests.helpers import DEFAULT_PASSWORD, ClientFactory, create_team, csrf_headers


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def live_server() -> AsyncIterator[str]:
    """Поднимает API на свободном порту на время теста."""

    port = _free_port()
    config = uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, log_level="warning", lifespan="off"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def _collect(
    client: httpx.AsyncClient,
    *,
    url: str,
    headers: dict[str, str],
    limit: int,
    wait_seconds: float,
) -> list[dict[str, object]]:
    collected: list[dict[str, object]] = []

    async def read() -> None:
        async with client.stream("GET", url, headers=headers) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    collected.append(json.loads(line[6:]))
                    if len(collected) >= limit:
                        return

    try:
        await asyncio.wait_for(read(), timeout=wait_seconds)
    except TimeoutError:
        pass
    return collected


async def test_sse_stream_resumes_from_last_event_id(
    client_factory: ClientFactory, live_server: str
) -> None:
    team = await create_team(client_factory, roles=("member",))
    owner = team.owner

    for index in range(2):
        created = await owner.client.post(
            f"/api/workspaces/{team.workspace_id}/projects",
            json={"name": f"Проект {index}"},
            headers=csrf_headers(owner.csrf),
        )
        assert created.status_code == 201

    url = f"/api/events/stream?workspace_id={team.workspace_id}"

    async with httpx.AsyncClient(base_url=live_server) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": owner.username, "password": DEFAULT_PASSWORD},
        )
        assert login.status_code == 200

        first = await _collect(client, url=url, headers={}, limit=2, wait_seconds=15)
        assert len(first) >= 2
        last_seq = max(int(str(item["seq"])) for item in first)

        created = await owner.client.post(
            f"/api/workspaces/{team.workspace_id}/projects",
            json={"name": "После resume"},
            headers=csrf_headers(owner.csrf),
        )
        assert created.status_code == 201

        resumed = await _collect(
            client,
            url=url,
            headers={"Last-Event-ID": str(last_seq)},
            limit=1,
            wait_seconds=15,
        )

    assert len(resumed) >= 1
    assert int(str(resumed[0]["seq"])) > last_seq
    assert all(int(str(item["seq"])) > last_seq for item in resumed)


async def test_stream_does_not_hold_pooled_connection(
    client_factory: ClientFactory, live_server: str
) -> None:
    """Открытый поток не удерживает соединение пула: иначе подписчики исчерпывают пул."""

    team = await create_team(client_factory, roles=("member",))
    pool = cast(Any, get_engine().pool)
    url = f"/api/events/stream?workspace_id={team.workspace_id}"

    async with httpx.AsyncClient(base_url=live_server) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": team.owner.username, "password": DEFAULT_PASSWORD},
        )
        assert login.status_code == 200

        async with client.stream("GET", url) as response:
            assert response.status_code == 200
            for _ in range(40):
                if pool.checkedout() == 0:
                    break
                await asyncio.sleep(0.05)

            assert pool.checkedout() == 0
