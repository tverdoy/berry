"""Исполнения узлов DAG (`NodeExecution`): создание, lease, `visit_seq`/`retry_seq` (v2, D1, D3)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession, AgentTurn
from app.agent.turns import request_cancel
from app.core.config import get_settings
from app.core.errors import ConflictError, ValidationError
from app.events.publisher import publish
from app.observability.metrics import record_workflow_node_attempt
from app.tools.contracts import SANDBOX_STOPPED
from app.tools.events import SANDBOX_RUN_STOPPED
from app.tools.models import SandboxRun
from app.workflow.budgets import (
    BudgetExhaustedError,
    CircuitBreakerOpenError,
    IterationLimitReachedError,
    check_budget,
    check_limits,
    circuit_breaker_status,
)
from app.workflow.catalog import AgentNode, PlanNode
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_CANCELLED,
    ATTEMPT_FAILED,
    ATTEMPT_FINAL_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_WAITING_HUMAN,
    ERROR_EXECUTOR_LOST,
    ERROR_NODE_TIMEOUT,
    RETRYABLE_ATTEMPT_ERROR_CODES,
    RUN_ACTIVE_STATUSES,
)
from app.workflow.events import NODE_FINISHED, NODE_STARTED
from app.workflow.models import ExecutionRun, NodeExecution

REASON_CANCELLED = "cancelled"


class AttemptConflictError(ConflictError):
    """Узел уже активен или его взял другой исполнитель."""


async def get_attempt(session: AsyncSession, *, attempt_id: uuid.UUID) -> NodeExecution:
    execution = await session.get(NodeExecution, attempt_id)
    if execution is None:
        raise ConflictError(f"Узел исполнения не найден: {attempt_id}")
    return execution


async def active_executions(session: AsyncSession, *, run: ExecutionRun) -> list[NodeExecution]:
    """Все активные узлы прогона (может быть несколько при `parallel_fanout`)."""

    stmt = (
        select(NodeExecution)
        .where(
            NodeExecution.run_id == run.id,
            NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
        )
        .order_by(NodeExecution.created_at, NodeExecution.id)
    )
    return list((await session.execute(stmt)).scalars().all())


async def active_attempt(session: AsyncSession, *, run: ExecutionRun) -> NodeExecution | None:
    """Первый активный узел прогона; None, если активных узлов нет."""

    items = await active_executions(session, run=run)
    return items[0] if items else None


async def list_attempts(session: AsyncSession, *, run: ExecutionRun) -> list[NodeExecution]:
    """Все узлы исполнения прогона в детерминированном порядке создания."""

    stmt = (
        select(NodeExecution)
        .where(NodeExecution.run_id == run.id)
        .order_by(NodeExecution.created_at, NodeExecution.node_key, NodeExecution.attempt)
    )
    return list((await session.execute(stmt)).scalars().all())


async def next_visit_seq(session: AsyncSession, *, run: ExecutionRun, node_key: str) -> int:
    """Следующий номер визита узла (`visit_seq`), растущий при rework."""

    current = (
        await session.execute(
            select(func.coalesce(func.max(NodeExecution.visit_seq), 0)).where(
                NodeExecution.run_id == run.id,
                NodeExecution.node_key == node_key,
            )
        )
    ).scalar_one()
    return int(current) + 1


async def next_attempt_number(session: AsyncSession, *, run: ExecutionRun, node_key: str) -> int:
    """Монотонный номер исполнения узла в прогоне."""

    current = (
        await session.execute(
            select(func.coalesce(func.max(NodeExecution.attempt), 0)).where(
                NodeExecution.run_id == run.id,
                NodeExecution.node_key == node_key,
            )
        )
    ).scalar_one()
    return int(current) + 1


async def create_attempt(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    node: PlanNode,
    input_payload: Mapping[str, Any] | None = None,
    visit_seq: int | None = None,
    retry_seq: int = 0,
    fanout_group_id: uuid.UUID | None = None,
    parent_execution_id: uuid.UUID | None = None,
    from_role: str | None = None,
    source: str = "agent",
    git_branch: str | None = None,
    check_breaker: bool = True,
) -> NodeExecution:
    """Создаёт `NodeExecution` с проверкой бюджета, `max_iterations` и `circuit_breaker`."""

    if run.status not in RUN_ACTIVE_STATUSES:
        raise AttemptConflictError("Прогон не активен: узел не создаётся")

    target_visit = (
        visit_seq
        if visit_seq is not None
        else await next_visit_seq(session, run=run, node_key=node.key)
    )
    existing = (
        await session.execute(
            select(NodeExecution).where(
                NodeExecution.run_id == run.id,
                NodeExecution.node_key == node.key,
                NodeExecution.visit_seq == target_visit,
                NodeExecution.retry_seq == retry_seq,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    # Проверка лимитов и circuit breaker выполняется на КАЖДОМ запуске узла, включая ретраи (D12).
    limits = check_limits(run)
    if limits.iteration_limit_reached:
        raise IterationLimitReachedError()

    if check_breaker:
        breaker = await circuit_breaker_status(session, run=run)
        if breaker.opened:
            raise CircuitBreakerOpenError()

    budget = await check_budget(session, run=run)
    if budget.exhausted:
        raise BudgetExhaustedError()

    # Один и тот же node_key не может иметь два активных исполнения одновременно.
    same_node_active = (
        await session.execute(
            select(NodeExecution.id).where(
                NodeExecution.run_id == run.id,
                NodeExecution.node_key == node.key,
                NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
            )
        )
    ).scalar_one_or_none()
    if same_node_active is not None:
        raise AttemptConflictError(f"Узел {node.key} уже активен в прогоне")

    attempt_num = await next_attempt_number(session, run=run, node_key=node.key)
    payload = dict(input_payload or {})
    execution = NodeExecution(
        run_id=run.id,
        task_id=run.task_id,
        plan_version_id=run.version_id,
        node_key=node.key,
        node_type=node.type,
        role_key=node.role if isinstance(node, AgentNode) else None,
        from_role=from_role,
        source=source,
        visit_seq=target_visit,
        retry_seq=retry_seq,
        attempt=attempt_num,
        fanout_group_id=fanout_group_id,
        parent_execution_id=parent_execution_id,
        git_branch=git_branch,
        status=ATTEMPT_QUEUED,
        input_payload=payload,
    )
    session.add(execution)
    await session.flush()

    run.current_node_key = node.key
    run.current_execution_id = execution.id
    run.iterations += 1
    await session.flush()

    await publish(
        session,
        event_type=NODE_STARTED,
        payload={
            "entity_id": str(execution.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "node_key": execution.node_key,
            "node_type": execution.node_type,
            "profile_key": execution.role_key,
            "visit_seq": execution.visit_seq,
            "retry_seq": execution.retry_seq,
            "fanout_group_id": str(fanout_group_id) if fanout_group_id is not None else None,
            "status": execution.status,
            "payload_size": payload_size(payload),
        },
        idempotency_key=f"node_execution:{execution.id}:started",
        workspace_id=run.workspace_id,
    )
    return execution


async def claim_attempt(
    session: AsyncSession,
    *,
    attempt: NodeExecution,
    owner: str,
    lease_seconds: int | None = None,
) -> NodeExecution:
    """Выдаёт узел исполнителю под lease и переводит его в `running` (FOR UPDATE SKIP LOCKED)."""

    settings = get_settings()
    lease = lease_seconds if lease_seconds is not None else int(settings.workflow_lease_seconds)
    timeout = int(settings.workflow_node_timeout_seconds)
    moment = _now()

    row = (
        await session.execute(
            select(NodeExecution)
            .where(NodeExecution.id == attempt.id)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise AttemptConflictError("Узел занят другим исполнителем")
    if row.status != ATTEMPT_QUEUED:
        raise AttemptConflictError(f"Узел нельзя взять в работу: статус {row.status}")

    row.status = ATTEMPT_RUNNING
    row.lease_owner = owner
    row.lease_expires_at = moment + timedelta(seconds=lease)
    row.heartbeat_at = moment
    row.started_at = row.started_at or moment
    row.deadline_at = moment + timedelta(seconds=timeout)
    await session.flush()
    return row


async def heartbeat_attempt(
    session: AsyncSession,
    *,
    attempt: NodeExecution,
    lease_seconds: int | None = None,
) -> NodeExecution:
    """Продлевает lease работающего узла."""

    lease = (
        lease_seconds if lease_seconds is not None else int(get_settings().workflow_lease_seconds)
    )
    if attempt.status != ATTEMPT_RUNNING:
        raise AttemptConflictError("Продлить lease можно только у работающего узла")
    moment = _now()
    attempt.lease_expires_at = moment + timedelta(seconds=lease)
    attempt.heartbeat_at = moment
    await session.flush()
    return attempt


async def mark_waiting_human(session: AsyncSession, *, attempt: NodeExecution) -> NodeExecution:
    """Переводит узел в `waiting_human`, освобождая lease исполнителя."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    attempt.status = ATTEMPT_WAITING_HUMAN
    attempt.lease_owner = None
    attempt.lease_expires_at = None
    await session.flush()
    return attempt


