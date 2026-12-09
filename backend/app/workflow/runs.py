"""Единый прогон DAG (`ExecutionRun`): запуск, статусы, отмена и перезапуск (v2, D1, D3)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ConflictError, NotFoundError
from app.events.publisher import publish
from app.observability.metrics import record_workflow_rework, record_workflow_run
from app.office.approvals import (
    cancel_node_approvals,
    cancel_pending_approvals,
    cancel_task_approvals,
)
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    QUESTION_PENDING,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED,
    TASK_BLOCKED_ON_HUMAN,
    TASK_DONE,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Question, Task
from app.office.questions import cancel_node_questions, cancel_pending_questions
from app.office.tasks import change_task_status
from app.workflow.attempts import (
    active_executions,
    cancel_attempt,
    create_attempt,
)
from app.workflow.budgets import (
    BudgetExhaustedError,
    CircuitBreakerOpenError,
    IterationLimitReachedError,
    check_budget,
    check_limits,
    circuit_breaker_status,
    event_limits,
    publish_stop,
    refresh_run_spend,
    resolve_limits,
    run_limits,
)
from app.workflow.catalog import PlanDefinition, PlanEdge
from app.workflow.contracts import (
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_WAITING_HUMAN,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_NO_ROUTE,
    ERROR_REWORK_LIMIT_REACHED,
    OUTCOME_CONFLICT,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_REWORK,
    RUN_ACTIVE_STATUSES,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_FINAL_STATUSES,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    VERSION_ACTIVE,
)
from app.workflow.events import RUN_CANCELLED as EVENT_RUN_CANCELLED
from app.workflow.events import RUN_FINISHED as EVENT_RUN_FINISHED
from app.workflow.events import RUN_STARTED as EVENT_RUN_STARTED
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowPlan, WorkflowVersion

STOP_EVENT_CODES = (
    ERROR_BUDGET_EXHAUSTED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_CIRCUIT_BREAKER_OPEN,
)

REWORK_OUTCOMES = (OUTCOME_REWORK, OUTCOME_HUMAN_REJECT, OUTCOME_CONFLICT)


class PlanNotFoundError(AppError):
    """У задачи нет активной версии плана: прогон не создаётся."""

    status_code = 404
    code = "plan_not_found"
    message = "Активная версия плана не найдена"


async def create_run(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
    playbook_slug: str | None = None,
    initial_payload: dict[str, Any] | None = None,
    source: str = "agent",
    from_role: str | None = None,
) -> ExecutionRun:
    """Создаёт `ExecutionRun`, публикует `workflow.run_started` и ставит `execution.tick`."""

    task = await _task(session, workspace_id=workspace_id, task_id=task_id, for_update=True)
    if task.status in TASK_FINAL_STATUSES:
        raise ConflictError(f"Задача в итоговом статусе {task.status}: запуск прогона запрещён")
    plan = await _plan(session, task_id=task_id)
    version = await _version(session, plan=plan, version_id=version_id)
    if await active_run(session, task_id=task_id) is not None:
        raise ConflictError("У задачи уже есть активный прогон")

    definition = _definition(version)
    limits = resolve_limits(definition.limits.model_dump())
    run = ExecutionRun(
        workspace_id=workspace_id,
        project_id=task.project_id,
        task_id=task_id,
        plan_id=plan.id,
        version_id=version.id,
        playbook_slug=playbook_slug,
        status=RUN_RUNNING,
        current_node_key=definition.start,
        waiting_nodes_count=0,
        limits=dict(limits),
        iterations=0,
        rework_count=0,
    )
    session.add(run)
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_STARTED,
        payload={
            "entity_id": str(run.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "plan_id": str(run.plan_id),
            "version_id": str(run.version_id),
            "status": run.status,
            "start_node_key": str(run.current_node_key),
            "limits": event_limits(limits),
        },
        idempotency_key=f"workflow_run:{run.id}:started",
        workspace_id=run.workspace_id,
    )
    start_node = definition.node(definition.start)
    start_role = getattr(start_node, "role", None) if start_node is not None else None
    await _change_task_status(
        session, run=run, new_status=TASK_IN_PROGRESS, current_role=start_role
    )

    if initial_payload or source == "human" or from_role:
        if start_node is not None:
            await create_attempt(
                session,
                run=run,
                node=start_node,
                input_payload=initial_payload or {},
                source=source,
                from_role=from_role,
            )

    await _enqueue_tick(session, run=run)
    return run


async def start_run_for_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    version: WorkflowVersion,
    playbook_slug: str | None = None,
    initial_payload: dict[str, Any] | None = None,
    source: str = "agent",
) -> ExecutionRun | None:
    """Запускает прогон, когда первая версия плана становится активной."""

    if version.version != 1 or version.status != VERSION_ACTIVE:
        return None
    if await active_run(session, task_id=task_id) is not None:
        return None
    return await create_run(
        session,
        workspace_id=workspace_id,
        task_id=task_id,
        version_id=version.id,
        playbook_slug=playbook_slug,
        initial_payload=initial_payload,
        source=source,
    )


async def get_run(
    session: AsyncSession, *, workspace_id: uuid.UUID, task_id: uuid.UUID
) -> ExecutionRun:
    """Последний прогон задачи в детерминированном порядке `(created_at DESC, id DESC)`."""

    task = await _task(session, workspace_id=workspace_id, task_id=task_id)
    run = (
        (
            await session.execute(
                select(ExecutionRun)
                .where(ExecutionRun.task_id == task.id)
                .order_by(ExecutionRun.created_at.desc(), ExecutionRun.id.desc())
            )
        )
        .scalars()
        .first()
    )
    if run is None:
        raise NotFoundError("У задачи нет прогона")
    return run


async def get_run_by_id(session: AsyncSession, *, run_id: uuid.UUID) -> ExecutionRun:
    run = await session.get(ExecutionRun, run_id)
    if run is None:
        raise NotFoundError("Прогон не найден")
    return run


async def active_run(session: AsyncSession, *, task_id: uuid.UUID) -> ExecutionRun | None:
    stmt = select(ExecutionRun).where(
        ExecutionRun.task_id == task_id,
        ExecutionRun.status.in_(RUN_ACTIVE_STATUSES),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def select_next_node(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    attempt: NodeExecution,
    outcome: str,
) -> PlanEdge | None:
    definition = await _definition_of_run(session, run=run)
    return definition.edge_for(attempt.node_key, outcome)


async def recompute_run_and_task_status(
    session: AsyncSession, *, run: ExecutionRun
) -> ExecutionRun:
    """Детерминированно пересчитывает `ExecutionRun.status`, `waiting_nodes_count` и `Task.status`.

    Правила v2 (D3):
    - `ExecutionRun.status == 'waiting_human'` ТОЛЬКО когда 0 узлов в `queued`/`running`
      И `>= 1` узлов в `waiting_human`; иначе (пока активна любая ветка) — `running`.
    - `Task.status` отражает наличие открытых ожиданий (`awaiting_acceptance` при открытой
      приёмке, `blocked_on_human` при открытом вопросе/подтверждении тулза) и возвращается
      в `in_progress` ТОЛЬКО когда число открытых ожиданий становится 0.
    """

    if run.status in RUN_FINAL_STATUSES:
        return run

    active = await active_executions(session, run=run)
    running_or_queued = sum(
        1 for item in active if item.status in (ATTEMPT_QUEUED, ATTEMPT_RUNNING)
    )
    waiting = sum(1 for item in active if item.status == ATTEMPT_WAITING_HUMAN)

    run.waiting_nodes_count = waiting
    if running_or_queued == 0 and waiting > 0:
        run.status = RUN_WAITING_HUMAN
    else:
        run.status = RUN_RUNNING
    await session.flush()

    task = await session.get(Task, run.task_id)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return run

    open_acceptance = (
        await session.execute(
            select(Approval.id)
            .where(
                Approval.task_id == task.id,
                Approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE,
                Approval.status == APPROVAL_PENDING,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    open_other_wait = (
        await session.execute(
            select(Approval.id)
            .where(
                Approval.task_id == task.id,
                Approval.status == APPROVAL_PENDING,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    open_question = (
        await session.execute(
            select(Question.id)
            .where(
                Question.task_id == task.id,
                Question.status == QUESTION_PENDING,
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    if open_acceptance is not None:
        desired_task_status = TASK_AWAITING_ACCEPTANCE
    elif waiting > 0 or open_other_wait is not None or open_question is not None:
        desired_task_status = TASK_BLOCKED_ON_HUMAN
    else:
        desired_task_status = TASK_IN_PROGRESS

    active_role = next((item.role_key for item in active if item.role_key), None)
    await change_task_status(
        session,
        workspace_id=run.workspace_id,
        task=task,
        new_status=desired_task_status,
        current_role=active_role,
    )
    return run


async def advance_run(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    attempt: NodeExecution,
    outcome: str,
) -> NodeExecution | None:
    """Выбирает следующий узел по ребру активной версии и создаёт `NodeExecution`."""

    locked = await _lock_run(session, run=run)
    if locked.status not in RUN_ACTIVE_STATUSES:
        return None

    # Повторный сигнал о том же завершённом узле идемпотентен и не создаёт дубль.
    already_routed = (
        await session.execute(
            select(NodeExecution.id)
            .where(
                NodeExecution.run_id == locked.id,
                NodeExecution.parent_execution_id == attempt.id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if already_routed is not None:
        return None

    definition = await _definition_of_run(session, run=locked)

    # Бюджет, лимиты и circuit breaker проверяются ДО `no_route`, чтобы истинная причина
    # остановки не маскировалась отсутствием ребра `failure`.
    budget = await check_budget(session, run=locked)
    if budget.exhausted:
        await fail_run(session, run=locked, error_code=ERROR_BUDGET_EXHAUSTED)
        return None

    # Лимит rework проверяется СТРОГО на rework/human_reject/conflict переходах (v2, D12):
    # если rework_count == max_rework и узел завершился success, переход success РАЗРЕШЁН!
    limits = check_limits(locked)
    if limits.iteration_limit_reached:
        await fail_run(session, run=locked, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return None
    if outcome in REWORK_OUTCOMES and limits.rework_limit_reached:
        await fail_run(session, run=locked, error_code=ERROR_REWORK_LIMIT_REACHED)
        return None

    if outcome == OUTCOME_FAILURE and attempt.error_code is not None:
        breaker = await circuit_breaker_status(session, run=locked)
        if breaker.opened:
            await fail_run(session, run=locked, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
            return None

    edge = definition.edge_for(attempt.node_key, outcome)
    if edge is None:
        await fail_run(session, run=locked, error_code=ERROR_NO_ROUTE)
        return None

    next_node = definition.node(edge.to_key)
    if next_node is None:
        await fail_run(session, run=locked, error_code=ERROR_NO_ROUTE)
        return None

    if outcome in REWORK_OUTCOMES:
        locked.rework_count += 1
        await session.flush()
        record_workflow_rework(node_key=attempt.node_key)

    payload = (
        attempt.output_payload if attempt.output_payload is not None else attempt.input_payload
    )
    # При возврате на новый цикл (rework) сбрасываем fanout_group_id, если целевой узел вне ветки.
    next_fanout_group = attempt.fanout_group_id if outcome not in REWORK_OUTCOMES else None
    next_branch = attempt.git_branch if next_fanout_group is not None else None
    try:
        return await create_attempt(
            session,
            run=locked,
            node=next_node,
            input_payload=payload,
            fanout_group_id=next_fanout_group,
            parent_execution_id=attempt.id,
            from_role=attempt.role_key,
            git_branch=next_branch,
            check_breaker=False,
        )
    except IterationLimitReachedError:
        await fail_run(session, run=locked, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return None
    except CircuitBreakerOpenError:
        await fail_run(session, run=locked, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
        return None
    except BudgetExhaustedError:
        await fail_run(session, run=locked, error_code=ERROR_BUDGET_EXHAUSTED)
        return None


async def complete_run(session: AsyncSession, *, run: ExecutionRun) -> ExecutionRun:
    """Завершает прогон успехом под `FOR UPDATE`: статус `completed`, задача — `done`."""

    locked = await _lock_run(session, run=run)
    if locked.status in RUN_FINAL_STATUSES:
        return locked
    await refresh_run_spend(session, run=locked)
    locked.status = RUN_COMPLETED
    locked.error_code = None
    locked.waiting_nodes_count = 0
    locked.finished_at = _now()
    locked.current_execution_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_FINISHED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(locked.workspace_id),
            "project_id": str(locked.project_id),
            "task_id": str(locked.task_id),
            "run_id": str(locked.id),
            "plan_id": str(locked.plan_id),
            "version_id": str(locked.version_id),
            "status": locked.status,
            "error_code": locked.error_code,
            "iterations": int(locked.iterations),
            "rework_count": int(locked.rework_count),
            "spent_cost_usd": float(locked.spent_cost_usd),
            "spent_tokens": int(locked.spent_tokens),
        },
        idempotency_key=f"workflow_run:{locked.id}:finished",
        workspace_id=locked.workspace_id,
    )
    record_workflow_run(result=RUN_COMPLETED)
    await _change_task_status(session, run=locked, new_status=TASK_DONE)
    return locked


async def fail_run(session: AsyncSession, *, run: ExecutionRun, error_code: str) -> ExecutionRun:
    """Останавливает прогон отказом под `FOR UPDATE`: статус `failed`, задача — `blocked`."""

    locked = await _lock_run(session, run=run)
    if locked.status in RUN_FINAL_STATUSES:
        return locked
    await refresh_run_spend(session, run=locked)

    # Отменяем все оставшиеся активные узлы прогона (например, при сбое параллельной ветки).
    for item in await active_executions(session, run=locked):
        await cancel_attempt(session, attempt=item)
        if item.turn_id is not None:
            await cancel_pending_questions(session, turn_id=item.turn_id)
            await cancel_pending_approvals(
                session, workspace_id=locked.workspace_id, turn_id=item.turn_id
            )
        await cancel_node_questions(session, node_execution_id=item.id)
        await cancel_node_approvals(
            session, workspace_id=locked.workspace_id, node_execution_id=item.id
        )

    locked.status = RUN_FAILED
    locked.error_code = error_code
    locked.waiting_nodes_count = 0
    locked.finished_at = _now()
    locked.current_execution_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_FINISHED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(locked.workspace_id),
            "project_id": str(locked.project_id),
            "task_id": str(locked.task_id),
            "run_id": str(locked.id),
            "plan_id": str(locked.plan_id),
            "version_id": str(locked.version_id),
            "status": locked.status,
            "error_code": locked.error_code,
            "iterations": int(locked.iterations),
            "rework_count": int(locked.rework_count),
            "spent_cost_usd": float(locked.spent_cost_usd),
            "spent_tokens": int(locked.spent_tokens),
        },
        idempotency_key=f"workflow_run:{locked.id}:finished",
        workspace_id=locked.workspace_id,
    )
    record_workflow_run(result=RUN_FAILED)
    if error_code in STOP_EVENT_CODES:
        await publish_stop(session, run=locked, error_code=error_code)
    await _change_task_status(session, run=locked, new_status=TASK_BLOCKED)
    return locked


async def cancel_run(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    run: ExecutionRun,
    cancelled_by: uuid.UUID | None = None,
) -> ExecutionRun:
    """Отменяет прогон и все его активные узлы, ходы, вопросы и подтверждения под `FOR UPDATE`."""

    locked = await _lock_run(session, run=run)
    if locked.status in RUN_FINAL_STATUSES:
        raise ConflictError(f"Прогон в итоговом статусе {locked.status}: отмена запрещена")

    for item in await active_executions(session, run=locked):
        await cancel_attempt(session, attempt=item)
        if item.turn_id is not None:
            await cancel_pending_questions(session, turn_id=item.turn_id)
            await cancel_pending_approvals(session, workspace_id=workspace_id, turn_id=item.turn_id)
        await cancel_node_questions(session, node_execution_id=item.id)
        await cancel_node_approvals(session, workspace_id=workspace_id, node_execution_id=item.id)

    await cancel_task_approvals(
        session,
        workspace_id=workspace_id,
        task_id=locked.task_id,
        step_ids=[],
    )

    locked.status = RUN_CANCELLED
    locked.waiting_nodes_count = 0
    locked.finished_at = _now()
    locked.current_execution_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_CANCELLED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(locked.workspace_id),
            "project_id": str(locked.project_id),
            "task_id": str(locked.task_id),
            "run_id": str(locked.id),
            "plan_id": str(locked.plan_id),
            "version_id": str(locked.version_id),
            "status": locked.status,
            "cancelled_by": str(cancelled_by) if cancelled_by is not None else None,
            "iterations": int(locked.iterations),
            "rework_count": int(locked.rework_count),
        },
        idempotency_key=f"workflow_run:{locked.id}:cancelled",
        workspace_id=locked.workspace_id,
    )
    record_workflow_run(result=RUN_CANCELLED)
    return locked


async def restart_run(
    session: AsyncSession, *, workspace_id: uuid.UUID, run: ExecutionRun
) -> ExecutionRun:
    """Перезапускает остановленный прогон с узла остановки; запрещено на `done`/`cancelled`."""

    task = await _task(session, workspace_id=workspace_id, task_id=run.task_id, for_update=True)
    if task.status in TASK_FINAL_STATUSES:
        raise ConflictError(f"Задача в итоговом статусе {task.status}: перезапуск запрещён")
    if run.status in RUN_ACTIVE_STATUSES:
        raise ConflictError("Прогон активен: перезапуск запрещён")
    if await active_run(session, task_id=task.id) is not None:
        raise ConflictError("У задачи уже есть активный прогон")

    plan = await _plan(session, task_id=run.task_id)
    version = await _version(session, plan=plan, version_id=None)
    definition = _definition(version)

    stop_node_key = run.current_node_key or definition.start
    node = definition.node(stop_node_key)
    if node is None:
        raise PlanNotFoundError("Нода остановки отсутствует в активной версии плана")

    previous = await _last_execution(session, run=run, node_key=stop_node_key)
    payload = dict(previous.input_payload) if previous is not None else {}
    limits = run_limits(run)

    new_run = ExecutionRun(
        workspace_id=workspace_id,
        project_id=run.project_id,
        task_id=run.task_id,
        plan_id=plan.id,
        version_id=version.id,
        playbook_slug=run.playbook_slug,
        status=RUN_RUNNING,
        current_node_key=stop_node_key,
        waiting_nodes_count=0,
        limits=dict(limits),
        iterations=0,
        rework_count=0,
        spent_cost_usd=run.spent_cost_usd,
        spent_tokens=run.spent_tokens,
    )
    session.add(new_run)
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_STARTED,
        payload={
            "entity_id": str(new_run.id),
            "workspace_id": str(new_run.workspace_id),
            "project_id": str(new_run.project_id),
            "task_id": str(new_run.task_id),
            "run_id": str(new_run.id),
            "plan_id": str(new_run.plan_id),
            "version_id": str(new_run.version_id),
            "status": new_run.status,
            "start_node_key": stop_node_key,
            "limits": event_limits(limits),
        },
        idempotency_key=f"workflow_run:{new_run.id}:started",
        workspace_id=new_run.workspace_id,
    )
    await _change_task_status(session, run=new_run, new_status=TASK_IN_PROGRESS)

    try:
        await create_attempt(session, run=new_run, node=node, input_payload=payload)
    except BudgetExhaustedError:
        await fail_run(session, run=new_run, error_code=ERROR_BUDGET_EXHAUSTED)
    except IterationLimitReachedError:
        await fail_run(session, run=new_run, error_code=ERROR_ITERATION_LIMIT_REACHED)
    except CircuitBreakerOpenError:
        await fail_run(session, run=new_run, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
    else:
        await _enqueue_tick(session, run=new_run)
    return new_run


def run_view(run: ExecutionRun) -> dict[str, Any]:
    """Прогон для маршрута чтения (включая `waiting_nodes_count` и `playbook_slug`)."""

    return {
        "id": str(run.id),
        "task_id": str(run.task_id),
        "plan_id": str(run.plan_id),
        "version_id": str(run.version_id),
        "playbook_slug": run.playbook_slug,
        "status": run.status,
        "current_node_key": run.current_node_key,
        "waiting_nodes_count": int(run.waiting_nodes_count),
        "iterations": int(run.iterations),
        "rework_count": int(run.rework_count),
        "spent_cost_usd": str(run.spent_cost_usd),
        "spent_tokens": int(run.spent_tokens),
        "limits": run_limits(run),
        "error_code": run.error_code,
        "started_at": _isoformat(run.started_at),
        "finished_at": _isoformat(run.finished_at),
    }


def run_response(run: ExecutionRun, attempts: Sequence[NodeExecution]) -> dict[str, Any]:
    return {
        "run": run_view(run),
        "attempts": [attempt_view(attempt) for attempt in attempts],
    }


def attempt_view(attempt: NodeExecution) -> dict[str, Any]:
    """Узел исполнения для маршрута чтения (с `visit_seq`, `retry_seq`, `fanout_group_id`)."""

    return {
        "id": str(attempt.id),
        "node_key": attempt.node_key,
        "node_type": attempt.node_type,
        "role_key": attempt.role_key,
        "attempt_number": int(attempt.attempt),
        "visit_seq": int(attempt.visit_seq),
        "retry_seq": int(attempt.retry_seq),
        "plan_version_id": str(attempt.plan_version_id) if attempt.plan_version_id else None,
        "fanout_group_id": str(attempt.fanout_group_id) if attempt.fanout_group_id else None,
        "git_branch": attempt.git_branch,
        "head_commit_sha": attempt.head_commit_sha,
        "status": attempt.status,
        "outcome": attempt.outcome,
        "error_code": attempt.error_code,
        "step_id": None,
        "session_id": str(attempt.session_id) if attempt.session_id is not None else None,
        "turn_id": str(attempt.turn_id) if attempt.turn_id is not None else None,
        "started_at": _isoformat(attempt.started_at),
        "finished_at": _isoformat(attempt.finished_at),
    }


async def _enqueue_tick(session: AsyncSession, *, run: ExecutionRun) -> None:
    from app.workflow.engine import enqueue_tick

    await enqueue_tick(session, run=run, task_id=run.task_id)


async def _task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    for_update: bool = False,
) -> Task:
    stmt = select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
    if for_update:
        stmt = stmt.with_for_update()
    task = (await session.execute(stmt)).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


async def _plan(session: AsyncSession, *, task_id: uuid.UUID) -> WorkflowPlan:
    plan = (
        await session.execute(select(WorkflowPlan).where(WorkflowPlan.task_id == task_id))
    ).scalar_one_or_none()
    if plan is None:
        raise PlanNotFoundError("У задачи нет плана")
    return plan


async def _version(
    session: AsyncSession, *, plan: WorkflowPlan, version_id: uuid.UUID | None
) -> WorkflowVersion:
    stmt = select(WorkflowVersion).where(WorkflowVersion.plan_id == plan.id)
    if version_id is not None:
        stmt = stmt.where(WorkflowVersion.id == version_id)
    else:
        stmt = stmt.where(WorkflowVersion.status == VERSION_ACTIVE)
    version = (await session.execute(stmt)).scalar_one_or_none()
    if version is None:
        raise PlanNotFoundError("Активная версия плана не найдена")
    return version


def _definition(version: WorkflowVersion) -> PlanDefinition:
    return PlanDefinition.model_validate(version.definition)


async def _definition_of_run(session: AsyncSession, *, run: ExecutionRun) -> PlanDefinition:
    version = await session.get(WorkflowVersion, run.version_id)
    if version is None:
        raise PlanNotFoundError("Версия плана прогона не найдена")
    return _definition(version)


async def _lock_run(session: AsyncSession, *, run: ExecutionRun) -> ExecutionRun:
    locked = (
        await session.execute(
            select(ExecutionRun).where(ExecutionRun.id == run.id).with_for_update()
        )
    ).scalar_one_or_none()
    return locked if locked is not None else run


async def _last_execution(
    session: AsyncSession, *, run: ExecutionRun, node_key: str
) -> NodeExecution | None:
    stmt = (
        select(NodeExecution)
        .where(NodeExecution.run_id == run.id, NodeExecution.node_key == node_key)
        .order_by(NodeExecution.visit_seq.desc(), NodeExecution.retry_seq.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _change_task_status(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    new_status: str,
    current_role: str | None = None,
) -> None:
    task = await session.get(Task, run.task_id)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return
    await change_task_status(
        session,
        workspace_id=run.workspace_id,
        task=task,
        new_status=new_status,
        current_role=current_role,
    )


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _now() -> datetime:
    return datetime.now(UTC)
