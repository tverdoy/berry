"""Периодическое восстановление прогонов workflow: потерянный исполнитель и сигнал (D11).

Проверяется страховка единого движка `execution.recover`: исполнение узла с истёкшим lease
и исполнение с истёкшим сроком переходят в отказ, узел с завершённым ходом закрывается по
итогу хода, завершённый узел не меняется, а прогон без задачи `execution.tick` снова
получает её. Истёкшие вопросы и подтверждения безмодельных узлов закрываются по сроку.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.agent.models import TURN_SUCCEEDED, AgentSession, AgentTurn
from app.office.contracts import (
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    QUESTION_EXPIRED,
    QUESTION_PENDING,
)
from app.office.models import Approval, Question, Task
from app.worker.models import STATUS_FAILED, STATUS_QUEUED, Job
from app.worker.queue import PERIODIC_JOBS, get_handler
from app.workflow import attempts, plans, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_EXECUTOR_LOST,
    ERROR_NODE_TIMEOUT,
    OUTCOME_SUCCESS,
    RUN_WAITING_HUMAN,
)
from app.workflow.engine import EXECUTION_TICK_JOB
from app.workflow.events import NODE_FINISHED
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from app.workflow.recover import RECOVER_INTERVAL_SECONDS, RECOVER_JOB, recover_runs
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

KNOWN_ROLES = frozenset({"team_lead", "analyst", "developer", "tester"})


def _plan() -> dict[str, Any]:
    """Валидный план задачи: аналитик -> вопрос -> приёмка."""

    return {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {"key": "ask", "type": "question", "title": "Вопрос", "question": "Продолжаем?"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "ask", "condition": "success"},
            {"from_key": "ask", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }


async def _run(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[ExecutionRun, WorkflowVersion]:
    """Задача с активной версией плана и прогоном: их читает восстановление."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Задача с прогоном")
    db_session.add(task)
    await db_session.flush()
    version = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.flush()
    return run, version


async def _attempt(
    db_session: AsyncSession, *, run: ExecutionRun, version: WorkflowVersion, node_key: str
) -> NodeExecution:
    """Исполнение узла плана: его создаёт движок."""

    node = PlanDefinition.model_validate(version.definition).node(node_key)
    assert node is not None
    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    await db_session.flush()
    return attempt


async def _advance_jobs(db_session: AsyncSession, *, run_id: uuid.UUID) -> list[Job]:
    """Задачи продвижения прогона в очереди: их ждёт воркер."""

    result = await db_session.execute(
        select(Job).where(Job.type == EXECUTION_TICK_JOB, Job.status == STATUS_QUEUED)
    )
    return [job for job in result.scalars().all() if job.payload.get("run_id") == str(run_id)]


async def _drop_advance_jobs(db_session: AsyncSession, *, run_id: uuid.UUID) -> None:
    """Задачи продвижения потеряны: ни один воркер их не выполнит."""

    for job in await _advance_jobs(db_session, run_id=run_id):
        job.status = STATUS_FAILED
    await db_session.flush()


async def _waiting_attempt(
    db_session: AsyncSession,
    *,
    run: ExecutionRun,
    version: WorkflowVersion,
    node_key: str = "ask",
) -> NodeExecution:
    """Безмодельный узел в ожидании человека: `session_id=None`, `turn_id=None`."""

    attempt = await _attempt(db_session, run=run, version=version, node_key=node_key)
    attempt.status = ATTEMPT_WAITING_HUMAN
    run.status = RUN_WAITING_HUMAN
    await db_session.flush()
    return attempt


def test_workflow_recover_is_periodic_and_registered() -> None:
    """Задача `execution.recover` ставится раз в 30 секунд и имеет обработчик (D11)."""

    assert PERIODIC_JOBS[RECOVER_JOB] == RECOVER_INTERVAL_SECONDS
    assert RECOVER_INTERVAL_SECONDS == 30
    assert get_handler(RECOVER_JOB) is not None


