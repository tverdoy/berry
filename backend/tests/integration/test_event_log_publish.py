"""Integration-тесты публикации: транзакционность, идемпотентность, редакция секретов."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.core.context import Actor, context_scope
from app.core.errors import ValidationError
from app.core.redaction import MASK
from app.events.models import Event
from app.events.publisher import publish
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Event))).scalar_one())


async def test_publish_persists_all_required_fields(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    occurred_at = datetime.now(UTC) - timedelta(minutes=5)

    result = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="key-1",
        workspace_id=workspace_id,
        occurred_at=occurred_at,
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.seq >= 1
    assert stored.occurred_at == occurred_at
    assert stored.workspace_id == workspace_id
    assert stored.actor_type == "user"
    assert stored.actor_id == "user-1"
    assert stored.type == "board.task_created"
    assert stored.schema_version == 1
    assert stored.correlation_id == "test-correlation-id"
    assert stored.idempotency_key == "key-1"
    assert stored.retention_class == "default"
    assert stored.payload == {"entity_type": "task", "entity_id": "task-1", "title": "Задача"}


async def test_rollback_drops_event(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="key-rollback",
        workspace_id=uuid.uuid4(),
    )
    await db_session.rollback()

    assert await _count(db_session) == 0


async def test_repeated_publish_returns_first_event(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    first = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="key-dup",
        workspace_id=workspace_id,
    )
    second = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="key-dup",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    assert second.duplicate is True
    assert second.payload_mismatch is False
    assert second.event.id == first.event.id
    assert await _count(db_session) == 1


async def test_same_key_in_another_workspace_creates_new_event(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    first = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="shared-key",
        workspace_id=uuid.uuid4(),
    )
    second = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-2", "title": "Другая задача"},
        idempotency_key="shared-key",
        workspace_id=uuid.uuid4(),
    )
    await db_session.commit()

    assert second.duplicate is False
    assert second.event.id != first.event.id
    assert await _count(db_session) == 2


async def test_duplicate_with_different_payload_is_flagged(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="key-mismatch",
        workspace_id=workspace_id,
    )
    second = await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Другое название"},
        idempotency_key="key-mismatch",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    assert second.duplicate is True
    assert second.payload_mismatch is True
    assert await _count(db_session) == 1


async def test_secrets_are_redacted_in_payload(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    result = await publish(
        db_session,
        event_type="test.provider_configured",
        payload={"entity_id": "provider-1", "api_key": "sk-super-secret-value"},
        idempotency_key="key-secret",
        workspace_id=uuid.uuid4(),
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.payload["api_key"] == MASK
    assert "sk-super-secret-value" not in str(stored.payload)


async def test_publish_without_actor_is_rejected(
    db_session: AsyncSession, event_types: None
) -> None:
    with pytest.raises(ValidationError, match="субъект"):
        await publish(
            db_session,
            event_type="board.task_created",
            payload={"entity_id": "task-1", "title": "Задача"},
            idempotency_key="key-no-actor",
            workspace_id=uuid.uuid4(),
        )


async def test_publish_without_correlation_id_is_rejected(
    db_session: AsyncSession, event_types: None
) -> None:
    with pytest.raises(ValidationError, match="correlation_id"):
        await publish(
            db_session,
            event_type="board.task_created",
            payload={"entity_id": "task-1", "title": "Задача"},
            idempotency_key="key-no-correlation",
            workspace_id=uuid.uuid4(),
            actor=Actor(type="user", id="user-1"),
        )


async def test_global_access_event_is_published_without_workspace(
    db_session: AsyncSession, event_types: None
) -> None:
    with context_scope(correlation_id="corr-login", actor=Actor(type="system", id="auth")):
        result = await publish(
            db_session,
            event_type="identity.login_failed",
            payload={"username": "alice", "reason": "invalid_credentials"},
            idempotency_key="login-failed-1",
        )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.workspace_id is None
    assert stored.retention_class == "audit"
    assert stored.actor_type == "system"


async def test_seq_is_monotonic_in_publication_order(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    seqs: list[int] = []
    for index in range(5):
        result = await publish(
            db_session,
            event_type="board.task_created",
            payload={"entity_id": f"task-{index}", "title": f"Задача {index}"},
            idempotency_key=f"key-{index}",
            workspace_id=workspace_id,
        )
        seqs.append(result.event.seq)
    await db_session.commit()

    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
