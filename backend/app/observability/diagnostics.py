"""Диагностика по correlation_id: спаны и trace-идентификаторы одного запроса.

Логи запроса складываются в кольцевой буфер в `app/core/logging.py`, спаны — сюда.
Буферы живут в процессе: при нескольких воркерах диагностика видит только текущий процесс,
поэтому в production логи и трейсы дополнительно отправляются во внешнюю систему.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from app.core.logging import json_safe, log_records

SPAN_BUFFER_SIZE = 2000

_span_buffer: deque[dict[str, Any]] = deque(maxlen=SPAN_BUFFER_SIZE)


class BufferSpanExporter(SpanExporter):
    """Экспортёр, который складывает спаны в кольцевой буфер для диагностики."""

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for span in spans:
            context = span.get_span_context()
            _span_buffer.append(
                {
                    "name": span.name,
                    "trace_id": f"{context.trace_id:032x}" if context else None,
                    "span_id": f"{context.span_id:016x}" if context else None,
                    "parent_span_id": (
                        f"{span.parent.span_id:016x}" if span.parent is not None else None
                    ),
                    "start_time_ns": span.start_time,
                    "end_time_ns": span.end_time,
                    "status": span.status.status_code.name,
                    "attributes": json_safe(dict(span.attributes or {})),
                }
            )
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def trace_ids_for(correlation_id: str) -> list[str]:
    """Trace-идентификаторы, встречающиеся в логах запроса."""

    return sorted(
        {
            str(record["trace_id"])
            for record in log_records(correlation_id)
            if record.get("trace_id")
        }
    )


def span_records(trace_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Спаны указанных трейсов в порядке завершения."""

    wanted = set(trace_ids)
    return [dict(span) for span in _span_buffer if span.get("trace_id") in wanted]


def clear_span_buffer() -> None:
    _span_buffer.clear()
