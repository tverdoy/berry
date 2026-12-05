"""Integration-тест подписки SSE на реальном HTTP-сервере.

httpx.ASGITransport буферизует ответ целиком, поэтому бесконечный поток проверяется
через uvicorn: так проверяется настоящий путь клиент -> сервер, включая Last-Event-ID.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import httpx
from app.core.db import get_engine

from tests.helpers import DEFAULT_PASSWORD, ClientFactory, create_team, csrf_headers
from tests.integration.conftest import read_sse_frames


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

        first = await read_sse_frames(client, url=url, limit=2, wait_seconds=15)
        assert len(first) >= 2
        last_seq = max(int(str(item["seq"])) for item in first)

        created = await owner.client.post(
            f"/api/workspaces/{team.workspace_id}/projects",
            json={"name": "После resume"},
            headers=csrf_headers(owner.csrf),
        )
        assert created.status_code == 201

        resumed = await read_sse_frames(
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
