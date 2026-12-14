"""Детекция застреваний COO: правила на состоянии офиса и журнала (D5, D6).

Проверяется каждое правило вида `stuck` отдельно: задача без прогресса, прогон без
событий, вопрос и подтверждение с истёкшим сроком, попытка с истёкшим lease. Отдельно
проверяется, что свежая задача находки не порождает, порог берётся из настройки, а правило
аномалии срабатывает на превышении p90 базового окна.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.coo.contracts import OBS_KIND_NODE
from app.coo.detection import (
    DetectionThresholds,
    detect_anomalies,
    detect_expired_approvals,
    detect_expired_leases,
    detect_expired_questions,
    detect_stuck,
    detect_stuck_runs,
    detect_stuck_tasks,
)
from app.coo.models import CooObservation
from app.coo.projection import DURATION_BOUNDS, empty_histogram, observe
from app.core.config import get_settings
from app.events.publisher import publish
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    QUESTION_PENDING,
    STEP_QUEUED,
    TASK_BLOCKED_ON_HUMAN,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Question, Task, TaskStep
from app.workflow.contracts import (
    ATTEMPT_RUNNING,
    NODE_TYPE_AGENT,
    RUN_RUNNING,
    VERSION_ACTIVE,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowPlan, WorkflowVersion
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
# Состояние задачи и прогона менялось три часа назад: это точка отсчёта простоя.
IDLE_SINCE = NOW - timedelta(hours=3)


async def _task(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    status: str = TASK_IN_PROGRESS,
    title: str = "Задача офиса",
    updated_at: datetime = IDLE_SINCE,
) -> Task:
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=title,
        status=status,
        created_at=updated_at,
        updated_at=updated_at,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def _session_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Сессия роли и её ход: на них ссылаются вопросы и подтверждения (D5)."""

    session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия роли",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task_id,
    )
    db_session.add(session)
    await db_session.flush()
    turn = AgentTurn(session_id=session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    return session.id, turn.id


async def _task_event(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    occurred_at: datetime,
    key: str,
) -> None:
    await publish(
        db_session,
        event_type="task.status_changed",
        payload={
            "entity_id": str(task_id),
            "workspace_id": str(workspace_id),
            "project_id": str(project_id),
            "previous_status": "new",
            "status": TASK_IN_PROGRESS,
            "current_role": None,
        },
        idempotency_key=key,
        workspace_id=workspace_id,
        occurred_at=occurred_at,
    )


async def _run(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    status: str = RUN_RUNNING,
    updated_at: datetime = IDLE_SINCE,
) -> ExecutionRun:
    plan = WorkflowPlan(workspace_id=workspace_id, project_id=project_id, task_id=task_id)
    db_session.add(plan)
    await db_session.flush()
    version = WorkflowVersion(
        plan_id=plan.id, version=1, status=VERSION_ACTIVE, definition={"nodes": []}
    )
    db_session.add(version)
    await db_session.flush()
    run = ExecutionRun(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task_id,
        plan_id=plan.id,
        version_id=version.id,
        status=status,
        started_at=updated_at,
        updated_at=updated_at,
    )
    db_session.add(run)
    await db_session.flush()
    return run


async def _attempt(
    db_session: AsyncSession,
    *,
    run: ExecutionRun,
    lease_expires_at: datetime,
    status: str = ATTEMPT_RUNNING,
) -> NodeExecution:
    attempt = NodeExecution(
        run_id=run.id,
        task_id=run.task_id,
        node_key="developer",
        node_type=NODE_TYPE_AGENT,
        attempt=1,
        status=status,
        lease_expires_at=lease_expires_at,
    )
    db_session.add(attempt)
    await db_session.flush()
    return attempt


async def _step(db_session: AsyncSession, *, task_id: uuid.UUID) -> TaskStep:
    step = TaskStep(task_id=task_id, seq=1, role_key="developer", status=STEP_QUEUED)
    db_session.add(step)
    await db_session.flush()
    return step


def _thresholds(
    *,
    stuck_task_seconds: int = 3600,
    stuck_run_seconds: int = 3600,
    min_samples: int | None = None,
    baseline_days: int = 7,
) -> DetectionThresholds:
    """Пороги детекции с короткими сроками: тест не ждёт суток."""

    settings = get_settings()
    return DetectionThresholds(
        stuck_task_seconds=stuck_task_seconds,
        stuck_run_seconds=stuck_run_seconds,
        min_samples=settings.coo_min_samples if min_samples is None else min_samples,
        human_wait_factor=settings.coo_human_wait_factor,
        rework_delta=settings.coo_rework_delta,
        cost_factor=settings.coo_cost_factor,
        failure_share=settings.coo_failure_share,
        baseline_days=baseline_days,
    )


def _histogram(values: list[float]) -> dict[str, Any]:
    histogram = empty_histogram(DURATION_BOUNDS)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


_OBS_SEQ = 0


async def _seed_bucket(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    day: datetime,
    metric_key: str,
    dimension: str,
    values: list[float],
) -> None:
    global _OBS_SEQ
    for value in values:
        _OBS_SEQ += 1
        db_session.add(
            CooObservation(
                workspace_id=workspace_id,
                project_id=project_id,
                event_seq=_OBS_SEQ,
                occurred_at=day + timedelta(hours=1),
                kind=OBS_KIND_NODE,
                node_type=dimension,
                outcome="success",
                active_duration_ms=int(value * 1000),
                wall_duration_ms=int(value * 1000),
            )
        )
    await db_session.flush()


async def test_task_without_events_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    await db_session.commit()

    findings = await detect_stuck_tasks(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "stuck"
    assert finding.subject_type == "task"
    assert finding.subject_id == str(task.id)
    assert finding.task_id == task.id
    assert finding.threshold == pytest.approx(3600.0)
    assert finding.observed_value == pytest.approx(10800.0)


async def test_task_with_recent_events_is_not_stuck(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    await _task_event(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        occurred_at=NOW - timedelta(minutes=5),
        key="task-recent",
    )
    await db_session.commit()

    findings = await detect_stuck_tasks(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert findings == []


async def test_stuck_task_threshold_comes_from_settings(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    await _task_event(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        occurred_at=NOW - timedelta(minutes=30),
        key="task-half-hour",
    )
    await db_session.commit()

    # Порог больше простоя: находки нет.
    assert (
        await detect_stuck_tasks(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            now=NOW,
            thresholds=_thresholds(stuck_task_seconds=3600),
        )
    ) == []
    # Порог меньше простоя: находка есть.
    findings = await detect_stuck_tasks(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(stuck_task_seconds=600),
    )
    assert len(findings) == 1
    assert findings[0].observed_value == pytest.approx(1800.0, abs=1)


async def test_blocked_task_without_events_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        status=TASK_BLOCKED_ON_HUMAN,
    )
    await db_session.commit()

    findings = await detect_stuck_tasks(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert len(findings) == 1
    assert findings[0].subject_type == "task"


async def test_run_without_events_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    run = await _run(db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    await db_session.commit()

    findings = await detect_stuck_runs(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "stuck"
    assert finding.subject_type == "run"
    assert finding.subject_id == str(run.id)
    assert finding.run_id == run.id


async def test_waiting_human_run_without_events_is_not_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """В v2 ожидание человека (`waiting_human`) исключено из застрявших прогонов (D12)."""

    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    await _run(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        status="waiting_human",
    )
    await db_session.commit()

    findings = await detect_stuck_runs(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert findings == []


async def test_finished_run_is_not_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    await _run(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        status="completed",
    )
    await db_session.commit()

    findings = await detect_stuck_runs(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert findings == []


async def test_expired_question_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    step = await _step(db_session, task_id=task.id)
    session_id, turn_id = await _session_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=session_id,
        turn_id=turn_id,
        question="Текст вопроса",
        status=QUESTION_PENDING,
        expires_at=NOW - timedelta(hours=2),
    )
    db_session.add(question)
    await db_session.commit()

    findings = await detect_expired_questions(
        db_session, workspace_id=workspace_id, project_id=project_id, now=NOW
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "stuck"
    assert finding.subject_type == "question"
    assert finding.subject_id == str(question.id)
    assert finding.observed_value == pytest.approx(7200.0, abs=1)
    # Текст вопроса в находку не попадает: только идентификатор и числа.
    assert "Текст вопроса" not in str(finding.evidence)


async def test_pending_question_with_future_expiry_is_not_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    step = await _step(db_session, task_id=task.id)
    session_id, turn_id = await _session_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            step_id=step.id,
            session_id=session_id,
            turn_id=turn_id,
            question="Текст вопроса",
            status=QUESTION_PENDING,
            expires_at=NOW + timedelta(hours=2),
        )
    )
    await db_session.commit()

    findings = await detect_expired_questions(
        db_session, workspace_id=workspace_id, project_id=project_id, now=NOW
    )

    assert findings == []


async def test_expired_approval_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    session_id, turn_id = await _session_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    approval = Approval(
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        session_id=session_id,
        turn_id=turn_id,
        status=APPROVAL_PENDING,
        requested_at=NOW - timedelta(hours=3),
        expires_at=NOW - timedelta(hours=1),
    )
    db_session.add(approval)
    await db_session.commit()

    findings = await detect_expired_approvals(
        db_session, workspace_id=workspace_id, project_id=project_id, now=NOW
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "stuck"
    assert finding.subject_type == "approval"
    assert finding.subject_id == str(approval.id)
    assert finding.task_id == task.id
    assert finding.severity == "critical"


async def test_attempt_with_expired_lease_is_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    run = await _run(db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    attempt = await _attempt(db_session, run=run, lease_expires_at=NOW - timedelta(minutes=30))
    await db_session.commit()

    findings = await detect_expired_leases(
        db_session, workspace_id=workspace_id, project_id=project_id, now=NOW
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "stuck"
    assert finding.subject_type == "attempt"
    assert finding.subject_id == str(attempt.id)
    assert finding.run_id == run.id


async def test_attempt_with_valid_lease_is_not_stuck(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    run = await _run(db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    await _attempt(db_session, run=run, lease_expires_at=NOW + timedelta(minutes=30))
    await db_session.commit()

    findings = await detect_expired_leases(
        db_session, workspace_id=workspace_id, project_id=project_id, now=NOW
    )

    assert findings == []


async def test_detect_stuck_collects_every_rule(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    task = await _task(
        db_session, workspace_id=workspace_id, project_id=project_id, status=TASK_IN_PROGRESS
    )
    run = await _run(db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    await _attempt(db_session, run=run, lease_expires_at=NOW - timedelta(minutes=30))
    step = await _step(db_session, task_id=task.id)
    session_id, turn_id = await _session_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            step_id=step.id,
            session_id=session_id,
            turn_id=turn_id,
            question="Текст вопроса",
            status=QUESTION_PENDING,
            expires_at=NOW - timedelta(hours=2),
        )
    )
    await db_session.commit()

    findings = await detect_stuck(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=NOW,
        thresholds=_thresholds(),
    )

    subjects = {finding.subject_type for finding in findings}
    assert subjects == {"task", "run", "question", "attempt"}


async def test_cycle_time_outlier_uses_baseline_window(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    window_start = datetime(2026, 12, 6, tzinfo=UTC)
    window_end = datetime(2026, 12, 7, tzinfo=UTC)
    base_start = window_start - timedelta(days=7)
    # Базовое окно: семь суток с коротким циклом.
    for day in range(7):
        await _seed_bucket(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            day=base_start + timedelta(days=day),
            metric_key="cycle_time",
            dimension="agent",
            values=[10.0] * 10,
        )
    # Окно анализа: цикл вырос в разы.
    await _seed_bucket(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        day=window_start,
        metric_key="cycle_time",
        dimension="agent",
        values=[100.0] * 10,
    )
    await db_session.commit()

    findings = await detect_anomalies(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert [finding.kind for finding in findings] == ["cycle_time_outlier"]
    finding = findings[0]
    assert finding.subject_type == "node_type"
    assert finding.subject_id == "agent"
    assert finding.metric_key == "cycle_time"
    assert finding.observed_value == pytest.approx(100.0)
    assert finding.baseline_value == pytest.approx(10.0)


async def test_anomaly_needs_enough_baseline_samples(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    window_start = datetime(2026, 12, 6, tzinfo=UTC)
    window_end = datetime(2026, 12, 7, tzinfo=UTC)
    base_start = window_start - timedelta(days=7)
    # Базовое окно короче выборки: правило молчит.
    for day in range(7):
        await _seed_bucket(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            day=base_start + timedelta(days=day),
            metric_key="cycle_time",
            dimension="agent",
            values=[10.0],
        )
    await _seed_bucket(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        day=window_start,
        metric_key="cycle_time",
        dimension="agent",
        values=[100.0] * 10,
    )
    await db_session.commit()

    findings = await detect_anomalies(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        now=NOW,
        thresholds=_thresholds(),
    )

    assert findings == []
