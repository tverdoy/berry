"""Middleware запроса: контекст выполнения, корреляция, метрики и лог запроса."""

from __future__ import annotations

import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.context import RequestContext, new_correlation_id, reset_context, set_context
from app.core.logging import get_logger
from app.core.redaction import redact_path
from app.observability.metrics import record_http_request
from app.observability.tracing import get_current_trace_id

log = get_logger(__name__)

CORRELATION_HEADER = "x-correlation-id"
MAX_CORRELATION_ID_LENGTH = 64
UNMATCHED_ROUTE = "<unmatched>"


def _sanitize_correlation_id(raw: str | None) -> str:
    """Очищает и усекает входящий X-Correlation-ID до 64 печатных символов."""

    if not raw:
        return new_correlation_id()
    cleaned = "".join(ch for ch in raw.strip() if 32 <= ord(ch) < 127)
    if not cleaned:
        return new_correlation_id()
    return cleaned[:MAX_CORRELATION_ID_LENGTH]


def _route_path(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    # Неизвестный маршрут: сырой путь нельзя брать как label метрики — он неограниченно
    # расширяет регистр Prometheus и может содержать секрет.
    return UNMATCHED_ROUTE


class RequestContextMiddleware:
    """Устанавливает контекст выполнения на время обработки запроса.

    Работает как чистый ASGI-middleware, поэтому contextvars, установленные здесь,
    видны обработчикам, зависимостям и фоновым задачам этого запроса.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        correlation_id = _sanitize_correlation_id(headers.get(CORRELATION_HEADER))
        token = set_context(RequestContext(correlation_id=correlation_id))
        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                response_headers = MutableHeaders(scope=message)
                response_headers.append("X-Correlation-ID", correlation_id)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            log.exception(
                "http.request.failed",
                method=scope.get("method"),
                path=redact_path(str(scope.get("path"))),
            )
            raise
        finally:
            duration = time.perf_counter() - started
            path = _route_path(scope)
            method = str(scope.get("method", "GET"))
            record_http_request(method=method, path=path, status=status_code, duration=duration)
            log.info(
                "http.request",
                method=method,
                path=redact_path(str(scope.get("path"))),
                route=path,
                status=status_code,
                duration_ms=round(duration * 1000, 2),
                trace_id=get_current_trace_id(),
            )
            reset_context(token)
