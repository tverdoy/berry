"""Публикация событий аудита для операций, которые завершаются отказом.

Событие отказа должно сохраниться, даже если запрос завершился ошибкой, поэтому оно
публикуется в отдельной транзакции. Ошибка публикации не маскирует исходный отказ:
она пишется в структурный лог, который сам является частью аудита.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

from app.core.context import Actor
from app.core.db import session_scope
from app.core.logging import get_logger
from app.events.publisher import publish

log = get_logger(__name__)

# Ожидание advisory-блокировки журнала в отдельной транзакции аудита ограничено: если
# транзакция запроса уже держит блокировку (событие опубликовано до отказа), лучше
# потерять событие с записью в лог, чем заблокировать API до бесконечности.
AUDIT_LOCK_TIMEOUT = "2s"


def audit_key(event_type: str) -> str:
    """Ключ идемпотентности для разовой попытки: каждая попытка — отдельное событие."""

    return f"{event_type}:{uuid.uuid4()}"


async def publish_audit(
    *,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None = None,
    workspace_id: uuid.UUID | None = None,
    actor: Actor | None = None,
) -> None:
    """Публикует событие аудита в независимой транзакции.

    Отказ в доступе должен сохраниться, даже если запрос завершился ошибкой, поэтому
    событие пишется отдельной транзакцией. Правило для маршрутов: проверка прав должна
    выполняться до публикации событий запроса — иначе аудит ждёт блокировку журнала,
    которую держит сам запрос.
    """

    try:
        async with session_scope() as session:
            await session.execute(text(f"SET LOCAL lock_timeout = '{AUDIT_LOCK_TIMEOUT}'"))
            await publish(
                session,
                event_type=event_type,
                payload=payload,
                idempotency_key=idempotency_key or audit_key(event_type),
                workspace_id=workspace_id,
                actor=actor,
            )
    except Exception:
        log.error("audit.publish_failed", event_type=event_type, exc_info=True)
