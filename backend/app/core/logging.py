"""Структурные логи: JSON, контекст выполнения и редакция секретов."""

from __future__ import annotations

import logging
import sys
from collections import deque
from datetime import UTC, datetime
from typing import Any

import structlog

from app.core.config import Settings, get_settings
from app.core.context import get_context
from app.core.redaction import MASK, is_sensitive_key, redact

LOG_BUFFER_SIZE = 5000

# Кольцевой буфер последних записей: основа диагностики по correlation_id.
_log_buffer: deque[dict[str, Any]] = deque(maxlen=LOG_BUFFER_SIZE)


def json_safe(value: Any) -> Any:
    """Приводит значение к виду, пригодному для JSON-сериализации."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(item) for item in value]
    return str(value)


# Служебные ключи structlog для записей stdlib-логгеров: LogRecord не сериализуется.
_STRUCTLOG_META_KEYS = frozenset({"_record", "_from_structlog"})


def buffer_log_record(_: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Складывает запись в буфер диагностики.

    Процессор стоит после редакции секретов, поэтому в буфер не попадают пароли, токены
    и ключи провайдеров. Служебные поля structlog отбрасываются, значения приводятся
    к JSON-совместимому виду.
    """

    record = {
        key: json_safe(value)
        for key, value in event_dict.items()
        if key not in _STRUCTLOG_META_KEYS
    }
    record.setdefault("level", method_name)
    record.setdefault("buffered_at", datetime.now(UTC).isoformat())
    _log_buffer.append(record)
    return event_dict


def log_records(correlation_id: str) -> list[dict[str, Any]]:
    """Записи лога одного запроса."""

    return [
        dict(record) for record in _log_buffer if record.get("correlation_id") == correlation_id
    ]


def clear_log_buffer() -> None:
    _log_buffer.clear()


_SHARED_PROCESSORS: list[Any] = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
]


def inject_context(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Добавляет correlation_id, workspace_id и субъекта действия из контекста выполнения."""

    context = get_context()
    if context is not None:
        for key, value in context.as_log_fields().items():
            event_dict.setdefault(key, value)
    return event_dict


def redact_secrets(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Маскирует секреты до того, как запись попадёт в вывод.

    Проверяются и имена полей верхнего уровня, и значения: пароль в поле `password`
    маскируется, даже если его значение не похоже на секрет.
    """

    return {
        key: MASK if is_sensitive_key(key) else redact(value) for key, value in event_dict.items()
    }


def configure_logging(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    processors: list[Any] = [
        *_SHARED_PROCESSORS,
        inject_context,
        redact_secrets,
        buffer_log_record,
    ]
    renderer: Any
    if settings.log_format == "json":
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=processors,
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine", "alembic"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True

    structlog.configure(
        processors=[
            *processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
