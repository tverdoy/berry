"""Трассировка OpenTelemetry: запросы, обращения к БД, фоновые задачи и внешние вызовы."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.trace import Span, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app import __version__
from app.core.config import Settings, get_settings
from app.observability.diagnostics import BufferSpanExporter

_PROVIDER: TracerProvider | None = None
_INSTRUMENTED = False
_PROPAGATOR = TraceContextTextMapPropagator()


def _instrument_libraries() -> None:
    """Инструментирует БД и внешние вызовы: спаны SQL-запросов и HTTP-клиентов."""

    global _INSTRUMENTED
    if _INSTRUMENTED:
        return

    from importlib.util import find_spec

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    # Инструментаторы не типизированы: вызовы помечены явно.
    SQLAlchemyInstrumentor().instrument()  # type: ignore[no-untyped-call]
    if find_spec("httpx") is not None:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()  # type: ignore[no-untyped-call]
    _INSTRUMENTED = True


def configure_tracing(
    settings: Settings | None = None, *, exporter: SpanExporter | None = None
) -> None:
    """Настраивает провайдер трассировки и инструментацию библиотек.

    Провайдер создаётся один раз: повторный вызов игнорируется. `exporter` передаётся
    в тестах; спаны всегда складываются в буфер диагностики.
    """

    global _PROVIDER
    settings = settings or get_settings()
    if not settings.otel_enabled or _PROVIDER is not None:
        return

    resource = Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": __version__,
            "deployment.environment": settings.environment,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(BufferSpanExporter()))
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif settings.otel_exporter_otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint),
                max_queue_size=2048,
                schedule_delay_millis=2000,
            )
        )

    trace.set_tracer_provider(provider)
    _PROVIDER = provider
    _instrument_libraries()


def get_tracer(name: str = "berry") -> Tracer:
    return trace.get_tracer(name, __version__)


def get_current_trace_id() -> str | None:
    span = trace.get_current_span()
    context = span.get_span_context()
    if not context.is_valid:
        return None
    return f"{context.trace_id:032x}"


def inject_trace_context() -> dict[str, str]:
    """Сериализует текущий контекст трассировки для передачи в фоновую задачу."""

    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    return carrier


def extract_trace_context(carrier: dict[str, str]) -> Any:
    """Восстанавливает контекст трассировки, сохранённый в фоновой задаче."""

    return _PROPAGATOR.extract(carrier)


@contextmanager
def start_span(
    name: str,
    *,
    context: Any | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span]:
    tracer = get_tracer()
    with tracer.start_as_current_span(name, context=context, attributes=attributes) as span:
        yield span


# Спан попытки ноды движка workflow: в атрибутах только тип, ключ ноды и номер попытки,
# содержимое плана, payload и промпт в спаны не попадают (D14).
WORKFLOW_NODE_SPAN = "workflow.node"


@contextmanager
def start_workflow_node_span(*, node_type: str, node_key: str, attempt: int) -> Iterator[Span]:
    with start_span(
        WORKFLOW_NODE_SPAN,
        attributes={
            "workflow.node_type": node_type,
            "workflow.node_key": node_key,
            "workflow.attempt": attempt,
        },
    ) as span:
        yield span


# Спан анализа COO: в атрибутах только проект и источник запуска, содержимое метрик,
# находок и тексты IMP в спаны не попадают (D16).
COO_ANALYSIS_SPAN = "coo.analysis"


@contextmanager
def start_coo_analysis_span(*, project_id: str, trigger: str) -> Iterator[Span]:
    with start_span(
        COO_ANALYSIS_SPAN,
        attributes={
            "coo.project_id": project_id,
            "coo.trigger": trigger,
        },
    ) as span:
        yield span


# Phase 6: доставка события в поток поверхностей (D15).
SURFACE_STREAM_SPAN = "surface.stream"


@contextmanager
def surface_stream_span(*, event_type: str) -> Iterator[Span]:
    """Спан доставки события потока поверхностей: только тип события (D15).

    Payload события в атрибуты не попадает: в спанах остаются тип и служебные
    значения, а тексты задач, вопросов, ответов и содержимое артефактов — нет.
    """

    with start_span(SURFACE_STREAM_SPAN, attributes={"surface.event_type": event_type}) as span:
        yield span


def shutdown_tracing() -> None:
    global _PROVIDER
    if _PROVIDER is not None:
        _PROVIDER.shutdown()
        _PROVIDER = None
