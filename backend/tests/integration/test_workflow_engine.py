"""Движок workflow: задачи `workflow.node` и `workflow.advance` (D8, D10).

Проверяется, что продвижение создаёт попытку с шагом и ставит её в исполнение, что
задача `workflow.node` берёт попытку под lease и завершает её по итогу хода, а
повторный сигнал и гонка двух сигналов не создают вторую попытку.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.agent.models import TURN_SUCCEEDED, AgentTurn
from app.agent.turns import complete_turn, mark_running
from app.core.config import get_settings
from app.core.db import session_scope
from app.office.contracts import (
    ERROR_STEP_LIMIT_REACHED,
    STEP_FAILED,
    STEP_QUEUED,
    STEP_SOURCE_AGENT,
    STEP_SUCCEEDED,
)
from app.office.models import TaskStep
from app.office.steps import create_step
from app.worker.models import Job
from app.worker.queue import enqueue
from app.workflow import attempts, engine
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_SUCCEEDED,
    ERROR_NO_HANDOFF,
    OUTCOME_FAILURE,
    OUTCOME_SUCCESS,
    RUN_FAILED,
    RUN_RUNNING,
)
from app.workflow.models import NodeAttempt, WorkflowRun
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.workflow_helpers import create_task, save_plan, start_run

ANALYST_ROLE = "analyst"


async def _advance_job(db_session: AsyncSession, *, run: WorkflowRun) -> Job:
    """Задача продвижения прогона: payload — идентификаторы прогона и задачи (D10)."""

    return await enqueue(
        db_session,
        type=engine.WORKFLOW_ADVANCE_JOB,
        payload={"run_id": str(run.id), "task_id": str(run.task_id)},
    )


async def _node_job(db_session: AsyncSession, *, attempt: NodeAttempt) -> Job:
    """Задача исполнения попытки: payload — идентификатор попытки (D8)."""

    return await enqueue(
        db_session,
        type=engine.WORKFLOW_NODE_JOB,
        payload={"attempt_id": str(attempt.id)},
        queue="agent",
    )


async def _jobs_of(db_session: AsyncSession, job_type: str) -> list[Job]:
    """Задачи очереди указанного типа."""

    result = await db_session.execute(
        select(Job).where(Job.type == job_type).order_by(Job.created_at, Job.id)
    )
    return list(result.scalars().all())


async def _finish_attempt(
    db_session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    outcome: str,
    payload: dict[str, Any] | None = None,
) -> NodeAttempt:
    """Завершает попытку по итогу её хода: исход и payload пишет handoff (D4)."""

    attempt.outcome = outcome
    if payload is not None:
        attempt.output_payload = payload
    await db_session.flush()
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await complete_turn(db_session, turn=turn)
    await db_session.commit()
    finished = await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)
    await db_session.commit()
    assert finished.status == ATTEMPT_SUCCEEDED
    return finished


async def _prepared_run(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> WorkflowRun:
    """Прогон с планом и первой попыткой: шаг и ход созданы движком."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()
    return run


