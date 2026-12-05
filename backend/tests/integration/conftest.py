"""Фикстуры HTTP-уровня для integration-тестов."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest_asyncio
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
