"""Integration-тесты диагностики по correlation_id: логи, трейсы и события запроса."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from app.core.config import Settings
from app.core.logging import clear_log_buffer
from app.main import create_app
from app.observability.diagnostics import clear_span_buffer
from app.observability.tracing import configure_tracing

from tests.conftest import TEST_DATABASE_URL
from tests.helpers import (
    ClientFactory,
    bootstrap_owner,
    create_team,
    csrf_headers,
    first_workspace_id,
)

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="WARNING",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)


@pytest.fixture(scope="module", autouse=True)
def enable_tracing() -> None:
    configure_tracing(TRACED_SETTINGS)


@pytest_asyncio.fixture
async def traced_client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(TRACED_SETTINGS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


async def test_diagnostics_returns_logs_spans_and_events(
    traced_client: httpx.AsyncClient,
) -> None:
    clear_log_buffer()
    clear_span_buffer()
    csrf = await bootstrap_owner(traced_client)
    workspace_id = await first_workspace_id(traced_client)

    response = await traced_client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Проект"},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201
    correlation_id = response.headers["X-Correlation-ID"]

    diagnostics = await traced_client.get(f"/api/diagnostics/{correlation_id}")
    assert diagnostics.status_code == 200
    body = diagnostics.json()

    assert body["correlation_id"] == correlation_id
    assert body["logs"]
    assert all(record["correlation_id"] == correlation_id for record in body["logs"])
    assert body["trace_ids"]
    assert body["spans"]
    assert any(event["type"] == "project.created" for event in body["events"])
    assert all(event["correlation_id"] == correlation_id for event in body["events"])


async def test_diagnostics_of_unknown_correlation_id_is_empty(
    traced_client: httpx.AsyncClient,
) -> None:
    await bootstrap_owner(traced_client)

    response = await traced_client.get("/api/diagnostics/unknown-id")

    assert response.status_code == 200
    assert response.json() == {
        "correlation_id": "unknown-id",
        "trace_ids": [],
        "logs": [],
        "spans": [],
        "events": [],
    }


async def test_diagnostics_is_owner_only(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    response = await member.client.get("/api/diagnostics/any-id")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


async def test_diagnostics_requires_authentication(client_factory: ClientFactory) -> None:
    await bootstrap_owner(await client_factory())

    anonymous = await client_factory()
    response = await anonymous.get("/api/diagnostics/any-id")

    assert response.status_code == 401
