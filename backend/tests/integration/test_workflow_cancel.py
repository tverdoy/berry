"""Отмена задачи с прогоном: сигнал `workflow.cancel_run` (D10).

Проверяется, что отмена задачи ставит отмену прогона, что прогон с активной попыткой и
прогон в ожидании человека отменяются вместе с попыткой, ходом, вопросами и
подтверждениями, а завершённый прогон даёт 409 и не меняется.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.models import TURN_CANCELLED, AgentTurn
from app.office.models import Question
from app.office.tasks import OfficeConflictError, cancel_task
from app.office.workflow_signals import WORKFLOW_CANCEL_JOB
from app.worker.models import Job
from app.worker.queue import get_handler
from app.workflow import attempts, engine
from app.workflow.contracts import (
    ATTEMPT_CANCELLED,
    ATTEMPT_QUEUED,
    ERROR_NO_ROUTE,
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_WAITING_HUMAN,
)
from app.workflow.models import ExecutionRun, NodeExecution
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.workflow_helpers import create_task, save_plan, start_run

QUESTION_TEXT = "Какой период?"

QUESTION_PLAN: dict[str, Any] = {
    "start": "ask",
    "nodes": [
        {"key": "ask", "type": "question", "title": "Вопрос", "question": QUESTION_TEXT},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "ask", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

# План с проверкой артефакта: без артефакта прогон останавливается отказом.
GATE_PLAN: dict[str, Any] = {
    "start": "check",
    "nodes": [
        {
            "key": "check",
            "type": "gate",
            "title": "Проверка",
            "checks": [{"kind": "artifact_exists", "artifact_kind": "spec"}],
        },
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "check", "to_key": "approve", "condition": "success"}],
    "limits": {},
}


async def _jobs_of(db_session: AsyncSession, job_type: str) -> list[Job]:
    """Задачи очереди указанного типа."""

    result = await db_session.execute(
        select(Job).where(Job.type == job_type).order_by(Job.created_at, Job.id)
    )
    return list(result.scalars().all())


async def _run_with_plan(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    definition: dict[str, Any] | None = None,
) -> tuple[ExecutionRun, Any]:
    """Задача с планом и прогоном: первая попытка создаётся продвижением."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=definition,
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    return run, task


async def test_cancel_task_signals_cancel_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена задачи ставит `workflow.cancel_run` для прогона задачи (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_CANCEL_JOB)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.payload == {"run_id": str(run.id), "task_id": str(task.id)}
    assert job.queue == "workflow"
    assert job.max_attempts == 3


async def test_cancel_task_with_active_attempt_cancels_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена задачи с активной попыткой отменяет прогон, попытку и ход (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    created = await attempts.list_attempts(db_session, run=run)
    attempt = created[0]
    assert attempt.status == ATTEMPT_QUEUED
    assert attempt.turn_id is not None

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()
    jobs = await _jobs_of(db_session, WORKFLOW_CANCEL_JOB)
    assert len(jobs) == 1

    await engine.workflow_cancel_handler(db_session, jobs[0])
    await db_session.commit()

    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_CANCELLED
    assert stored.finished_at is not None

    attempt_row = await db_session.get(NodeExecution, attempt.id, populate_existing=True)
    assert attempt_row is not None
    assert attempt_row.status == ATTEMPT_CANCELLED

    turn = await db_session.get(AgentTurn, attempt.turn_id, populate_existing=True)
    assert turn is not None
    assert turn.status == TURN_CANCELLED


async def test_cancel_task_in_waiting_human_cancels_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена задачи в ожидании человека отменяет прогон и вопрос (D10)."""

    run, task = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=QUESTION_PLAN,
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_WAITING_HUMAN
    question = (
        await db_session.execute(select(Question).where(Question.task_id == task.id))
    ).scalar_one()
    assert question.status == "pending"

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()
    jobs = await _jobs_of(db_session, WORKFLOW_CANCEL_JOB)
    assert len(jobs) == 1

    await engine.workflow_cancel_handler(db_session, jobs[0])
    await db_session.commit()

    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_CANCELLED

    question_row = await db_session.get(Question, question.id, populate_existing=True)
    assert question_row is not None
    assert question_row.status == "cancelled"


async def test_cancel_blocked_task_succeeds_without_touching_finished_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача `blocked` с завершённым прогоном отменяется в v2; прогон не меняется."""

    run, task = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=GATE_PLAN,
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_FAILED
    assert stored.error_code == ERROR_NO_ROUTE
    finished_at = stored.finished_at

    await db_session.refresh(task)
    cancelled = await cancel_task(db_session, workspace_id=workspace_id, task=task)
    assert cancelled.status == "cancelled"

    await db_session.commit()
    unchanged = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert unchanged is not None
    assert unchanged.status == RUN_FAILED
    assert unchanged.finished_at == finished_at
    assert await _jobs_of(db_session, WORKFLOW_CANCEL_JOB) == []

    # Повторная отмена уже отменённой задачи возвращает 409.
    with pytest.raises(OfficeConflictError) as error:
        await cancel_task(db_session, workspace_id=workspace_id, task=cancelled)
    assert error.value.status_code == 409


async def test_cancel_task_without_run_does_not_signal(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача без прогона: отмена не ставит `workflow.cancel_run` (D10)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    assert await _jobs_of(db_session, WORKFLOW_CANCEL_JOB) == []


def test_cancel_handler_is_registered() -> None:
    """Обработчик отмены зарегистрирован в реестре задач очереди (D10)."""

    assert get_handler(engine.WORKFLOW_CANCEL_JOB) is engine.workflow_cancel_handler


async def test_cancel_handler_repeat_does_not_change_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный сигнал об отмене прогон не меняет (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()
    jobs = await _jobs_of(db_session, WORKFLOW_CANCEL_JOB)

    await engine.workflow_cancel_handler(db_session, jobs[0])
    await db_session.commit()
    await engine.workflow_cancel_handler(db_session, jobs[0])
    await db_session.commit()

    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_CANCELLED
