"""Чтение метрик COO: закрытые окна, свежесть проекции и стоимость задачи (D2, D3, D4)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import app.coo
import app.office
import app.workflow  # noqa: F401 - регистрация типов событий движка
import pytest
from app.agent.models import SESSION_KIND_MAIN, SESSION_KIND_ROLE, AgentSession, AgentUsage
from app.coo.contracts import OBS_KIND_HUMAN_WAIT, OBS_KIND_NODE
from app.coo.metrics import (
    COST_SOURCE_AGENT_USAGE,
    COST_SOURCE_RUN,
    closed_window,
    metrics_freshness,
    read_series,
    task_cost,
)
from app.coo.models import CooObservation
from app.coo.projection import (
    DURATION_BOUNDS,
    bucket_start,
    coo_metrics_projection,
    empty_histogram,
    observe,
)
from app.events.projections import catch_up
from app.events.publisher import publish
from app.office.models import Task
from sqlalchemy.ext.asyncio import AsyncSession

COO_DOC = Path(__file__).resolve().parents[3] / "docs" / "COO.md"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
TODAY = bucket_start(NOW)


def _histogram(values: list[float]) -> dict[str, Any]:
    histogram = empty_histogram(DURATION_BOUNDS)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


_OBS_SEQ = 0


async def _add_bucket(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    start: datetime,
    metric_key: str = "cycle_time",
    dimension: str = "agent",
    count: int = 1,
    sum_value: float = 10.0,
    histogram: dict[str, Any] | None = None,
) -> None:
    global _OBS_SEQ
    per_item_ms = int((sum_value / max(count, 1)) * 1000)
    for _ in range(count):
        _OBS_SEQ += 1
        if metric_key == "human_wait":
            obs = CooObservation(
                workspace_id=workspace_id,
                project_id=project_id,
                event_seq=_OBS_SEQ,
                occurred_at=start + timedelta(hours=1),
                kind=OBS_KIND_HUMAN_WAIT,
                wait_kind=dimension,
                active_duration_ms=per_item_ms,
                wall_duration_ms=per_item_ms,
            )
        else:
            obs = CooObservation(
                workspace_id=workspace_id,
                project_id=project_id,
                event_seq=_OBS_SEQ,
                occurred_at=start + timedelta(hours=1),
                kind=OBS_KIND_NODE,
                node_type=dimension,
                outcome="success",
                active_duration_ms=per_item_ms,
                wall_duration_ms=per_item_ms,
            )
        session.add(obs)
    await session.commit()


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


def _attempt(workspace_id: uuid.UUID, project_id: uuid.UUID, *, duration_ms: int) -> dict[str, Any]:
    return {
        "entity_type": "node_attempt",
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "node_key": "developer",
        "node_type": "agent",
        "attempt_number": 1,
        "status": "succeeded",
        "outcome": "success",
        "error_code": None,
        "duration_ms": duration_ms,
        "payload_size": 0,
    }


def _run(
    workspace_id: uuid.UUID, project_id: uuid.UUID, *, task_id: uuid.UUID, cost: float
) -> dict[str, Any]:
    return {
        "entity_type": "workflow_run",
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(workspace_id),
        "project_id": str(project_id),
        "task_id": str(task_id),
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


async def test_only_closed_windows_are_published(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    for start in (TODAY, TODAY - timedelta(days=1), TODAY - timedelta(days=2)):
        await _add_bucket(db_session, workspace_id=workspace_id, project_id=project_id, start=start)

    window_start, window_end = closed_window(days=3, now=NOW)
    series = await read_series(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key="cycle_time",
        now=NOW,
    )

    assert len(series) == 1
    assert series[0].metric_key == "cycle_time"
    assert series[0].dimension == "agent"
    # Текущие сутки ещё дополняются событиями и в отчётные значения не входят (D3).
    assert series[0].count == 2


async def test_series_filters_by_metric_and_dimension(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    closed = TODAY - timedelta(days=1)
    await _add_bucket(db_session, workspace_id=workspace_id, project_id=project_id, start=closed)
    await _add_bucket(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        start=closed,
        metric_key="human_wait",
        dimension="question",
        sum_value=120.0,
    )

    window_start, window_end = closed_window(days=2, now=NOW)
    only_wait = await read_series(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key="human_wait",
        dimension="question",
        now=NOW,
    )
    nothing = await read_series(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key="task_cost",
        now=NOW,
    )

    assert [item.metric_key for item in only_wait] == ["human_wait"]
    assert only_wait[0].dimension == "question"
    assert nothing == []


async def test_projection_matches_doc_example(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    closed = TODAY - timedelta(days=1)
    for index, duration_ms in enumerate((10_000, 20_000, 30_000)):
        await _publish(
            db_session,
            event_type="workflow.attempt_finished",
            payload=_attempt(workspace_id, project_id, duration_ms=duration_ms),
            workspace_id=workspace_id,
            key=f"attempt-{index}",
            occurred_at=closed + timedelta(hours=12),
        )
    await catch_up(db_session, coo_metrics_projection)
    await db_session.commit()

    window_start, window_end = closed_window(days=2, now=NOW)
    series = await read_series(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key="cycle_time",
        now=NOW,
    )

    assert len(series) == 1
    # В v2 read_series считает точные SQL-перцентили percentile_cont(0.5/0.9) по [10, 20, 30].
    assert series[0].count == 3
    assert series[0].sum_value == pytest.approx(60.0)
    assert series[0].p50 == pytest.approx(20.0)
    assert series[0].p90 == pytest.approx(28.0)


async def test_freshness_marks_eventual_until_projection_catches_up(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    await _publish(
        db_session,
        event_type="workflow.attempt_finished",
        payload=_attempt(workspace_id, project_id, duration_ms=10_000),
        workspace_id=workspace_id,
        key="attempt-1",
    )

    lagging = await metrics_freshness(db_session)
    assert lagging.eventual is True
    assert lagging.lag_events == 1
    assert lagging.last_seq == 0

    await catch_up(db_session, coo_metrics_projection)
    await db_session.commit()

    caught_up = await metrics_freshness(db_session)
    assert caught_up.eventual is False
    assert caught_up.lag_events == 0
    assert caught_up.last_seq == 1


async def test_task_cost_sums_finished_runs(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    event_types: None,
    request_context: None,
) -> None:
    task_id = uuid.uuid4()
    for index, cost in enumerate((0.5, 1.25)):
        await _publish(
            db_session,
            event_type="workflow.run_finished",
            payload=_run(workspace_id, project_id, task_id=task_id, cost=cost),
            workspace_id=workspace_id,
            key=f"run-{index}",
        )
    await catch_up(db_session, coo_metrics_projection)
    await db_session.commit()

    result = await task_cost(db_session, workspace_id=workspace_id, task_id=task_id)

    assert result.source == COST_SOURCE_RUN
    assert result.cost_usd == pytest.approx(1.75)
    assert result.runs == 2


async def test_task_cost_sums_role_session_usage(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Задача с расходом")
    db_session.add(task)
    await db_session.flush()
    task_id = task.id
    role_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг роли",
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task_id,
    )
    main_session = AgentSession(
        workspace_id=workspace_id, project_id=project_id, title="Диалог", kind=SESSION_KIND_MAIN
    )
    db_session.add_all([role_session, main_session])
    await db_session.flush()
    db_session.add_all(
        [
            AgentUsage(
                session_id=role_session.id,
                provider_type="openai_compatible",
                model_identifier="model-a",
                cost=Decimal("0.2"),
            ),
            AgentUsage(
                session_id=role_session.id,
                provider_type="openai_compatible",
                model_identifier="model-a",
                cost=Decimal("0.3"),
            ),
            # Расход диалога к задаче не относится.
            AgentUsage(
                session_id=main_session.id,
                provider_type="openai_compatible",
                model_identifier="model-a",
                cost=Decimal("9.9"),
            ),
        ]
    )
    await db_session.commit()

    result = await task_cost(db_session, workspace_id=workspace_id, task_id=task_id)

    assert result.source == COST_SOURCE_AGENT_USAGE
    assert result.cost_usd == pytest.approx(0.5)
    assert result.runs == 0


async def test_task_cost_is_zero_without_usage(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    result = await task_cost(db_session, workspace_id=workspace_id, task_id=uuid.uuid4())

    assert result.source == COST_SOURCE_AGENT_USAGE
    assert result.cost_usd == 0.0
    assert result.runs == 0