async def finish_attempt(
    session: AsyncSession,
    *,
    attempt: NodeExecution,
    status: str,
    outcome: str | None = None,
    error_code: str | None = None,
    output_payload: Mapping[str, Any] | None = None,
    head_commit_sha: str | None = None,
) -> NodeExecution:
    """Атомарно завершает `NodeExecution` под `FOR UPDATE` и публикует `workflow.node_finished`."""

    if status not in ATTEMPT_FINAL_STATUSES:
        raise ValidationError(f"Неизвестный итоговый статус узла: {status}")

    locked = (
        await session.execute(
            select(NodeExecution).where(NodeExecution.id == attempt.id).with_for_update()
        )
    ).scalar_one_or_none()
    target = locked if locked is not None else attempt
    if target.status in ATTEMPT_FINAL_STATUSES:
        return target

    moment = _now()
    started = target.started_at or target.created_at
    duration = max(0.0, (moment - started).total_seconds())

    target.status = status
    target.outcome = outcome
    target.error_code = error_code
    if output_payload is not None:
        target.output_payload = dict(output_payload)
    if head_commit_sha is not None:
        target.head_commit_sha = head_commit_sha
    target.finished_at = moment
    target.lease_owner = None
    target.lease_expires_at = None
    await session.flush()

    run = await session.get(ExecutionRun, target.run_id)
    await publish(
        session,
        event_type=NODE_FINISHED,
        payload={
            "entity_id": str(target.id),
            "workspace_id": str(run.workspace_id) if run is not None else "",
            "project_id": str(run.project_id) if run is not None else "",
            "task_id": str(target.task_id),
            "run_id": str(target.run_id),
            "node_key": target.node_key,
            "node_type": target.node_type,
            "profile_key": target.role_key,
            "visit_seq": int(target.visit_seq),
            "retry_seq": int(target.retry_seq),
            "status": target.status,
            "outcome": target.outcome,
            "error_code": target.error_code,
            "duration_ms": int(duration * 1000),
            "payload_size": payload_size(target.output_payload),
        },
        idempotency_key=f"node_execution:{target.id}:finished",
        workspace_id=run.workspace_id if run is not None else None,
    )
    record_workflow_node_attempt(
        node_type=target.node_type, result=target.status, duration=duration
    )
    return target


