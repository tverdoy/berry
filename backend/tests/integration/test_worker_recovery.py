"""Integration-тесты восстановления после падения воркера и пересборки проекций."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.events.models import Event
from app.events.projections import catch_up, rebuild, workspace_activity_projection
from app.events.publisher import publish
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.models import STATUS_DONE, Job
from app.worker.queue import claim, enqueue, process_next
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PROJECTION = workspace_activity_projection


async def _publish_events(session: AsyncSession, workspace_id: uuid.UUID, count: int) -> None:
    for index in range(count):
        await publish(
            session,
            event_type="office.project_created",
            payload={"entity_id": f"p-{index}", "name": f"Проект {index}"},
            idempotency_key=f"recovery-{workspace_id}-{index}",
            workspace_id=workspace_id,
        )
    await session.commit()


async def _events_count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Event))).scalar_one())


async def test_job_with_expired_lease_is_reclaimed_and_completed(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    event_types: None,
    request_context: None,
) -> None:
    workspace_id = uuid.uuid4()
    await _publish_events(db_session, workspace_id, 3)
    events_before = await _events_count(db_session)

    job = await enqueue(
        db_session,
        type="projection.rebuild",
        payload={"projection": PROJECTION.name, "use_snapshot": False},
    )
    await db_session.commit()

    # Воркер берёт задачу и падает: lease остаётся просроченным.
    async with session_factory() as crashed:
        claimed = await claim(crashed, worker_id="crashed-worker")
        assert claimed is not None
        assert claimed.id == job.id
        await crashed.commit()

    await db_session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()

    # Здоровый воркер забирает просроченную задачу и выполняет её.
    assert await process_next("healthy-worker") is True

    async with session_factory() as check:
        row = await check.get(Job, job.id)
        assert row is not None
        assert row.status == STATUS_DONE
        assert row.attempts == 2
        assert await _events_count(check) == events_before
        state = await PROJECTION.read_state(check)

    assert len(state) == 1
    assert state[0]["workspace_key"] == str(workspace_id)
    assert state[0]["event_count"] == 3


async def test_repeated_catch_up_does_not_duplicate_events(
    db_session: AsyncSession,
    event_types: None,
    request_context: None,
) -> None:
    workspace_id = uuid.uuid4()
    await _publish_events(db_session, workspace_id, 3)
    events_before = await _events_count(db_session)

    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state_before = await PROJECTION.read_state(db_session)

    # Две задачи догоня подряд: вторая не должна применить события повторно.
    await enqueue(db_session, type="projection.catch_up")
    await enqueue(db_session, type="projection.catch_up")
    await db_session.commit()

    assert await process_next("worker-1") is True
    assert await process_next("worker-2") is True

    assert await _events_count(db_session) == events_before
    assert await PROJECTION.read_state(db_session) == state_before


async def test_rebuild_after_state_loss_matches_original(
    db_session: AsyncSession,
    event_types: None,
    request_context: None,
) -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    await _publish_events(db_session, first, 2)
    await _publish_events(db_session, second, 2)
    events_before = await _events_count(db_session)

    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state_before = await PROJECTION.read_state(db_session)
    assert len(state_before) == 2

    # Состояние проекции потеряно: пересборка с начала журнала восстанавливает его.
    await PROJECTION.reset(db_session)
    await db_session.commit()
    assert await PROJECTION.read_state(db_session) == []

    applied = await rebuild(db_session, PROJECTION, use_snapshot=False)
    await db_session.commit()

    assert applied == 4
    assert await PROJECTION.read_state(db_session) == state_before
    assert await _events_count(db_session) == events_before
