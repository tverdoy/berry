"""Integration-тесты чтения: диапазон, тип, изоляция и подписка с resume."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from app.events.models import Event
from app.events.publisher import publish
from app.events.reader import (
    EventScope,
    find_by_correlation_id,
    read_entity_history,
    read_range,
    resolve_seq,
    subscribe,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _publish_task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    key: str,
    entity_id: str = "task-1",
    occurred_at: datetime | None = None,
) -> Event:
    result = await publish(
        session,
        event_type="board.task_created",
        payload={"entity_id": entity_id, "title": f"Задача {entity_id}"},
        idempotency_key=key,
        workspace_id=workspace_id,
        occurred_at=occurred_at,
    )
    await session.commit()
    return result.event


async def test_read_range_filters_by_type_and_time(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    base = datetime.now(UTC)
    first = await _publish_task(
        db_session,
        workspace_id=workspace_id,
        key="k1",
        entity_id="task-1",
        occurred_at=base - timedelta(hours=2),
    )
    second = await _publish_task(
        db_session,
        workspace_id=workspace_id,
        key="k2",
        entity_id="task-2",
        occurred_at=base - timedelta(hours=1),
    )
    await publish(
        db_session,
        event_type="office.project_created",
        payload={"entity_id": "project-1", "name": "Проект"},
        idempotency_key="k3",
        workspace_id=workspace_id,
        occurred_at=base,
    )
    await db_session.commit()

    scope = EventScope(workspace_ids=frozenset({workspace_id}))
    tasks = await read_range(db_session, scope=scope, types=["board.task_created"])
    assert [event.id for event in tasks] == [first.id, second.id]

    recent = await read_range(db_session, scope=scope, since=base - timedelta(minutes=30))
    assert [event.type for event in recent] == ["office.project_created"]

    after_first = await read_range(db_session, scope=scope, after_seq=first.seq)
    assert [event.id for event in after_first] == [second.id, after_first[1].id]
    assert len(after_first) == 2


async def test_scope_isolates_workspaces(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    mine = uuid.uuid4()
    foreign = uuid.uuid4()
    own_event = await _publish_task(db_session, workspace_id=mine, key="own")
    await _publish_task(db_session, workspace_id=foreign, key="foreign")

    visible = await read_range(db_session, scope=EventScope(workspace_ids=frozenset({mine})))
    assert [event.id for event in visible] == [own_event.id]

    assert await read_range(db_session, scope=EventScope()) == []


async def test_global_events_are_visible_to_subject_and_owners(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    await publish(
        db_session,
        event_type="identity.login_failed",
        payload={"username": "alice", "reason": "invalid_credentials"},
        idempotency_key="login-1",
    )
    await db_session.commit()

    subject_scope = EventScope(global_actor_ids=frozenset({"user-1"}))
    owner_scope = EventScope(include_all_global=True)
    stranger_scope = EventScope(global_actor_ids=frozenset({"user-2"}))

    assert len(await read_range(db_session, scope=subject_scope)) == 1
    assert len(await read_range(db_session, scope=owner_scope)) == 1
    assert await read_range(db_session, scope=stranger_scope) == []


async def test_entity_history_is_ordered(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    await _publish_task(db_session, workspace_id=workspace_id, key="h1", entity_id="task-7")
    await _publish_task(db_session, workspace_id=workspace_id, key="h2", entity_id="task-7")
    await _publish_task(db_session, workspace_id=workspace_id, key="h3", entity_id="task-8")

    history = await read_entity_history(
        db_session,
        scope=EventScope(workspace_ids=frozenset({workspace_id})),
        entity_type="task",
        entity_id="task-7",
    )

    assert len(history) == 2
    assert [event.payload["entity_id"] for event in history] == ["task-7", "task-7"]
    assert history[0].seq < history[1].seq


async def test_correlation_lookup_and_resume_by_id(
    db_session: AsyncSession, event_types: None, request_context: None
) -> None:
    workspace_id = uuid.uuid4()
    event = await _publish_task(db_session, workspace_id=workspace_id, key="c1")
    scope = EventScope(workspace_ids=frozenset({workspace_id}))

    found = await find_by_correlation_id(
        db_session, scope=scope, correlation_id="test-correlation-id"
    )
    assert [item.id for item in found] == [event.id]

    assert await resolve_seq(db_session, event.id) == event.seq
    assert await resolve_seq(db_session, uuid.uuid4()) is None


async def test_subscription_resumes_without_loss_or_duplicates(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    event_types: None,
    request_context: None,
) -> None:
    workspace_id = uuid.uuid4()
    scope = EventScope(workspace_ids=frozenset({workspace_id}))
    published: list[Event] = []
    for index in range(5):
        published.append(
            await _publish_task(
                db_session, workspace_id=workspace_id, key=f"s{index}", entity_id=f"task-{index}"
            )
        )

    first_pass: list[Event] = []
    stream = subscribe(session_factory, scope=scope, after_seq=0, poll_interval=0.05)
    try:
        while len(first_pass) < 5:
            first_pass.append(await asyncio.wait_for(anext(stream), timeout=5))
    finally:
        await stream.aclose()

    assert [event.id for event in first_pass] == [event.id for event in published]
    last_seq = first_pass[-1].seq

    for index in range(5, 8):
        published.append(
            await _publish_task(
                db_session, workspace_id=workspace_id, key=f"s{index}", entity_id=f"task-{index}"
            )
        )

    second_pass: list[Event] = []
    resumed = subscribe(session_factory, scope=scope, after_seq=last_seq, poll_interval=0.05)
    try:
        while len(second_pass) < 3:
            second_pass.append(await asyncio.wait_for(anext(resumed), timeout=5))
    finally:
        await resumed.aclose()

    assert [event.id for event in second_pass] == [event.id for event in published[5:]]
    assert not {event.id for event in first_pass} & {event.id for event in second_pass}