async def cancel_attempt(
    session: AsyncSession, *, attempt: NodeExecution, error_code: str | None = None
) -> NodeExecution:
    """Отменяет узел: статус `cancelled`, прерывает ход и помечает песочницу остановленной."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    finished = await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_CANCELLED,
        error_code=error_code,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return finished


async def lose_executor(session: AsyncSession, *, attempt: NodeExecution) -> NodeExecution:
    """Lease истёк: переводит узел в `failed` с кодом `executor_lost`."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    finished = await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        outcome="failure",
        error_code=ERROR_EXECUTOR_LOST,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return finished


async def expire_attempt(session: AsyncSession, *, attempt: NodeExecution) -> NodeExecution:
    """Срок узла истёк: переводит узел в `failed` с кодом `node_timeout`."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    finished = await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        outcome="failure",
        error_code=ERROR_NODE_TIMEOUT,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return finished


def max_retries_for(node: PlanNode) -> int:
    """Предел транзиентных ретраев внутри одного визита узла (v2, D3)."""

    if node.max_retries is not None:
        return int(node.max_retries)
    if node.max_attempts is not None:
        return max(0, int(node.max_attempts) - 1)
    return max(0, int(get_settings().workflow_max_attempts) - 1)


def should_retry(*, attempt: NodeExecution, node: PlanNode, error_code: str | None) -> bool:
    """Повторяется ли узел в рамках текущего визита: сравнивает `retry_seq < max_retries`."""

    if error_code is None or error_code not in RETRYABLE_ATTEMPT_ERROR_CODES:
        return False
    return int(attempt.retry_seq) < max_retries_for(node)


def payload_size(payload: Mapping[str, Any] | None) -> int:
    if not payload:
        return 0
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


async def _request_turn_cancel(session: AsyncSession, *, turn_id: uuid.UUID) -> None:
    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        return
    try:
        await request_cancel(session, turn=turn)
    except ConflictError:
        return


async def _stop_turn_sandbox(session: AsyncSession, *, turn_id: uuid.UUID, reason: str) -> None:
    run = (
        await session.execute(
            select(SandboxRun).where(SandboxRun.turn_id == turn_id).with_for_update()
        )
    ).scalar_one_or_none()
    if run is None or run.status == SANDBOX_STOPPED:
        return

    moment = _now()
    run.status = SANDBOX_STOPPED
    run.reason = reason
    run.finished_at = moment
    await session.flush()

    agent_session = await session.get(AgentSession, run.session_id)
    await publish(
        session,
        event_type=SANDBOX_RUN_STOPPED,
        payload={
            "entity_id": str(run.id),
            "session_id": str(run.session_id),
            "turn_id": str(run.turn_id),
            "status": SANDBOX_STOPPED,
            "duration_ms": _duration_ms(run.started_at, moment),
            "reason": reason,
        },
        idempotency_key=f"sandbox_run:{run.id}:stopped",
        workspace_id=agent_session.workspace_id if agent_session is not None else None,
    )


def _duration_ms(started_at: datetime | None, finished_at: datetime) -> int | None:
    if started_at is None:
        return None
    return max(0, int((finished_at - started_at).total_seconds() * 1000))


def _now() -> datetime:
    return datetime.now(UTC)
