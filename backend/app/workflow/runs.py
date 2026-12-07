"""Прогон плана на задаче: запуск, выбор ноды, ожидание человека и завершение (D10, D12).

У задачи не больше одного активного прогона. Продвижение прогона идемпотентно: повторный
сигнал о той же попытке не создаёт вторую попытку и не меняет счётчики. Отсутствие ребра
плана завершает прогон отказом `no_route`.

Прогон живёт в транзакции вызывающего: коммит — у вызывающего. Содержимое плана и
значения payload попыток в события, метрики и спаны не попадают (D14).
"""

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
from app.office.approvals import cancel_pending_approvals, cancel_task_approvals
from app.office.contracts import (
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED,
    TASK_BLOCKED_ON_HUMAN,
    TASK_DONE,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.models import Task
from app.office.questions import cancel_pending_questions
from app.office.tasks import change_task_status
from app.workflow.attempts import (
    active_attempt,
    cancel_attempt,
    create_attempt,
    mark_waiting_human,
)
from app.workflow.budgets import (
    BudgetExhaustedError,
    check_budget,
    check_limits,
    circuit_breaker_status,
    event_limits,
    publish_stop,
    resolve_limits,
    run_limits,
)
from app.workflow.catalog import PlanDefinition, PlanEdge
from app.workflow.contracts import (
    ERROR_BUDGET_EXHAUSTED,
    ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_NO_ROUTE,
    ERROR_REWORK_LIMIT_REACHED,
    NODE_TYPE_HUMAN_APPROVAL,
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
from app.workflow.models import NodeAttempt, WorkflowPlan, WorkflowRun, WorkflowVersion

# Коды отказа, у которых есть отдельное событие остановки по бюджету или лимиту (D12).
STOP_EVENT_CODES = (
    ERROR_BUDGET_EXHAUSTED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_CIRCUIT_BREAKER_OPEN,
)


class PlanNotFoundError(AppError):
    """У задачи нет активной версии плана: прогон не создаётся (D2)."""

    status_code = 404
    code = "plan_not_found"
    message = "Активная версия плана не найдена"


async def create_run(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
) -> WorkflowRun:
    """Создаёт прогон плана на задаче и публикует `workflow.run_started` (D10).

    У задачи не больше одного активного прогона: второй запуск — 409. Без активной
    версии плана прогон не создаётся, вызывающий получает ошибку `plan_not_found`.
    """

    task = await _task(session, workspace_id=workspace_id, task_id=task_id)
    plan = await _plan(session, task_id=task_id)
    version = await _version(session, plan=plan, version_id=version_id)
    if await active_run(session, task_id=task_id) is not None:
        raise ConflictError("У задачи уже есть активный прогон")

    definition = _definition(version)
    limits = resolve_limits(definition.limits.model_dump())
    run = WorkflowRun(
        workspace_id=workspace_id,
        project_id=task.project_id,
        task_id=task_id,
        plan_id=plan.id,
        version_id=version.id,
        status=RUN_RUNNING,
        current_node_key=definition.start,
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
    await _change_task_status(
        session,
        run=run,
        new_status=TASK_IN_PROGRESS,
    )
    # Первую попытку создаёт движок: задача продвижения ставится в очередь (D10).
    await _enqueue_advance(session, run=run)
    return run


async def start_run_for_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    version: WorkflowVersion,
) -> WorkflowRun | None:
    """Запускает прогон, когда первая версия плана задачи становится активной (D7, D10).

    Первая версия плана запускает прогон сразу: он создаётся со статусом `running`,
    публикует `workflow.run_started`, переводит задачу в `in_progress` и ставит задачу
    продвижения. Поздние версии прогона не запускают: во время прогона версия ждёт
    подтверждения человека, а остановленный прогон перезапускает участник.

    Повторный вызов ничего не создаёт: активный прогон у задачи уже есть.
    """

    if version.version != 1 or version.status != VERSION_ACTIVE:
        return None
    if await active_run(session, task_id=task_id) is not None:
        return None
    return await create_run(
        session, workspace_id=workspace_id, task_id=task_id, version_id=version.id
    )


async def get_run(
    session: AsyncSession, *, workspace_id: uuid.UUID, task_id: uuid.UUID
) -> WorkflowRun:
    """Последний прогон задачи; 404, если прогона нет или задача чужого workspace."""

    task = await _task(session, workspace_id=workspace_id, task_id=task_id)
    run = (
        (
            await session.execute(
                select(WorkflowRun)
                .where(WorkflowRun.task_id == task.id)
                .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
            )
        )
        .scalars()
        .first()
    )
    if run is None:
        raise NotFoundError("У задачи нет прогона")
    return run


async def get_run_by_id(session: AsyncSession, *, run_id: uuid.UUID) -> WorkflowRun:
    """Прогон по идентификатору; 404, если прогона нет."""

    run = await session.get(WorkflowRun, run_id)
    if run is None:
        raise NotFoundError("Прогон не найден")
    return run


async def active_run(session: AsyncSession, *, task_id: uuid.UUID) -> WorkflowRun | None:
    """Активный прогон задачи; None, если его нет."""

    stmt = select(WorkflowRun).where(
        WorkflowRun.task_id == task_id,
        WorkflowRun.status.in_(RUN_ACTIVE_STATUSES),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def select_next_node(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    outcome: str,
) -> PlanEdge | None:
    """Ребро плана по исходу попытки; None — ребра нет (D4)."""

    definition = await _definition_of_run(session, run=run)
    return definition.edge_for(attempt.node_key, outcome)


async def advance_run(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    outcome: str,
) -> NodeAttempt | None:
    """Выбирает следующую ноду по исходу попытки и создаёт её попытку (D10).

    Повторный сигнал о той же попытке ничего не меняет: вторая попытка не создаётся,
    счётчики не растут. Отсутствие ребра завершает прогон отказом `no_route`, исчерпание
    бюджета — отказом `budget_exhausted`, достижение лимита — `iteration_limit_reached`
    или `rework_limit_reached`, повторяющийся отказ — `circuit_breaker_open`.
    """

    locked = await _lock_run(session, run=run)
    if locked.status not in RUN_ACTIVE_STATUSES:
        return None
    if locked.current_attempt_id != attempt.id:
        # Сигнал о этой попытке уже обработан: повторный сигнал ничего не меняет.
        return None

    definition = await _definition_of_run(session, run=locked)

    limits = check_limits(locked)
    if limits.iteration_limit_reached:
        await fail_run(session, run=locked, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return None
    if limits.rework_limit_reached:
        await fail_run(session, run=locked, error_code=ERROR_REWORK_LIMIT_REACHED)
        return None

    if outcome == OUTCOME_FAILURE and attempt.error_code is not None:
        breaker = await circuit_breaker_status(session, run=locked)
        if breaker.opened:
            await fail_run(session, run=locked, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
            return None

    budget = await check_budget(session, run=locked)
    if budget.exhausted:
        await fail_run(session, run=locked, error_code=ERROR_BUDGET_EXHAUSTED)
        return None

    edge = definition.edge_for(attempt.node_key, outcome)
    if edge is None:
        await fail_run(session, run=locked, error_code=ERROR_NO_ROUTE)
        return None

    if outcome in (OUTCOME_REWORK, OUTCOME_HUMAN_REJECT):
        locked.rework_count += 1
        await session.flush()
        record_workflow_rework(node_key=attempt.node_key)

    next_node = definition.node(edge.to_key)
    if next_node is None:
        await fail_run(session, run=locked, error_code=ERROR_NO_ROUTE)
        return None

    payload = (
        attempt.output_payload if attempt.output_payload is not None else attempt.input_payload
    )
    return await create_attempt(session, run=locked, node=next_node, input_payload=payload)


async def wait_for_human(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    kind: str,
) -> WorkflowRun:
    """Переводит прогон и попытку в ожидание человека (D9).

    Вопрос переводит задачу в `blocked_on_human`, приёмка — в `awaiting_acceptance`.
    """

    if run.status in RUN_FINAL_STATUSES:
        return run
    await mark_waiting_human(session, attempt=attempt)
    run.status = RUN_WAITING_HUMAN
    await session.flush()
    new_status = (
        TASK_AWAITING_ACCEPTANCE if kind == NODE_TYPE_HUMAN_APPROVAL else TASK_BLOCKED_ON_HUMAN
    )
    await _change_task_status(session, run=run, new_status=new_status)
    return run


async def resume_run(session: AsyncSession, *, run: WorkflowRun) -> WorkflowRun:
    """Возвращает прогон в `running` после ответа или решения человека (D9)."""

    if run.status != RUN_WAITING_HUMAN:
        return run
    run.status = RUN_RUNNING
    await session.flush()
    return run


async def complete_run(session: AsyncSession, *, run: WorkflowRun) -> WorkflowRun:
    """Завершает прогон успехом: статус `completed`, задача — `done` (D10)."""

    if run.status in RUN_FINAL_STATUSES:
        return run
    run.status = RUN_COMPLETED
    run.error_code = None
    run.finished_at = _now()
    run.current_attempt_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_FINISHED,
        payload={
            "entity_id": str(run.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "plan_id": str(run.plan_id),
            "version_id": str(run.version_id),
            "status": run.status,
            "error_code": run.error_code,
            "iterations": int(run.iterations),
            "rework_count": int(run.rework_count),
            "spent_cost_usd": float(run.spent_cost_usd),
            "spent_tokens": int(run.spent_tokens),
        },
        idempotency_key=f"workflow_run:{run.id}:finished",
        workspace_id=run.workspace_id,
    )
    record_workflow_run(result=RUN_COMPLETED)
    await _change_task_status(session, run=run, new_status=TASK_DONE)
    return run


async def fail_run(session: AsyncSession, *, run: WorkflowRun, error_code: str) -> WorkflowRun:
    """Останавливает прогон отказом: статус `failed`, задача — `blocked` (D10).

    Отказ по бюджету или лимиту дополнительно публикует `workflow.budget_exhausted` или
    `workflow.limits_reached` и попадает в метрику остановок (D12).
    """

    if run.status in RUN_FINAL_STATUSES:
        return run
    run.status = RUN_FAILED
    run.error_code = error_code
    run.finished_at = _now()
    run.current_attempt_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_FINISHED,
        payload={
            "entity_id": str(run.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "plan_id": str(run.plan_id),
            "version_id": str(run.version_id),
            "status": run.status,
            "error_code": run.error_code,
            "iterations": int(run.iterations),
            "rework_count": int(run.rework_count),
            "spent_cost_usd": float(run.spent_cost_usd),
            "spent_tokens": int(run.spent_tokens),
        },
        idempotency_key=f"workflow_run:{run.id}:finished",
        workspace_id=run.workspace_id,
    )
    record_workflow_run(result=RUN_FAILED)
    if error_code in STOP_EVENT_CODES:
        await publish_stop(session, run=run, error_code=error_code)
    await _change_task_status(session, run=run, new_status=TASK_BLOCKED)
    return run


async def cancel_run(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    run: WorkflowRun,
    cancelled_by: uuid.UUID | None = None,
) -> WorkflowRun:
    """Отменяет прогон вместе с активной попыткой (D10).

    Попытка переходит в `cancelled`, её ход получает запрос отмены, ожидающие вопросы и
    подтверждения хода отменяются. Завершённый прогон отменить нельзя — 409. Статус задачи
    меняет вызывающий: он же отменяет саму задачу.
    """

    if run.status in RUN_FINAL_STATUSES:
        raise ConflictError(f"Прогон в итоговом статусе {run.status}: отмена запрещена")

    attempt = await _active_attempt(session, run=run)
    turn_id = attempt.turn_id if attempt is not None else None
    step_id = attempt.step_id if attempt is not None else None
    if attempt is not None:
        await cancel_attempt(session, attempt=attempt)

    if turn_id is not None:
        await cancel_pending_questions(session, turn_id=turn_id)
        await cancel_pending_approvals(session, workspace_id=workspace_id, turn_id=turn_id)
    if step_id is not None:
        await cancel_task_approvals(
            session,
            workspace_id=workspace_id,
            task_id=run.task_id,
            step_ids=[step_id],
        )

    run.status = RUN_CANCELLED
    run.finished_at = _now()
    run.current_attempt_id = None
    await session.flush()

    await publish(
        session,
        event_type=EVENT_RUN_CANCELLED,
        payload={
            "entity_id": str(run.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "plan_id": str(run.plan_id),
            "version_id": str(run.version_id),
            "status": run.status,
            "cancelled_by": str(cancelled_by) if cancelled_by is not None else None,
            "iterations": int(run.iterations),
            "rework_count": int(run.rework_count),
        },
        idempotency_key=f"workflow_run:{run.id}:cancelled",
        workspace_id=run.workspace_id,
    )
    record_workflow_run(result=RUN_CANCELLED)
    return run


async def restart_run(
    session: AsyncSession, *, workspace_id: uuid.UUID, run: WorkflowRun
) -> WorkflowRun:
    """Перезапускает остановленный прогон с ноды остановки (D12).

    Новый прогон создаётся на активной версии плана, начинается с ноды, на которой
    остановился прежний прогон, и получает тот же входной payload. Накопленный расход и
    лимиты прежнего прогона сохраняются: перезапуск не обходит бюджет. Активный прогон
    перезапустить нельзя — 409.
    """

    if run.status in RUN_ACTIVE_STATUSES:
        raise ConflictError("Прогон активен: перезапуск запрещён")

    plan = await _plan(session, task_id=run.task_id)
    version = await _version(session, plan=plan, version_id=None)
    definition = _definition(version)

    stop_node_key = run.current_node_key or definition.start
    node = definition.node(stop_node_key)
    if node is None:
        raise PlanNotFoundError("Нода остановки отсутствует в активной версии плана")

    previous = await _last_attempt(session, run=run, node_key=stop_node_key)
    payload = dict(previous.input_payload) if previous is not None else {}
    limits = run_limits(run)

    new_run = WorkflowRun(
        workspace_id=workspace_id,
        project_id=run.project_id,
        task_id=run.task_id,
        plan_id=plan.id,
        version_id=version.id,
        status=RUN_RUNNING,
        current_node_key=stop_node_key,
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
        # Бюджет прежнего прогона не восстановлен: новый прогон сразу останавливается.
        await fail_run(session, run=new_run, error_code=ERROR_BUDGET_EXHAUSTED)
    else:
        # Шаг и ход попытки создаёт движок: задача продвижения ставится в очередь (D10).
        await _enqueue_advance(session, run=new_run)
    return new_run


def run_view(run: WorkflowRun) -> dict[str, Any]:
    """Прогон для маршрута чтения (D10).

    Стоимость отдаётся строкой: точная десятичная сумма не теряет разрядов.
    """

    return {
        "id": str(run.id),
        "task_id": str(run.task_id),
        "plan_id": str(run.plan_id),
        "version_id": str(run.version_id),
        "status": run.status,
        "current_node_key": run.current_node_key,
        "iterations": int(run.iterations),
        "rework_count": int(run.rework_count),
        "spent_cost_usd": str(run.spent_cost_usd),
        "spent_tokens": int(run.spent_tokens),
        "limits": run_limits(run),
        "error_code": run.error_code,
        "started_at": _isoformat(run.started_at),
        "finished_at": _isoformat(run.finished_at),
    }


def run_response(run: WorkflowRun, attempts: Sequence[NodeAttempt]) -> dict[str, Any]:
    """Ответ чтения прогона: прогон и его попытки (D10)."""

    return {
        "run": run_view(run),
        "attempts": [attempt_view(attempt) for attempt in attempts],
    }


def attempt_view(attempt: NodeAttempt) -> dict[str, Any]:
    """Попытка ноды для маршрута чтения (D10)."""

    return {
        "id": str(attempt.id),
        "node_key": attempt.node_key,
        "node_type": attempt.node_type,
        "role_key": attempt.role_key,
        "attempt_number": int(attempt.attempt),
        "status": attempt.status,
        "outcome": attempt.outcome,
        "error_code": attempt.error_code,
        "step_id": str(attempt.step_id) if attempt.step_id is not None else None,
        "session_id": str(attempt.session_id) if attempt.session_id is not None else None,
        "turn_id": str(attempt.turn_id) if attempt.turn_id is not None else None,
        "started_at": _isoformat(attempt.started_at),
        "finished_at": _isoformat(attempt.finished_at),
    }


async def _enqueue_advance(session: AsyncSession, *, run: WorkflowRun) -> None:
    """Ставит задачу продвижения прогона: первую попытку создаст движок (D10).

    Локальный импорт движка: модуль движка импортирует прогоны, поэтому прямой
    импорт наверху замкнул бы круг импортов.
    """

    from app.workflow.engine import enqueue_advance

    await enqueue_advance(session, run=run, task_id=run.task_id)


async def _task(session: AsyncSession, *, workspace_id: uuid.UUID, task_id: uuid.UUID) -> Task:
    """Задача workspace; задача чужого workspace не раскрывается."""

    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


async def _plan(session: AsyncSession, *, task_id: uuid.UUID) -> WorkflowPlan:
    """План задачи; без плана прогон не создаётся."""

    plan = (
        await session.execute(select(WorkflowPlan).where(WorkflowPlan.task_id == task_id))
    ).scalar_one_or_none()
    if plan is None:
        raise PlanNotFoundError("У задачи нет плана")
    return plan


async def _version(
    session: AsyncSession, *, plan: WorkflowPlan, version_id: uuid.UUID | None
) -> WorkflowVersion:
    """Версия плана: заданная или активная."""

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
    """План версии: ноды, рёбра и лимиты."""

    return PlanDefinition.model_validate(version.definition)


async def _definition_of_run(session: AsyncSession, *, run: WorkflowRun) -> PlanDefinition:
    """План версии прогона."""

    version = await session.get(WorkflowVersion, run.version_id)
    if version is None:
        raise PlanNotFoundError("Версия плана прогона не найдена")
    return _definition(version)


async def _lock_run(session: AsyncSession, *, run: WorkflowRun) -> WorkflowRun:
    """Прогон под блокировкой строки: два сигнала не создадут две попытки (D10)."""

    locked = (
        await session.execute(select(WorkflowRun).where(WorkflowRun.id == run.id).with_for_update())
    ).scalar_one_or_none()
    return locked if locked is not None else run


async def _active_attempt(session: AsyncSession, *, run: WorkflowRun) -> NodeAttempt | None:
    """Активная попытка прогона; None, если её нет."""

    return await active_attempt(session, run=run)


async def _last_attempt(
    session: AsyncSession, *, run: WorkflowRun, node_key: str
) -> NodeAttempt | None:
    """Последняя попытка ноды прогона; None, если её не было."""

    stmt = (
        select(NodeAttempt)
        .where(NodeAttempt.run_id == run.id, NodeAttempt.node_key == node_key)
        .order_by(NodeAttempt.attempt.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _change_task_status(session: AsyncSession, *, run: WorkflowRun, new_status: str) -> None:
    """Меняет статус задачи прогона; итоговая задача не меняется."""

    task = await session.get(Task, run.task_id)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return
    await change_task_status(
        session,
        workspace_id=run.workspace_id,
        task=task,
        new_status=new_status,
    )


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _now() -> datetime:
    return datetime.now(UTC)
