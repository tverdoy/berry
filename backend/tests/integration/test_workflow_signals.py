"""Сигналы офиса движку workflow: шаг, ответ, решение и версия плана (D10).

Проверяется, что каждое доменное изменение офиса ставит задачу `workflow.advance` для
активного прогона задачи, что у задачи без прогона такой задачи нет, что повторное
завершение шага сигнала не дублирует, и что контракт сигнала совпадает с контрактом
движка.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.identity.models import User
from app.office.approvals import DECISION_APPROVE, decide_approval
from app.office.contracts import STEP_SUCCEEDED
from app.office.models import Approval, Question
from app.office.questions import answer_question
from app.office.steps import create_step, finish_step
from app.office.workflow_signals import (
    WORKFLOW_ADVANCE_JOB,
    WORKFLOW_CANCEL_JOB,
    active_run_id,
    signal_advance,
)
from app.worker.models import Job
from app.workflow import attempts, engine, plans
from app.workflow.contracts import (
    OUTCOME_SUCCESS,
    RUN_WAITING_HUMAN,
    VERSION_PENDING_APPROVAL,
)
from app.workflow.models import ExecutionRun
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.workflow_helpers import (
    KNOWN_ROLES,
    create_task,
    finish_attempt_with_turn,
    plan,
    save_plan,
    start_run,
)

QUESTION_TEXT = "Какой период?"
ROLE = "analyst"

QUESTION_PLAN: dict[str, Any] = {
    "start": "ask",
    "nodes": [
        {"key": "ask", "type": "question", "title": "Вопрос", "question": QUESTION_TEXT},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "ask", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

APPROVAL_PLAN: dict[str, Any] = {
    "start": "analyst",
    "nodes": [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": ROLE},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "analyst", "to_key": "approve", "condition": "success"}],
    "limits": {},
}


async def _jobs_of(db_session: AsyncSession, job_type: str) -> list[Job]:
    """Задачи очереди указанного типа."""

    result = await db_session.execute(
        select(Job).where(Job.type == job_type).order_by(Job.created_at, Job.id)
    )
    return list(result.scalars().all())


async def _clear_jobs(db_session: AsyncSession) -> None:
    """Убирает задачи очереди: тест считает только сигналы своего действия."""

    await db_session.execute(delete(Job))
    await db_session.commit()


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
        definition=definition if definition is not None else plan(),
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    return run, task


async def test_finished_step_signals_advance(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Завершение шага задачи с прогоном ставит `workflow.advance` (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    await _clear_jobs(db_session)

    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE)
    await db_session.commit()
    await finish_step(db_session, workspace_id=workspace_id, step=step, status=STEP_SUCCEEDED)
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.payload == {"run_id": str(run.id), "task_id": str(task.id)}
    assert job.queue == "workflow"
    assert job.max_attempts == 3


async def test_finished_step_without_run_does_not_signal(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача без прогона: завершение шага не ставит `workflow.advance` (D10)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE)
    await db_session.commit()
    await _clear_jobs(db_session)

    await finish_step(db_session, workspace_id=workspace_id, step=step, status=STEP_SUCCEEDED)
    await db_session.commit()

    assert await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB) == []
    assert await active_run_id(db_session, task_id=task.id) is None


async def test_repeated_finish_does_not_duplicate_signal(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторное завершение шага сигнала не дублирует (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE)
    await db_session.commit()
    await _clear_jobs(db_session)

    await finish_step(db_session, workspace_id=workspace_id, step=step, status=STEP_SUCCEEDED)
    await db_session.commit()
    await finish_step(db_session, workspace_id=workspace_id, step=step, status=STEP_SUCCEEDED)
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB)
    assert len(jobs) == 1
    assert jobs[0].payload == {"run_id": str(run.id), "task_id": str(task.id)}


async def test_answer_question_signals_advance(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ответ на вопрос ставит `workflow.advance` для прогона задачи (D10)."""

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
    await _clear_jobs(db_session)

    question = (
        await db_session.execute(select(Question).where(Question.task_id == task.id))
    ).scalar_one()
    assert question.status == "pending"
    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_WAITING_HUMAN

    await answer_question(db_session, question=question, answer="За вчера")
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB)
    assert len(jobs) == 1
    assert jobs[0].payload == {"run_id": str(run.id), "task_id": str(task.id)}


async def test_decide_approval_signals_advance(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Решение по подтверждению ставит `workflow.advance` для прогона задачи (D10)."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    user_id = user.id

    run, task = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=APPROVAL_PLAN,
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    created = await attempts.list_attempts(db_session, run=run)
    await finish_attempt_with_turn(
        db_session,
        run=run,
        attempt=created[0],
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    await _clear_jobs(db_session)

    approval = (
        await db_session.execute(select(Approval).where(Approval.task_id == task.id))
    ).scalar_one()
    assert approval.status == "pending"

    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=user_id,
    )
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB)
    assert len(jobs) == 1
    assert jobs[0].payload == {"run_id": str(run.id), "task_id": str(task.id)}


async def test_plan_version_decision_signals_advance(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Решение по версии плана ставит `workflow.advance` для прогона задачи (D10)."""

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    await _clear_jobs(db_session)

    version = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=plan(),
        known_roles=KNOWN_ROLES,
    )
    await db_session.commit()
    assert version.status == VERSION_PENDING_APPROVAL

    await plans.decide_version(
        db_session,
        workspace_id=workspace_id,
        version=version,
        decision=DECISION_APPROVE,
    )
    await db_session.commit()

    jobs = await _jobs_of(db_session, WORKFLOW_ADVANCE_JOB)
    assert len(jobs) == 1
    assert jobs[0].payload == {"run_id": str(run.id), "task_id": str(task.id)}


async def test_office_signal_matches_engine_contract(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Контракт сигнала офиса совпадает с контрактом движка (D1, D10)."""

    assert WORKFLOW_ADVANCE_JOB == engine.WORKFLOW_ADVANCE_JOB
    assert WORKFLOW_CANCEL_JOB == engine.WORKFLOW_CANCEL_JOB

    run, task = await _run_with_plan(db_session, workspace_id=workspace_id, project_id=project_id)
    office_job = await signal_advance(db_session, task_id=task.id)
    engine_job = await engine.enqueue_advance(db_session, run=run, task_id=task.id)
    assert office_job is not None
    assert office_job.type == engine_job.type
    assert office_job.payload == engine_job.payload
    assert office_job.queue == engine_job.queue
    assert office_job.max_attempts == engine_job.max_attempts
