"""Метрики воркера по HTTP: Prometheus забирает их отдельным адресом (D8).

Воркер — отдельный процесс, а эндпоинт `/metrics` есть только у API: без собственного
адреса метрики пула ходов, задержки взятия задачи и доступности демона песочницы были бы
видны только в логах.

Эндпоинт не аутентифицирован и отдаёт только метрики процесса: публикуйте его во
внутренней сети, как и `/metrics` у API.
"""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.observability.metrics import render_worker_metrics

log = get_logger(__name__)

# Пути, которые сервер отдаёт: метрики процесса и живость воркера.
METRICS_PATH = "/metrics"
HEALTH_PATH = "/health/live"
READ_TIMEOUT_SECONDS = 5.0

_STATUS_OK = "HTTP/1.1 200 OK\r\n"
_STATUS_NOT_FOUND = "HTTP/1.1 404 Not Found\r\n"


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Отвечает на один HTTP-запрос: метрики процесса или живость воркера."""

    try:
        request = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"),
            timeout=READ_TIMEOUT_SECONDS,
        )
    except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        await _close(writer)
        return
    try:
        parts = request.split(b" ", 2)
        path = parts[1].decode("ascii", errors="replace").split("?", 1)[0] if len(parts) > 1 else ""
        if path == METRICS_PATH:
            body, content_type = render_worker_metrics()
            status = _STATUS_OK
        elif path == HEALTH_PATH:
            body = b'{"status":"ok"}'
            content_type = "application/json"
            status = _STATUS_OK
        else:
            body = b"not found"
            content_type = "text/plain; charset=utf-8"
            status = _STATUS_NOT_FOUND
        head = (
            f"{status}Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()
    except Exception:
        # Ошибка ответа не должна ронять сервер: клиент получит пустой ответ,
        # а причина попадёт в лог воркера.
        log.exception("worker.metrics_request_failed")
    finally:
        await _close(writer)


async def _close(writer: asyncio.StreamWriter) -> None:
    """Закрывает соединение: ошибка закрытия не влияет на работу воркера."""

    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):  # pragma: no cover - зависит от состояния сокета
        return


async def serve_metrics(host: str, port: int, stop: asyncio.Event) -> None:
    """Отдаёт метрики воркера по HTTP, пока не установлен сигнал остановки.

    Недоступный порт не останавливает воркер: метрики воркера просто не собираются,
    а в лог пишется предупреждение.
    """

    try:
        server = await asyncio.start_server(_handle, host, port)
    except OSError as exc:
        log.warning("worker.metrics_server_failed", host=host, port=port, error=str(exc))
        await stop.wait()
        return
    log.info("worker.metrics_server_started", host=host, port=port)
    async with server:
        await stop.wait()
    log.info("worker.metrics_server_stopped", host=host, port=port)