async def test_advance_creates_first_attempt_with_step_and_node_job(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Продвижение создаёт первую попытку, её шаг и задачу `workflow.node` (D8, D10)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 1
    attempt = created[0]
    assert attempt.node_key == "analyst"
    assert attempt.role_key == ANALYST_ROLE
    assert attempt.status == ATTEMPT_QUEUED
    assert attempt.step_id is not None
    assert attempt.turn_id is not None

    step = await db_session.get(TaskStep, attempt.step_id)
    assert step is not None
    assert step.role_key == ANALYST_ROLE
    assert step.source == STEP_SOURCE_AGENT
    assert step.attempt_id == attempt.id
    assert step.status == STEP_QUEUED

    node_jobs = await _jobs_of(db_session, engine.WORKFLOW_NODE_JOB)
    assert len(node_jobs) == 1
    assert node_jobs[0].payload == {"attempt_id": str(attempt.id)}


async def test_node_job_claims_attempt_and_finishes_it_by_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Задача `workflow.node` берёт попытку под lease и завершает её по итогу хода (D8)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    advance_before = len(await _jobs_of(db_session, engine.WORKFLOW_ADVANCE_JOB))

    async def _fake_execute_turn(
        *,
        turn_id: uuid.UUID,
        job_id: uuid.UUID | None = None,
        attempt: int = 1,
        registry: Any = None,
        executor_factory: Any = None,
        system_prompt: str | None = None,
    ) -> str:
        async with session_scope() as session:
            turn = await session.get(AgentTurn, turn_id)
            assert turn is not None
            await mark_running(session, turn=turn)
            await complete_turn(session, turn=turn)
        return TURN_SUCCEEDED

    monkeypatch.setattr("app.workflow.engine.execute_turn", _fake_execute_turn)

    job = await _node_job(db_session, attempt=attempt)
    await engine.workflow_node_handler(db_session, job)
    await db_session.commit()

    stored = await attempts.get_attempt(db_session, attempt_id=attempt.id)
    assert stored.status == ATTEMPT_FAILED
    assert stored.error_code == ERROR_NO_HANDOFF
    assert stored.outcome == OUTCOME_FAILURE
    assert stored.lease_owner is None
    assert stored.lease_expires_at is None

    step = await db_session.get(TaskStep, attempt.step_id)
    assert step is not None
    assert step.status == STEP_FAILED

    advance_after = len(await _jobs_of(db_session, engine.WORKFLOW_ADVANCE_JOB))
    assert advance_after == advance_before + 1


async def test_node_job_is_idempotent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Повторный сигнал о той же попытке ничего не меняет (D8)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]

    calls: list[uuid.UUID] = []

    async def _fake_execute_turn(*, turn_id: uuid.UUID, **kwargs: Any) -> str:
        calls.append(turn_id)
        async with session_scope() as session:
            turn = await session.get(AgentTurn, turn_id)
            assert turn is not None
            await mark_running(session, turn=turn)
            await complete_turn(session, turn=turn)
        return TURN_SUCCEEDED

    monkeypatch.setattr("app.workflow.engine.execute_turn", _fake_execute_turn)

    job = await _node_job(db_session, attempt=attempt)
    await engine.workflow_node_handler(db_session, job)
    await db_session.commit()
    await engine.workflow_node_handler(db_session, job)
    await db_session.commit()

    assert len(calls) == 1
    stored = await attempts.get_attempt(db_session, attempt_id=attempt.id)
    assert stored.status == ATTEMPT_FAILED
    assert stored.error_code == ERROR_NO_HANDOFF


async def test_advance_creates_next_attempt_by_edge(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Продвижение выбирает ребро плана и создаёт следующую попытку (D10)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    payload = {"goal": "Собрать спецификацию"}
    await _finish_attempt(
        db_session, run=run, attempt=attempt, outcome=OUTCOME_SUCCESS, payload=payload
    )

    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 2
    assert created[1].node_key == "developer"
    assert created[1].role_key == "developer"
    assert created[1].input_payload == payload
    assert created[1].status == ATTEMPT_QUEUED
    assert created[1].step_id is not None


async def test_repeated_advance_signal_changes_nothing(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный сигнал о той же попытке не создаёт попытку и не меняет счётчики (D10)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать"},
    )
    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()
    iterations = run.iterations

    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()

    assert len(await attempts.list_attempts(db_session, run=run)) == 2
    stored = await db_session.get(WorkflowRun, run.id)
    assert stored is not None
    assert stored.iterations == iterations


async def test_two_advance_signals_create_one_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Гонка двух сигналов: под блокировкой прогона создаётся одна попытка (D10)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать"},
    )

    async def _signal() -> None:
        async with session_factory() as session:
            job = await enqueue(
                session,
                type=engine.WORKFLOW_ADVANCE_JOB,
                payload={"run_id": str(run.id), "task_id": str(run.task_id)},
            )
            await engine.workflow_advance_handler(session, job)
            await session.commit()

    await asyncio.gather(_signal(), _signal())

    assert len(await attempts.list_attempts(db_session, run=run)) == 2


async def test_step_limit_stops_run_without_next_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Лимит шагов: попытка не создаётся, прогон встаёт с `step_limit_reached` (office-runner)."""

    monkeypatch.setattr(get_settings(), "office_max_steps_per_task", 1)
    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )

    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()

    assert len(await attempts.list_attempts(db_session, run=run)) == 1
    stored = await db_session.get(WorkflowRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_FAILED
    assert stored.error_code == ERROR_STEP_LIMIT_REACHED


async def test_active_task_step_blocks_new_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """У задачи уже есть активный шаг: новая попытка ноды не создаётся (office-runner)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_step(db_session, workspace_id=workspace_id, task=task, role_key="team_lead")
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()

    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()

    assert await attempts.list_attempts(db_session, run=run) == []
    stored = await db_session.get(WorkflowRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_RUNNING


async def test_attempt_step_succeeds_after_handoff(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг попытки с handoff успешен, следующий шаг создаёт движок (office-runner)."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )

    step = await db_session.get(TaskStep, attempt.step_id, populate_existing=True)
    assert step is not None
    assert step.status == STEP_SUCCEEDED

    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 2
    next_step = await db_session.get(TaskStep, created[1].step_id)
    assert next_step is not None
    assert next_step.attempt_id == created[1].id
    assert next_step.role_key == "developer"
