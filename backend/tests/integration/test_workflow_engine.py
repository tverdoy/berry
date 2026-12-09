"""Единый движок workflow: задачи `execution.run_node` и `execution.tick` (v2, D8, D10).

Проверяется, что тик создаёт `NodeExecution` с `AgentSession(kind='role')` и `AgentTurn`
(без legacy `TaskStep`), ставит его в `execution.run_node`, обработчик берёт узел под lease
и финализирует по итогу хода, а повторный сигнал и гонка двух сигналов не создают дублей.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.agent.models import TURN_SUCCEEDED, AgentSession, AgentTurn
from app.agent.turns import complete_turn, mark_running
from app.core.db import session_scope
from app.worker.models import Job
from app.worker.queue import enqueue
from app.workflow import attempts, engine
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_SUCCEEDED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_NO_HANDOFF,
    OUTCOME_FAILURE,
    OUTCOME_SUCCESS,
    RUN_FAILED,
    RUN_RUNNING,
)
from app.workflow.models import ExecutionRun, NodeExecution
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.workflow_helpers import create_task, plan, save_plan, start_run

ANALYST_ROLE = "analyst"


async def _tick_job(db_session: AsyncSession, *, run: ExecutionRun) -> Job:
    """Задача продвижения прогона: payload — идентификаторы прогона и задачи."""

    return await enqueue(
        db_session,
        type=engine.EXECUTION_TICK_JOB,
        payload={"run_id": str(run.id), "task_id": str(run.task_id)},
    )


async def _node_job(db_session: AsyncSession, *, attempt: NodeExecution) -> Job:
    """Задача исполнения узла: payload — идентификатор `NodeExecution`."""

    return await enqueue(
        db_session,
        type=engine.EXECUTION_RUN_NODE_JOB,
        payload={"execution_id": str(attempt.id), "attempt_id": str(attempt.id)},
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
    run: ExecutionRun,
    attempt: NodeExecution,
    outcome: str,
    payload: dict[str, Any] | None = None,
) -> NodeExecution:
    """Завершает узел по итогу его хода: исход и payload пишет handoff."""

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
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    definition: dict[str, Any] | None = None,
) -> ExecutionRun:
    """Прогон с планом и первым узлом: `AgentSession` и `AgentTurn` созданы движком."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=definition)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()
    return run


async def test_advance_creates_first_attempt_with_session_and_node_job(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Тик создаёт первый `NodeExecution`, `AgentSession` и задачу `execution.run_node`."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 1
    attempt = created[0]
    assert attempt.node_key == "analyst"
    assert attempt.role_key == ANALYST_ROLE
    assert attempt.status == ATTEMPT_QUEUED
    assert attempt.session_id is not None
    assert attempt.turn_id is not None

    agent_session = await db_session.get(AgentSession, attempt.session_id)
    assert agent_session is not None
    assert agent_session.kind == "role"
    assert agent_session.role_key == ANALYST_ROLE
    assert agent_session.node_execution_id == attempt.id

    node_jobs = await _jobs_of(db_session, engine.EXECUTION_RUN_NODE_JOB)
    assert len(node_jobs) == 1
    assert node_jobs[0].payload == {
        "execution_id": str(attempt.id),
        "attempt_id": str(attempt.id),
    }


async def test_node_job_claims_attempt_and_finishes_it_by_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Задача `execution.run_node` берёт узел под lease и финализирует его по итогу хода."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    ticks_before = len(await _jobs_of(db_session, engine.EXECUTION_TICK_JOB))

    async def _fake_execute_turn(
        *,
        turn_id: uuid.UUID,
        job_id: uuid.UUID | None = None,
        attempt: int = 1,
        worker_id: str | None = None,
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
    await engine.execution_run_node_handler(db_session, job)
    await db_session.commit()

    stored = await attempts.get_attempt(db_session, attempt_id=attempt.id)
    assert stored.status == ATTEMPT_FAILED
    assert stored.error_code == ERROR_NO_HANDOFF
    assert stored.outcome == OUTCOME_FAILURE
    assert stored.lease_owner is None
    assert stored.lease_expires_at is None

    ticks_after = len(await _jobs_of(db_session, engine.EXECUTION_TICK_JOB))
    assert ticks_after == ticks_before + 1


async def test_node_job_is_idempotent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Повторный сигнал о том же узле ничего не меняет."""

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
    await engine.execution_run_node_handler(db_session, job)
    await db_session.commit()
    await engine.execution_run_node_handler(db_session, job)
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
    """Тик выбирает ребро плана и создаёт следующее исполнение узла."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    payload = {"goal": "Собрать спецификацию"}
    await _finish_attempt(
        db_session, run=run, attempt=attempt, outcome=OUTCOME_SUCCESS, payload=payload
    )

    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 2
    assert created[1].node_key == "developer"
    assert created[1].role_key == "developer"
    assert created[1].input_payload == payload
    assert created[1].status == ATTEMPT_QUEUED
    assert created[1].session_id is not None
    assert created[1].turn_id is not None


async def test_repeated_advance_signal_changes_nothing(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный тик не создаёт дубль узла и не меняет счётчик итераций."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать"},
    )
    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()
    iterations = run.iterations

    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()

    assert len(await attempts.list_attempts(db_session, run=run)) == 2
    stored = await db_session.get(ExecutionRun, run.id)
    assert stored is not None
    assert stored.iterations == iterations


async def test_two_advance_signals_create_one_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Гонка двух тиков: под блокировкой прогона создаётся один узел."""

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
        async with session_scope() as session:
            job = await enqueue(
                session,
                type=engine.EXECUTION_TICK_JOB,
                payload={"run_id": str(run.id), "task_id": str(run.task_id)},
            )
            await engine.execution_tick_handler(session, job)

    await asyncio.gather(_signal(), _signal())

    assert len(await attempts.list_attempts(db_session, run=run)) == 2


async def test_iteration_limit_stops_run_without_next_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Лимит итераций: следующий узел не создаётся, прогон встаёт с `iteration_limit_reached`."""

    definition = plan(limits={"max_iterations": 1})
    run = await _prepared_run(
        db_session, workspace_id=workspace_id, project_id=project_id, definition=definition
    )
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )

    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()

    assert len(await attempts.list_attempts(db_session, run=run)) == 1
    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_FAILED
    assert stored.error_code == ERROR_ITERATION_LIMIT_REACHED


async def test_active_execution_does_not_spawn_duplicate_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Пока первый узел активен, повторный тик не порождает второй узел."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    assert len(await attempts.list_attempts(db_session, run=run)) == 1

    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()

    assert len(await attempts.list_attempts(db_session, run=run)) == 1
    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    assert stored.status == RUN_RUNNING


async def test_attempt_succeeds_after_handoff_and_advances_to_next_node(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешный handoff закрывает узел, следующий узел и его сессию создаёт движок."""

    run = await _prepared_run(db_session, workspace_id=workspace_id, project_id=project_id)
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await _finish_attempt(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )

    await engine.execution_tick_handler(db_session, await _tick_job(db_session, run=run))
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 2
    next_exec = created[1]
    assert next_exec.node_key == "developer"
    assert next_exec.role_key == "developer"
    assert next_exec.session_id is not None
    next_session = await db_session.get(AgentSession, next_exec.session_id)
    assert next_session is not None
    assert next_session.node_execution_id == next_exec.id
    assert next_session.role_key == "developer"
