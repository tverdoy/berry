"""Проекция метрик COO: корзины из журнала, ожидание человека и пересборка."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import app.coo
import app.office
import app.workflow  # noqa: F401 - регистрация типов событий движка
from app.coo.metrics import MetricSeries, read_series
from app.coo.models import CooObservation
from app.coo.projection import coo_metrics_projection
from app.events.projections import catch_up, rebuild
from app.events.publisher import publish
from app.office.models import Task
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PROJECTION = coo_metrics_projection
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


async def _publish(
    session: AsyncSession,
    *,
    event_type: str,
    payload: dict[str, Any],
    workspace_id: uuid.UUID,
    key: str,
    occurred_at: datetime = NOW,
) -> None:
    await publish(
        session,
        event_type=event_type,
        payload=payload,
        idempotency_key=key,
        workspace_id=workspace_id,
        occurred_at=occurred_at,
    )
    await session.commit()


def _attempt(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    outcome: str = "success",
    error_code: str | None = None,
    duration_ms: int = 12000,
    node_type: str = "agent",
) -> dict[str, Any]:
    return {
        "entity_type": "node_attempt",
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "node_key": "developer",
        "node_type": node_type,
        "attempt_number": 1,
        "status": "succeeded",
        "outcome": outcome,
        "error_code": error_code,
        "duration_ms": duration_ms,
        "payload_size": 0,
    }


def _run(workspace_id: uuid.UUID, project_id: uuid.UUID, *, cost: float) -> dict[str, Any]:
    return {
        "entity_type": "workflow_run",
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "plan_id": str(uuid.uuid4()),
        "version_id": str(uuid.uuid4()),
        "status": "completed",
        "error_code": None,
        "iterations": 3,
        "rework_count": 1,
        "spent_cost_usd": cost,
        "spent_tokens": 1000,
    }


def _step(workspace_id: uuid.UUID, project_id: uuid.UUID) -> dict[str, Any]:
    return {
        "entity_type": "task_step",
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(uuid.uuid4()),
        "seq": 1,
        "role_key": "developer",
        "status": "succeeded",
        "error_code": None,
        "duration_ms": 30000,
    }


def _question(workspace_id: uuid.UUID, project_id: uuid.UUID, *, status: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "entity_type": "question",
        "entity_id": "question-1",
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(uuid.uuid4()),
        "step_id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "turn_id": str(uuid.uuid4()),
        "status": status,
    }
    if status == "pending":
        # Срок ожидания есть только у заданного вопроса.
        payload["expires_at"] = "2026-12-08T00:00:00Z"
    return payload


def _approval(
    workspace_id: uuid.UUID,
    *,
    entity_id: str,
    kind: str,
    status: str,
    task_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "entity_type": "approval",
        "entity_id": entity_id,
        "kind": kind,
        "workspace_id": str(workspace_id),
        "status": status,
    }
    if task_id is not None:
        payload["task_id"] = str(task_id)
    if status == "pending":
        # Срок ожидания есть только у запрошенного подтверждения.
        payload["expires_at"] = "2026-12-08T00:00:00Z"
    return payload


async def _series_map(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> dict[tuple[str, str], MetricSeries]:
    rows = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=NOW - timedelta(days=1),
        window_end=NOW + timedelta(days=1),
    )
    return {(row.metric_key, row.dimension): row for row in rows}


async def _observations(session: AsyncSession) -> list[CooObservation]:
    return list(
        (await session.execute(select(CooObservation).order_by(CooObservation.event_seq)))
        .scalars()
        .all()
    )


async def test_buckets_are_built_from_journal(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    await _publish(
        db_session,
        event_type="workflow.attempt_finished",
        payload=_attempt(workspace_id, project_id),
        workspace_id=workspace_id,
        key="attempt-1",
    )
    await _publish(
        db_session,
        event_type="workflow.attempt_finished",
        payload=_attempt(workspace_id, project_id, outcome="rework", error_code="tool_failed"),
        workspace_id=workspace_id,
        key="attempt-2",
    )
    await _publish(
        db_session,
        event_type="workflow.run_finished",
        payload=_run(workspace_id, project_id, cost=0.5),
        workspace_id=workspace_id,
        key="run-1",
    )
    await _publish(
        db_session,
        event_type="task.step_finished",
        payload=_step(workspace_id, project_id),
        workspace_id=workspace_id,
        key="step-1",
    )

    assert await catch_up(db_session, PROJECTION) == 4
    await db_session.commit()

    series = await _series_map(db_session, workspace_id=workspace_id, project_id=project_id)
    cycle = series[("cycle_time", "agent")]
    # Два attempt_finished (по 12с) + один task.step_finished (30с) -> 3 наблюдения, 54с.
    assert cycle.count == 3
    assert cycle.sum_value == 54.0
    rework = series[("rework_rate", "")]
    assert rework.count == 3
    assert rework.sum_value == 1.0
    cost = series[("task_cost", "")]
    assert cost.count == 1
    assert cost.sum_value == 0.5
    assert series[("step_cycle_time", "developer")].sum_value == 30.0
    assert series[("failure_reason", "tool_failed")].count == 1


async def test_human_wait_pairs_question_and_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Задача с подтверждением")
    db_session.add(task)
    await db_session.flush()

    await _publish(
        db_session,
        event_type="question.asked",
        payload=_question(workspace_id, project_id, status="pending"),
        workspace_id=workspace_id,
        key="question-asked",
        occurred_at=NOW - timedelta(seconds=60),
    )
    await _publish(
        db_session,
        event_type="question.answered",
        payload=_question(workspace_id, project_id, status="answered"),
        workspace_id=workspace_id,
        key="question-answered",
    )
    await _publish(
        db_session,
        event_type="approval.requested",
        payload=_approval(
            workspace_id,
            entity_id="approval-1",
            kind="task_acceptance",
            status="pending",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="approval-requested",
        occurred_at=NOW - timedelta(seconds=30),
    )
    await _publish(
        db_session,
        event_type="approval.approved",
        payload=_approval(
            workspace_id,
            entity_id="approval-1",
            kind="task_acceptance",
            status="approved",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="approval-approved",
    )
    await _publish(
        db_session,
        event_type="approval.requested",
        payload=_approval(
            workspace_id,
            entity_id="approval-2",
            kind="tool_call",
            status="pending",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="tool-approval-requested",
        occurred_at=NOW - timedelta(seconds=10),
    )
    await _publish(
        db_session,
        event_type="approval.approved",
        payload=_approval(
            workspace_id,
            entity_id="approval-2",
            kind="tool_call",
            status="approved",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="tool-approval-approved",
    )

    await catch_up(db_session, PROJECTION)
    await db_session.commit()

    series = await _series_map(db_session, workspace_id=workspace_id, project_id=project_id)
    assert series[("human_wait", "question")].sum_value == 60.0
    assert series[("human_wait", "task_acceptance")].sum_value == 30.0
    # Ожидание подтверждения вызова тулза в метрике человека не учитывается (A8).
    assert ("human_wait", "tool_call") not in series


async def test_project_is_resolved_by_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Задача без проекта")
    db_session.add(task)
    await db_session.flush()

    await _publish(
        db_session,
        event_type="approval.requested",
        payload=_approval(
            workspace_id,
            entity_id="approval-3",
            kind="plan_change",
            status="pending",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="plan-approval-requested",
        occurred_at=NOW - timedelta(seconds=45),
    )
    await _publish(
        db_session,
        event_type="approval.denied",
        payload=_approval(
            workspace_id,
            entity_id="approval-3",
            kind="plan_change",
            status="denied",
            task_id=task.id,
        ),
        workspace_id=workspace_id,
        key="plan-approval-denied",
    )

    await catch_up(db_session, PROJECTION)
    await db_session.commit()

    observations = await _observations(db_session)
    wait_obs = [row for row in observations if row.wait_kind == "plan_change"]
    assert len(wait_obs) == 1
    assert wait_obs[0].project_id == project_id


async def test_rebuild_from_scratch_gives_same_buckets(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    await _publish(
        db_session,
        event_type="workflow.attempt_finished",
        payload=_attempt(workspace_id, project_id, duration_ms=60000),
        workspace_id=workspace_id,
        key="rebuild-attempt",
    )
    await _publish(
        db_session,
        event_type="workflow.run_finished",
        payload=_run(workspace_id, project_id, cost=1.25),
        workspace_id=workspace_id,
        key="rebuild-run",
    )
    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    before = [
        (row.event_seq, row.kind, row.active_duration_ms, row.cost_usd)
        for row in await _observations(db_session)
    ]

    await rebuild(db_session, PROJECTION, use_snapshot=False)
    await db_session.commit()
    after = [
        (row.event_seq, row.kind, row.active_duration_ms, row.cost_usd)
        for row in await _observations(db_session)
    ]

    assert after == before
    assert len(after) == 2
