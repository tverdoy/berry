"""Lock-free MVCC публикация событий: валидация, event_idempotency и pg_notify (v2, D10).

Событие публикуется в той же транзакции, что и изменение состояния: коммит и откат
охватывают и состояние, и журнал. Глобальная advisory-блокировка удалена: уникальность
ключа идемпотентности обеспечивается непартиционированной таблицей `event_idempotency`
с блокировкой ровно одного ключа, а упорядочивание чтения идёт по `(txid, seq)`.
"""

from __future__ import annotations

import json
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
from app.events.models import GLOBAL_WORKSPACE_SENTINEL, Event, EventIdempotency
from app.events.partitions import ensure_partition_for
from app.events.registry import validate_event

log = get_logger(__name__)

EVENT_NOTIFY_CHANNEL = "berry_events"
MAX_CORRELATION_ID_LENGTH = 64
VALID_ACTOR_TYPES = frozenset({"user", "agent", "system"})


@dataclass(frozen=True, slots=True)
class PublishResult:
    event: Event
    duplicate: bool = False
    payload_mismatch: bool = False


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


async def _resolve_scope_columns(
    session: AsyncSession,
    *,
    payload: dict[str, Any],
    project_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Извлекает индексируемые `project_id` и `task_id` для фильтрации `restricted`-проектов."""

    resolved_task = task_id or _parse_uuid(payload.get("task_id"))
    if resolved_task is None and payload.get("entity_type") == "task":
        resolved_task = _parse_uuid(payload.get("entity_id"))

    resolved_project = project_id or _parse_uuid(payload.get("project_id"))
    if resolved_project is None and payload.get("entity_type") == "project":
        resolved_project = _parse_uuid(payload.get("entity_id"))

    if resolved_project is None and resolved_task is not None:
        row = (
            await session.execute(
                text("SELECT project_id FROM tasks WHERE id = :task_id"),
                {"task_id": resolved_task},
            )
        ).first()
        if row is not None and row[0] is not None:
            resolved_project = _parse_uuid(row[0])

    if resolved_project is None:
        session_id = _parse_uuid(payload.get("session_id"))
        if session_id is None and payload.get("entity_type") == "agent_session":
            session_id = _parse_uuid(payload.get("entity_id"))
        if session_id is not None:
            row = (
                await session.execute(
                    text("SELECT project_id, task_id FROM agent_sessions WHERE id = :session_id"),
                    {"session_id": session_id},
                )
            ).first()
            if row is not None:
                if row[0] is not None:
                    resolved_project = _parse_uuid(row[0])
                if resolved_task is None and row[1] is not None:
                    resolved_task = _parse_uuid(row[1])

    return resolved_project, resolved_task


async def _load_existing_event(
    session: AsyncSession,
    *,
    workspace_key: uuid.UUID,
    idempotency_key: str,
) -> Event | None:
    idem = (
        await session.execute(
            select(EventIdempotency).where(
                EventIdempotency.workspace_key == workspace_key,
                EventIdempotency.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if idem is not None:
        existing = (
            await session.execute(
                select(Event).where(
                    Event.seq == idem.event_seq,
                    Event.retention_class == idem.retention_class,
                    Event.occurred_at == idem.occurred_at,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        return (
            await session.execute(select(Event).where(Event.id == idem.event_id).limit(1))
        ).scalar_one_or_none()
    return None


async def publish(
    session: AsyncSession,
    *,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str,
    workspace_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    actor: Actor | None = None,
    correlation_id: str | None = None,
    schema_version: int | None = None,
    occurred_at: datetime | None = None,
) -> PublishResult:
    """Публикует событие в текущей транзакции без глобального кластерного мьютекса.

    Повторная публикация с тем же `(workspace_id, idempotency_key)` не создаёт запись
    и возвращает первую запись с тем же идентификатором.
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
    if len(resolved_correlation_id) > MAX_CORRELATION_ID_LENGTH:
        raise ValidationError(
            f"correlation_id не должен превышать {MAX_CORRELATION_ID_LENGTH} символов"
        )

    if not idempotency_key:
        raise ValidationError("idempotency_key обязателен")

    occurred = occurred_at or datetime.now(UTC)
    if occurred.tzinfo is None:
        raise ValidationError("occurred_at должен содержать часовой пояс (UTC)")

    # Секреты не попадают в журнал: маскирование выполняется до вставки.
    safe_payload = redact(normalized)

    # При явной передаче occurred_at (исторические записи/тесты) проверяем наличие партиции.
    if occurred_at is not None:
        await ensure_partition_for(
            session, retention_class=definition.retention_class, occurred_at=occurred
        )

    resolved_project, resolved_task = await _resolve_scope_columns(
        session,
        payload=safe_payload,
        project_id=project_id,
        task_id=task_id,
    )

    workspace_key = workspace_id or GLOBAL_WORKSPACE_SENTINEL
    event_id = uuid.uuid4()
    notify_payload = str(workspace_id) if workspace_id is not None else "global"
    payload_json = json.dumps(safe_payload, ensure_ascii=False, default=str)

    # Одна CTE-операция: nextval + блокировка ключа идемпотентности + вставка в events + pg_notify.
    # При конфликте ключа идемпотентности INSERT в events и pg_notify не выполняются.
    row = (
        await session.execute(
            text(
                """
                WITH seq_val AS (
                    SELECT nextval('events_seq_seq'::regclass) AS seq
                ),
                idem AS (
                    INSERT INTO event_idempotency (
                        workspace_key, idempotency_key, event_id, event_seq,
                        retention_class, occurred_at
                    )
                    SELECT
                        :workspace_key, :idempotency_key, :event_id, seq_val.seq,
                        :retention_class, :occurred_at
                    FROM seq_val
                    ON CONFLICT (workspace_key, idempotency_key) DO NOTHING
                    RETURNING event_id, event_seq
                ),
                inserted AS (
                    INSERT INTO events (
                        id, seq, type, schema_version, workspace_id, project_id, task_id,
                        actor_type, actor_id, correlation_id, idempotency_key,
                        retention_class, payload, occurred_at
                    )
                    SELECT
                        idem.event_id, idem.event_seq, :type, :schema_version,
                        :workspace_id, :project_id, :task_id,
                        :actor_type, :actor_id, :correlation_id, :idempotency_key,
                        :retention_class, CAST(:payload AS jsonb), :occurred_at
                    FROM idem
                    RETURNING id, seq, txid, created_at
                )
                SELECT id, seq, txid, created_at, pg_notify(:channel, :notify_payload)
                FROM inserted
                """
            ),
            {
                "workspace_key": workspace_key,
                "idempotency_key": idempotency_key,
                "event_id": event_id,
                "retention_class": definition.retention_class,
                "occurred_at": occurred,
                "type": event_type,
                "schema_version": definition.schema_version,
                "workspace_id": workspace_id,
                "project_id": resolved_project,
                "task_id": resolved_task,
                "actor_type": resolved_actor.type,
                "actor_id": resolved_actor.id,
                "correlation_id": resolved_correlation_id,
                "payload": payload_json,
                "channel": EVENT_NOTIFY_CHANNEL,
                "notify_payload": notify_payload,
            },
        )
    ).first()

    if row is None:
        existing = await _load_existing_event(
            session, workspace_key=workspace_key, idempotency_key=idempotency_key
        )
        if existing is None:
            raise ValidationError("Запись идемпотентности указывает на удалённое событие")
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
        id=row[0],
        seq=int(row[1]),
        txid=int(row[2]),
        type=event_type,
        schema_version=definition.schema_version,
        workspace_id=workspace_id,
        project_id=resolved_project,
        task_id=resolved_task,
        actor_type=resolved_actor.type,
        actor_id=resolved_actor.id,
        correlation_id=resolved_correlation_id,
        idempotency_key=idempotency_key,
        retention_class=definition.retention_class,
        payload=safe_payload,
        occurred_at=occurred,
        created_at=row[3],
    )

    log.info(
        "event.published",
        event_type=event_type,
        event_id=str(event.id),
        txid=event.txid,
        seq=event.seq,
        schema_version=event.schema_version,
        retention_class=event.retention_class,
    )
    return PublishResult(event=event)
