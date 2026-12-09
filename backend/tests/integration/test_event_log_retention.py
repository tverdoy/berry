"""Integration-тесты политики удержания: сроки, класс аудита и целостность проекций."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.coo.events import register_coo_events
from app.events.models import Event
from app.events.projections import catch_up, rebuild, workspace_activity_projection
from app.events.publisher import publish
from app.events.retention import apply_retention
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

PROJECTION = workspace_activity_projection


async def _publish(
    session: AsyncSession,
    *,
    key: str,
    event_type: str = "board.task_created",
    payload: dict[str, str] | None = None,
    workspace_id: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
) -> Event:
    result = await publish(
        session,
        event_type=event_type,
        payload=payload or {"entity_id": key, "title": "Задача"},
        idempotency_key=key,
        workspace_id=workspace_id if workspace_id is not None else uuid.uuid4(),
        occurred_at=occurred_at,
    )
    await session.commit()
    return result.event


async def _remaining(session: AsyncSession) -> list[str]:
    rows = (
        (await session.execute(select(Event.idempotency_key).order_by(Event.seq))).scalars().all()
    )
    return list(rows)


async def test_retention_deletes_expired_and_keeps_audit(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    now = datetime.now(UTC)
    await _publish(db_session, key="recent", occurred_at=now - timedelta(days=1))
    await _publish(db_session, key="expired", occurred_at=now - timedelta(days=120))
    await _publish(
        db_session,
        key="audit-young",
        event_type="identity.login_failed",
        payload={"username": "alice", "reason": "invalid_credentials"},
        workspace_id=None,
        occurred_at=now - timedelta(days=200),
    )
    await _publish(
        db_session,
        key="audit-expired",
        event_type="identity.login_failed",
        payload={"username": "bob", "reason": "invalid_credentials"},
        workspace_id=None,
        occurred_at=now - timedelta(days=400),
    )

    result = await apply_retention(db_session, now=now, projections=[])
    await db_session.commit()

    assert result.deleted == 2
    assert result.boundary_seq is None
    assert await _remaining(db_session) == ["recent", "audit-young"]


async def test_retention_protects_events_required_by_projections(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    now = datetime.now(UTC)
    workspace_id = uuid.uuid4()
    for index in range(3):
        await _publish(
            db_session,
            key=f"old-{index}",
            workspace_id=workspace_id,
            occurred_at=now - timedelta(days=200),
        )
    await _publish(db_session, key="fresh", workspace_id=workspace_id, occurred_at=now)

    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state_before = await PROJECTION.read_state(db_session)

    result = await apply_retention(db_session, now=now, projections=[PROJECTION])
    await db_session.commit()

    assert result.deleted == 3
    assert result.boundary_seq is not None
    assert await _remaining(db_session) == ["fresh"]

    state_after = await PROJECTION.read_state(db_session)
    assert state_after == state_before

    await rebuild(db_session, PROJECTION, use_snapshot=True)
    await db_session.commit()
    assert await PROJECTION.read_state(db_session) == state_before


async def test_retention_keeps_events_above_projection_boundary(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    now = datetime.now(UTC)
    workspace_id = uuid.uuid4()
    # Два просроченных месяца: первый полностью потреблён проекцией (отсоединяется),
    # второй содержит неприменённое событие (защищён целиком на уровне партиции).
    await _publish(
        db_session, key="consumed", workspace_id=workspace_id, occurred_at=now - timedelta(days=240)
    )
    await catch_up(db_session, PROJECTION)
    await db_session.commit()

    await _publish(
        db_session,
        key="not-consumed",
        workspace_id=workspace_id,
        occurred_at=now - timedelta(days=180),
    )
    result = await apply_retention(db_session, now=now, projections=[PROJECTION])
    await db_session.commit()

    assert result.deleted == 1
    assert result.protected_by_projections == 1
    assert await _remaining(db_session) == ["not-consumed"]


async def test_journal_stays_append_only_after_retention(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    now = datetime.now(UTC)
    await _publish(db_session, key="kept", occurred_at=now)
    await apply_retention(db_session, now=now, projections=[])
    await db_session.commit()

    from sqlalchemy import delete
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError):
        await db_session.execute(delete(Event))
    await db_session.rollback()

    count = (await db_session.execute(select(func.count()).select_from(Event))).scalar_one()
    assert count == 1


async def test_retention_deletes_metrics_class_by_its_own_deadline(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    """События класса metrics живут по своему сроку и не попадают под срок default (D10)."""

    register_coo_events()
    now = datetime.now(UTC)
    workspace_id = uuid.uuid4()
    payload = {
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(uuid.uuid4()),
        "window_start": (now - timedelta(days=2)).isoformat(),
        "window_end": (now - timedelta(days=1)).isoformat(),
        "status": "succeeded",
        "trigger": "periodic",
        "consistency": "current",
    }
    for key, age in (("metrics-fresh", 200), ("metrics-expired", 400)):
        await publish(
            db_session,
            event_type="coo.analysis_finished",
            payload={**payload, "entity_id": key},
            idempotency_key=key,
            workspace_id=workspace_id,
            occurred_at=now - timedelta(days=age),
        )
        await db_session.commit()

    await _publish(db_session, key="default-expired", occurred_at=now - timedelta(days=200))
    await _publish(
        db_session,
        key="audit-young",
        event_type="identity.login_failed",
        payload={"username": "alice", "reason": "invalid_credentials"},
        workspace_id=None,
        occurred_at=now - timedelta(days=200),
    )

    result = await apply_retention(db_session, now=now, projections=[])
    await db_session.commit()

    assert result.deleted == 2
    assert await _remaining(db_session) == ["metrics-fresh", "audit-young"]
