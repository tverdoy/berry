"""Integration-тесты трассировки: контекст в БД, фоновых задачах и внешних вызовах."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
import uvicorn
from app.core.config import Settings
from app.core.context import Actor, context_scope
from app.main import create_app
from app.observability.diagnostics import clear_span_buffer, span_records, trace_ids_for
from app.observability.tracing import (
    COO_ANALYSIS_SPAN,
    configure_tracing,
    start_coo_analysis_span,
    start_span,
)
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.queue import enqueue, process_next
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import TEST_DATABASE_URL

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="WARNING",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)


@pytest.fixture(scope="module", autouse=True)
def enable_tracing() -> None:
    """Включает трассировку для модуля: провайдер создаётся один раз на процесс."""

    configure_tracing(TRACED_SETTINGS)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def external_server() -> AsyncIterator[str]:
    """Локальный HTTP-сервер: инструментация httpx работает только с настоящим транспортом."""

    from fastapi import FastAPI

    # Нативная телеметрия FastAPI отключена: она несовместима с opentelemetry-api 1.46.
    ping_app = FastAPI(telemetry={"tracing": False, "metrics": False, "logs": False})

    @ping_app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    port = _free_port()
    config = uvicorn.Config(
        ping_app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"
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


@pytest_asyncio.fixture
async def traced_client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(TRACED_SETTINGS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


def test_coo_analysis_span_carries_project_and_trigger() -> None:
    """Спан анализа COO несёт только проект и источник запуска (D16)."""

    clear_span_buffer()

    with start_coo_analysis_span(project_id="project-1", trigger="manual") as span:
        trace_id = f"{span.get_span_context().trace_id:032x}"

    spans = span_records([trace_id])
    coo_span = next(span for span in spans if span["name"] == COO_ANALYSIS_SPAN)
    assert coo_span["attributes"]["coo.project_id"] == "project-1"
    assert coo_span["attributes"]["coo.trigger"] == "manual"


async def test_background_job_shares_trace_with_request(db_session: AsyncSession) -> None:
    clear_span_buffer()

    with start_span("request") as request_span:
        request_trace_id = f"{request_span.get_span_context().trace_id:032x}"
        with context_scope(correlation_id="corr-trace", actor=Actor(type="user", id="user-1")):
            job = await enqueue(db_session, type="noop")
            await db_session.commit()

    assert job.traceparent is not None
    assert await process_next("trace-worker") is True

    spans = span_records([request_trace_id])
    job_span = next(span for span in spans if span["name"] == "job noop")
    assert job_span["trace_id"] == request_trace_id
    assert job_span["parent_span_id"] is not None


async def test_db_and_external_calls_are_spans_of_request_trace(
    db_session: AsyncSession, external_server: str
) -> None:
    clear_span_buffer()

    with start_span("request") as request_span:
        trace_id = f"{request_span.get_span_context().trace_id:032x}"
        await db_session.execute(text("SELECT 1"))
        async with httpx.AsyncClient(base_url=external_server) as client:
            response = await client.get("/ping")

    assert response.status_code == 200
    names = {span["name"] for span in span_records([trace_id])}
    assert any("SELECT" in name.upper() for name in names)
    assert any("GET" in name.upper() for name in names)


async def test_http_request_creates_trace_with_db_spans(traced_client: httpx.AsyncClient) -> None:
    clear_span_buffer()

    response = await traced_client.get("/api/auth/bootstrap/status")
    assert response.status_code == 200

    trace_ids = trace_ids_for(response.headers["X-Correlation-ID"])
    assert trace_ids
    spans = span_records(trace_ids)
    assert spans
    assert any(span["name"].startswith("GET") for span in spans)
    assert any("SELECT" in span["name"].upper() for span in spans)
