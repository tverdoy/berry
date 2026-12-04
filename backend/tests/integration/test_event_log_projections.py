"""Integration-тесты проекций: постепенное применение и пересборка дают одно состояние."""

from __future__ import annotations

import uuid

from app.events.projections import (
    catch_up,
    get_checkpoint,
    rebuild,
    snapshot_projection,
    workspace_activity_projection,
)
from app.events.publisher import publish
from sqlalchemy.ext.asyncio import AsyncSession

PROJECTION = workspace_activity_projection


async def _publish_mix(session: AsyncSession) -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    await publish(
        session,
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Задача"},
        idempotency_key="p1",
        workspace_id=first,
    )
    await publish(
        session,
        event_type="board.task_created",
        payload={"entity_id": "task-2", "title": "Задача"},
        idempotency_key="p2",
        workspace_id=first,
    )
    await publish(
        session,
        event_type="office.project_created",
        payload={"entity_id": "project-1", "name": "Проект"},
        idempotency_key="p3",
        workspace_id=second,
    )
    await publish(
        session,
        event_type="identity.login_failed",
        payload={"username": "alice", "reason": "invalid_credentials"},
        idempotency_key="p4",
    )
    await session.commit()


async def test_incremental_application_matches_rebuild(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    await _publish_mix(db_session)

    applied = await catch_up(db_session, PROJECTION)
    await db_session.commit()
    incremental_state = await PROJECTION.read_state(db_session)
    checkpoint = await get_checkpoint(db_session, PROJECTION.name)

    assert applied == 4
    assert checkpoint > 0
    assert len(incremental_state) == 3

    rebuilt = await rebuild(db_session, PROJECTION, use_snapshot=False)
    await db_session.commit()
    rebuilt_state = await PROJECTION.read_state(db_session)

    assert rebuilt == 4
    assert rebuilt_state == incremental_state


async def test_projection_catches_up_with_new_events(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    await _publish_mix(db_session)
    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    before = await PROJECTION.read_state(db_session)

    await publish(
        db_session,
        event_type="board.task_created",
        payload={"entity_id": "task-3", "title": "Новая задача"},
        idempotency_key="p5",
        workspace_id=uuid.UUID(before[0]["workspace_key"]),
    )
    await db_session.commit()

    applied = await catch_up(db_session, PROJECTION)
    await db_session.commit()
    after = await PROJECTION.read_state(db_session)

    assert applied == 1
    assert after != before


async def test_snapshot_round_trip_restores_state(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    await _publish_mix(db_session)
    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state = await PROJECTION.read_state(db_session)

    base_seq = await snapshot_projection(db_session, PROJECTION)
    await db_session.commit()
    assert base_seq > 0

    await PROJECTION.reset(db_session)
    assert await PROJECTION.read_state(db_session) == []

    restored = await rebuild(db_session, PROJECTION, use_snapshot=True)
    await db_session.commit()

    assert restored == 0
    assert await PROJECTION.read_state(db_session) == state