async def test_recover_marks_attempt_with_expired_lease_as_executor_lost(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истёкший lease — потерянный исполнитель: узел отказывает (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _attempt(db_session, run=run, version=version, node_key="analyst")
    await attempts.claim_attempt(db_session, attempt=attempt, owner="worker-1")
    attempt.lease_expires_at = now - timedelta(seconds=1)
    await db_session.flush()
    await _drop_advance_jobs(db_session, run_id=run.id)

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.attempts_lost == 1
    stored = await db_session.get(NodeExecution, attempt.id, populate_existing=True)
    assert stored is not None
    assert stored.status == ATTEMPT_FAILED
    assert stored.error_code == ERROR_EXECUTOR_LOST
    assert len(await _advance_jobs(db_session, run_id=run.id)) == 1


async def test_recover_expires_attempt_by_deadline(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истёкший срок узла — таймаут: узел отказывает (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _attempt(db_session, run=run, version=version, node_key="analyst")
    await attempts.claim_attempt(db_session, attempt=attempt, owner="worker-1")
    attempt.deadline_at = now - timedelta(seconds=1)
    await db_session.flush()
    await _drop_advance_jobs(db_session, run_id=run.id)

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.attempts_expired == 1
    stored = await db_session.get(NodeExecution, attempt.id, populate_existing=True)
    assert stored is not None
    assert stored.status == ATTEMPT_FAILED
    assert stored.error_code == ERROR_NODE_TIMEOUT
    assert len(await _advance_jobs(db_session, run_id=run.id)) == 1


async def test_recover_finishes_attempt_with_completed_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход завершён, а узел остался работать: он закрывается по итогу хода (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _attempt(db_session, run=run, version=version, node_key="analyst")
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=run.task_id,
        node_execution_id=attempt.id,
        title="Роль",
        kind="role",
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_SUCCEEDED)
    db_session.add(turn)
    await db_session.flush()
    attempt.session_id = agent_session.id
    attempt.turn_id = turn.id
    attempt.outcome = OUTCOME_SUCCESS
    attempt.status = "running"
    await db_session.flush()
    await _drop_advance_jobs(db_session, run_id=run.id)

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.attempts_finished == 1
    stored = await db_session.get(NodeExecution, attempt.id, populate_existing=True)
    assert stored is not None
    assert stored.status == ATTEMPT_SUCCEEDED
    assert stored.outcome == OUTCOME_SUCCESS
    assert len(await _advance_jobs(db_session, run_id=run.id)) == 1


async def test_recover_keeps_finished_attempt_unchanged(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Завершённый узел восстановление не меняет (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _attempt(db_session, run=run, version=version, node_key="analyst")
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )
    await db_session.flush()
    events_before = len(await read_events(db_session, event_type=NODE_FINISHED))

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.attempts_lost == 0
    assert report.attempts_expired == 0
    assert report.attempts_finished == 0
    stored = await db_session.get(NodeExecution, attempt.id, populate_existing=True)
    assert stored is not None
    assert stored.status == ATTEMPT_SUCCEEDED
    assert stored.outcome == OUTCOME_SUCCESS
    assert len(await read_events(db_session, event_type=NODE_FINISHED)) == events_before


async def test_recover_reenqueues_advance_for_run_without_signal(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Сигнал о продвижении потерян: задача `execution.tick` ставится снова (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _attempt(db_session, run=run, version=version, node_key="analyst")
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )
    await _drop_advance_jobs(db_session, run_id=run.id)
    assert await _advance_jobs(db_session, run_id=run.id) == []

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.runs_advanced == 1
    jobs = await _advance_jobs(db_session, run_id=run.id)
    assert len(jobs) == 1
    assert jobs[0].payload["task_id"] == str(run.task_id)


async def test_recover_expires_question_of_waiting_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истёкший вопрос безмодельного узла закрывается по сроку (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _waiting_attempt(db_session, run=run, version=version, node_key="ask")
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=run.task_id,
        step_id=None,
        node_execution_id=attempt.id,
        session_id=None,
        turn_id=None,
        question="Продолжаем?",
        status=QUESTION_PENDING,
        asked_at=now,
        expires_at=now - timedelta(seconds=1),
    )
    db_session.add(question)
    await db_session.flush()
    await _drop_advance_jobs(db_session, run_id=run.id)

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.questions_expired == 1
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_EXPIRED
    assert len(await _advance_jobs(db_session, run_id=run.id)) == 1


async def test_recover_expires_approval_of_waiting_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истёкшее подтверждение приёмки закрывается по сроку (D11)."""

    now = datetime.now(UTC)
    run, version = await _run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = await _waiting_attempt(db_session, run=run, version=version, node_key="approve")
    approval = Approval(
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        session_id=None,
        turn_id=None,
        task_id=run.task_id,
        step_id=None,
        run_id=None,
        execution_run_id=run.id,
        node_execution_id=attempt.id,
        status=APPROVAL_PENDING,
        requested_at=now,
        expires_at=now - timedelta(seconds=1),
    )
    db_session.add(approval)
    await db_session.flush()
    await _drop_advance_jobs(db_session, run_id=run.id)

    report = await recover_runs(db_session, now=now)
    await db_session.commit()

    assert report.approvals_expired == 1
    stored = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored is not None
    assert stored.status == APPROVAL_EXPIRED
    assert len(await _advance_jobs(db_session, run_id=run.id)) == 1
