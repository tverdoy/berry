"""Фикстуры HTTP-уровня для integration-тестов."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator

import httpx
import pytest_asyncio
import uvicorn
from app.main import create_app

from tests.helpers import ClientFactory


@pytest_asyncio.fixture
async def client_factory() -> AsyncIterator[ClientFactory]:
    """Фабрика HTTP-клиентов: у каждого клиента своя корзина cookie."""

    clients: list[httpx.AsyncClient] = []

    async def make() -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()),
            base_url="http://testserver",
        )
        clients.append(client)
        return client

    yield make

    for client in clients:
        await client.aclose()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def live_server() -> AsyncIterator[str]:
    """Поднимает API на свободном порту на время теста.

    httpx.ASGITransport буферизует ответ целиком, поэтому бесконечный поток SSE проверяется
    через uvicorn: так виден настоящий путь клиент -> сервер, включая Last-Event-ID.
    """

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


async def read_sse_frames(
    client: httpx.AsyncClient,
    *,
    url: str,
    headers: dict[str, str] | None = None,
    limit: int,
    wait_seconds: float,
) -> list[dict[str, object]]:
    """Читает кадры SSE до `limit` или до истечения `wait_seconds`.

    Возврат до накопления `limit` кадров означает обрыв соединения клиентом: следующий
    вызов с `Last-Event-ID` продолжает поток.
    """

    collected: list[dict[str, object]] = []

    async def read() -> None:
        async with client.stream("GET", url, headers=headers or {}) as response:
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
