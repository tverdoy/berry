"""Наблюдаемость вызовов моделей: метрики, span и отсутствие текста, ключей и пользователей."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from app.agent.adapters import Done, TextDelta, Usage
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.models import TURN_SUCCEEDED
from app.agent.runtime import execute_turn
from app.core.config import Settings
from app.observability.diagnostics import clear_span_buffer, span_records
from app.observability.metrics import render_worker_metrics
from app.observability.tracing import configure_tracing, start_span
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    TEST_API_KEY,
    Fail,
    ModelSpec,
    RecordingFactory,
    ScriptedAdapter,
    prepare_turn,
)
from tests.conftest import TEST_DATABASE_URL
from tests.helpers import ClientFactory

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="WARNING",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)
METRICS_URL = "https://metrics.example.com/v1"
FALLBACK_URL = "https://fallback.example.com/v1"


@pytest.fixture(scope="module", autouse=True)
def enable_tracing() -> None:
    """Включает трассировку для модуля: провайдер создаётся один раз на процесс."""

    configure_tracing(TRACED_SETTINGS)


async def test_model_call_metrics_and_span_do_not_leak_content(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    client_factory: ClientFactory,
) -> None:
    clear_span_buffer()
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=METRICS_URL,
                input_price=Decimal("3"),
                output_price=Decimal("15"),
            )
        ],
        content="секретный вопрос пользователя",
    )
    adapter = ScriptedAdapter(
        [TextDelta("секретный ответ модели"), Usage(1000, 200, 100), Done("stop")]
    )

    with start_span("turn") as turn_span:
        span_context = turn_span.get_span_context()
        trace_id = f"{span_context.trace_id:032x}"
        turn_span_id = f"{span_context.span_id:016x}"
        result = await execute_turn(
            turn_id=setup.turn_id,
            job_id=setup.job_id,
            factory=RecordingFactory({METRICS_URL: adapter}),
        )

    assert result == TURN_SUCCEEDED
    body = render_worker_metrics()[0].decode("utf-8")
    for series in (
        "agent_model_calls_total",
        "agent_model_call_duration_seconds",
        "agent_tokens_total",
        "agent_cost_total",
        "agent_turns_total",
        "agent_turn_duration_seconds",
    ):
        assert series in body, series
    assert 'result="success"' in body
    assert 'direction="input"' in body
    assert 'currency="USD"' in body
    assert "секретный" not in body
    assert TEST_API_KEY not in body

    spans = span_records([trace_id])
    model_span = next(span for span in spans if span["name"] == "model.call")
    assert model_span["parent_span_id"] == turn_span_id
    attributes = model_span["attributes"]
    assert attributes["provider_type"] == "openai_compatible"
    assert attributes["model"] == "gpt-4o-mini"
    assert attributes["result"] == "success"
    assert attributes["input_tokens"] == 1000
    assert "секретный" not in str(attributes)
    assert TEST_API_KEY not in str(attributes)


async def test_fallback_and_failed_call_are_counted(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    client_factory: ClientFactory,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(base_url=METRICS_URL, model_id="first"),
            ModelSpec(base_url=FALLBACK_URL, model_id="second"),
        ],
    )
    factory = RecordingFactory(
        {
            METRICS_URL: ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))]),
            FALLBACK_URL: ScriptedAdapter([TextDelta("ответ"), Done("stop")]),
        }
    )

    assert await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, factory=factory) == (
        TURN_SUCCEEDED
    )

    body = render_worker_metrics()[0].decode("utf-8")
    assert "agent_fallbacks_total{" in body
    assert 'model="first"' in body
    assert 'result="error"' in body
