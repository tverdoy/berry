"""Публикация событий: валидация, идемпотентность и вставка в транзакции вызывающего.

Событие публикуется в той же транзакции, что и изменение состояния: коммит и откат
охватывают и состояние, и журнал.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import Actor, get_actor, get_correlation_id
from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.core.redaction import redact
from app.events.models import Event
from app.events.registry import validate_event

log = get_logger(__name__)

# Фиксированный ключ advisory-блокировки журнала (ASCII 'berrylog').
EVENT_LOG_LOCK_KEY = 0x62657272796C6F67

VALID_ACTOR_TYPES = frozenset({"user", "agent", "system"})


@dataclass(frozen=True, slots=True)
class PublishResult:
    event: Event
    duplicate: bool = False
    payload_mismatch: bool = False


async def publish(
    session: AsyncSession,
    *,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str,
    workspace_id: uuid.UUID | None = None,
    actor: Actor | None = None,
    correlation_id: str | None = None,
    schema_version: int | None = None,
    occurred_at: datetime | None = None,
) -> PublishResult:
    """Публикует событие в текущей транзакции.

    Повторная публикация с тем же ключом идемпотентности не создаёт запись и возвращает
    первую запись с тем же идентификатором.
    """

    definition, normalized = validate_event(
        event_type=event_type,
        payload=payload,
        schema_version=schema_version,
        workspace_id=workspace_id,
    )

    resolved_actor = actor or get_actor()
    if resolved_actor is None:
        raise ValidationError("Не определён субъект действия: событие публикуется без actor")
    if resolved_actor.type not in VALID_ACTOR_TYPES:
        raise ValidationError(f"Недопустимый тип субъекта: {resolved_actor.type}")

    resolved_correlation_id = correlation_id or get_correlation_id()
    if not resolved_correlation_id:
        raise ValidationError(
            "Не определён correlation_id: событие публикуется вне контекста выполнения"
        )

    if not idempotency_key:
        raise ValidationError("idempotency_key обязателен")

    occurred = occurred_at or datetime.now(UTC)
    if occurred.tzinfo is None:
        raise ValidationError("occurred_at должен содержать часовой пояс (UTC)")

    # Секреты не попадают в журнал: маскирование выполняется до вставки.
    safe_payload = redact(normalized)

    # Порядок seq совпадает с порядком коммитов: блокировка держится до конца транзакции.
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": EVENT_LOG_LOCK_KEY})

    existing = (
        await session.execute(
            select(Event).where(
                Event.workspace_id == workspace_id,
                Event.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        mismatch = existing.type != event_type or existing.payload != safe_payload
        log.info(
            "event.duplicate",
            event_type=event_type,
            event_id=str(existing.id),
            idempotency_key=idempotency_key,
            payload_mismatch=mismatch,
        )
        return PublishResult(event=existing, duplicate=True, payload_mismatch=mismatch)

    event = Event(
        type=event_type,
        schema_version=definition.schema_version,
        workspace_id=workspace_id,
        actor_type=resolved_actor.type,
        actor_id=resolved_actor.id,
        correlation_id=resolved_correlation_id,
        idempotency_key=idempotency_key,
        retention_class=definition.retention_class,
        payload=safe_payload,
        occurred_at=occurred,
    )
    session.add(event)
    await session.flush()
    log.info(
        "event.published",
        event_type=event_type,
        event_id=str(event.id),
        seq=event.seq,
        schema_version=event.schema_version,
        retention_class=event.retention_class,
    )
    return PublishResult(event=event)
