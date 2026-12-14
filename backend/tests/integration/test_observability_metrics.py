"""Integration-тесты метрик Prometheus: латентность, коды ответа, ошибки, задачи, ресурсы."""

from __future__ import annotations

from app.observability.metrics import record_http_request, render_worker_metrics
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.queue import enqueue, process_next
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory

API_EXPECTED_SERIES = (
    "http_requests_total",
    "http_request_duration_seconds",
    "http_errors_total",
    "process_cpu_seconds_total",
    "process_resident_memory_bytes",
)
WORKER_EXPECTED_SERIES = (
    "background_jobs_total",
    "background_job_duration_seconds",
    "process_cpu_seconds_total",
    "process_resident_memory_bytes",
)


async def test_metrics_endpoint_exposes_expected_series(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await client.get("/health/live")

    response = await client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for series in API_EXPECTED_SERIES:
        assert series in body, series
    assert "http_requests_total{" in body
    assert 'method="GET"' in body
    assert 'path="/health/live"' in body

    worker_body = render_worker_metrics()[0].decode("utf-8")
    for series in WORKER_EXPECTED_SERIES:
        assert series in worker_body, series


async def test_error_counter_and_latency_are_recorded(client_factory: ClientFactory) -> None:
    client = await client_factory()

    record_http_request(method="GET", path="/boom", status=500, duration=0.25)
    body = (await client.get("/metrics")).text

    assert 'http_errors_total{method="GET",path="/boom",status="500"} 1.0' in body
    assert 'http_request_duration_seconds_count{method="GET",path="/boom"} 1.0' in body


async def test_background_job_metrics_are_recorded(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    await client_factory()
    await enqueue(db_session, type="noop")
    await db_session.commit()

    assert await process_next("metrics-worker") is True

    body = render_worker_metrics()[0].decode("utf-8")
    assert 'background_jobs_total{result="success",type="noop"} 1.0' in body
    assert 'background_job_duration_seconds_count{type="noop"} 1.0' in body


async def test_failed_job_is_counted_as_failure(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    await enqueue(db_session, type="unknown.job", max_attempts=1)
    await db_session.commit()

    assert await process_next("metrics-worker") is True

    body = render_worker_metrics()[0].decode("utf-8")
    assert 'background_jobs_total{result="failure",type="unknown.job"} 1.0' in body
