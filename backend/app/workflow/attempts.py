"""Попытка ноды плана: создание, lease, heartbeat, срок, ретраи и идемпотентность (D8, D13).

Попытка — единица исполнения ноды: у прогона не больше одной активной попытки, а номер
попытки задаёт порядок повторов ноды. Исполнитель берёт попытку под lease, продлевает
его heartbeat'ом и освобождает при завершении; истёкший lease означает потерю исполнителя.

Содержимое payload попытки в события, метрики и спаны не попадает: публикуется только
размер (D14). Все изменения идут в транзакции вызывающего: коммит — у вызывающего.
"""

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
from app.workflow.budgets import BudgetExhaustedError, check_budget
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
from app.workflow.events import ATTEMPT_FINISHED, ATTEMPT_STARTED
from app.workflow.models import NodeAttempt, WorkflowRun

# Причина остановки песочницы хода по отмене или таймауту ноды (D8).
REASON_CANCELLED = "cancelled"


class AttemptConflictError(ConflictError):
    """У прогона уже есть активная попытка или попытку взял другой исполнитель (D8)."""


async def get_attempt(session: AsyncSession, *, attempt_id: uuid.UUID) -> NodeAttempt:
    """Попытка по идентификатору; 404, если попытки нет."""

    attempt = await session.get(NodeAttempt, attempt_id)
    if attempt is None:
        raise ConflictError(f"Попытка не найдена: {attempt_id}")
    return attempt


async def active_attempt(session: AsyncSession, *, run: WorkflowRun) -> NodeAttempt | None:
    """Активная попытка прогона; None, если её нет."""

    stmt = select(NodeAttempt).where(
        NodeAttempt.run_id == run.id,
        NodeAttempt.status.in_(ATTEMPT_ACTIVE_STATUSES),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_attempts(session: AsyncSession, *, run: WorkflowRun) -> list[NodeAttempt]:
    """Попытки прогона в порядке создания."""

    stmt = (
        select(NodeAttempt)
        .where(NodeAttempt.run_id == run.id)
        .order_by(NodeAttempt.created_at, NodeAttempt.node_key, NodeAttempt.attempt)
    )
    return list((await session.execute(stmt)).scalars().all())


async def next_attempt_number(session: AsyncSession, *, run: WorkflowRun, node_key: str) -> int:
    """Следующий номер попытки ноды: число уже созданных попыток плюс один."""

    current = (
        await session.execute(
            select(func.coalesce(func.max(NodeAttempt.attempt), 0)).where(
                NodeAttempt.run_id == run.id,
                NodeAttempt.node_key == node_key,
            )
        )
    ).scalar_one()
    return int(current) + 1


async def create_attempt(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    node: PlanNode,
    input_payload: Mapping[str, Any] | None = None,
    attempt_number: int | None = None,
) -> NodeAttempt:
    """Создаёт попытку ноды плана и публикует `workflow.attempt_started` (D8).

    Повторный вызов с тем же номером возвращает существующую попытку: запись и событие
    не дублируются. Пока у прогона есть активная попытка, новая не создаётся.
    Перед созданием проверяется бюджет прогона: при исчерпании попытка не создаётся.
    """

    if run.status not in RUN_ACTIVE_STATUSES:
        raise AttemptConflictError("Прогон не активен: попытка не создаётся")

    if attempt_number is not None:
        existing = (
            await session.execute(
                select(NodeAttempt).where(
                    NodeAttempt.run_id == run.id,
                    NodeAttempt.node_key == node.key,
                    NodeAttempt.attempt == attempt_number,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    budget = await check_budget(session, run=run)
    if budget.exhausted:
        raise BudgetExhaustedError()

    if await active_attempt(session, run=run) is not None:
        raise AttemptConflictError("У прогона уже есть активная попытка")

    number = (
        attempt_number
        if attempt_number is not None
        else await next_attempt_number(session, run=run, node_key=node.key)
    )
    payload = dict(input_payload or {})
    attempt = NodeAttempt(
        run_id=run.id,
        task_id=run.task_id,
        node_key=node.key,
        node_type=node.type,
        role_key=node.role if isinstance(node, AgentNode) else None,
        attempt=number,
        status=ATTEMPT_QUEUED,
        input_payload=payload,
    )
    session.add(attempt)
    await session.flush()

    run.current_node_key = node.key
    run.current_attempt_id = attempt.id
    run.iterations += 1
    await session.flush()

    await publish(
        session,
        event_type=ATTEMPT_STARTED,
        payload={
            "entity_id": str(attempt.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "run_id": str(run.id),
            "node_key": attempt.node_key,
            "node_type": attempt.node_type,
            "role_key": attempt.role_key,
            "attempt_number": attempt.attempt,
            "status": attempt.status,
            "payload_size": payload_size(payload),
        },
        idempotency_key=f"node_attempt:{attempt.id}:started",
        workspace_id=run.workspace_id,
    )
    return attempt


async def claim_attempt(
    session: AsyncSession,
    *,
    attempt: NodeAttempt,
    owner: str,
    lease_seconds: int | None = None,
) -> NodeAttempt:
    """Выдаёт попытку исполнителю под lease и переводит её в `running` (D8).

    Выдача идёт под блокировкой строки с пропуском занятых строк: два исполнителя не
    получат одну попытку. Вместе с lease задаётся срок ноды.
    """

    settings = get_settings()
    lease = lease_seconds if lease_seconds is not None else int(settings.workflow_lease_seconds)
    timeout = int(settings.workflow_node_timeout_seconds)
    moment = _now()

    row = (
        await session.execute(
            select(NodeAttempt)
            .where(NodeAttempt.id == attempt.id)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise AttemptConflictError("Попытка занята другим исполнителем")
    if row.status != ATTEMPT_QUEUED:
        raise AttemptConflictError(f"Попытку нельзя взять в работу: статус {row.status}")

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
    attempt: NodeAttempt,
    lease_seconds: int | None = None,
) -> NodeAttempt:
    """Продлевает lease работающей попытки (D8)."""

    lease = (
        lease_seconds if lease_seconds is not None else int(get_settings().workflow_lease_seconds)
    )
    if attempt.status != ATTEMPT_RUNNING:
        raise AttemptConflictError("Продлить lease можно только у работающей попытки")
    moment = _now()
    attempt.lease_expires_at = moment + timedelta(seconds=lease)
    attempt.heartbeat_at = moment
    await session.flush()
    return attempt


async def release_attempt(session: AsyncSession, *, attempt: NodeAttempt) -> NodeAttempt:
    """Освобождает lease попытки: владелец больше не исполняет её."""

    attempt.lease_owner = None
    attempt.lease_expires_at = None
    await session.flush()
    return attempt


async def mark_waiting_human(session: AsyncSession, *, attempt: NodeAttempt) -> NodeAttempt:
    """Переводит попытку в ожидание человека (D9)."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    attempt.status = ATTEMPT_WAITING_HUMAN
    await session.flush()
    return attempt


async def finish_attempt(
    session: AsyncSession,
    *,
    attempt: NodeAttempt,
    status: str,
    outcome: str | None = None,
    error_code: str | None = None,
    output_payload: Mapping[str, Any] | None = None,
) -> NodeAttempt:
    """Завершает попытку и публикует `workflow.attempt_finished` (D8).

    Завершённая попытка не меняется: повторный вызов возвращает её без нового события.
    """

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    if status not in ATTEMPT_FINAL_STATUSES:
        raise ValidationError(f"Неизвестный итоговый статус попытки: {status}")

    moment = _now()
    started = attempt.started_at or attempt.created_at
    duration = max(0.0, (moment - started).total_seconds())

    attempt.status = status
    attempt.outcome = outcome
    attempt.error_code = error_code
    if output_payload is not None:
        attempt.output_payload = dict(output_payload)
    attempt.finished_at = moment
    attempt.lease_owner = None
    attempt.lease_expires_at = None
    await session.flush()

    run = await session.get(WorkflowRun, attempt.run_id)
    await publish(
        session,
        event_type=ATTEMPT_FINISHED,
        payload={
            "entity_id": str(attempt.id),
            "workspace_id": str(run.workspace_id) if run is not None else "",
            "project_id": str(run.project_id) if run is not None else "",
            "task_id": str(attempt.task_id),
            "run_id": str(attempt.run_id),
            "node_key": attempt.node_key,
            "node_type": attempt.node_type,
            "attempt_number": attempt.attempt,
            "status": attempt.status,
            "outcome": attempt.outcome,
            "error_code": attempt.error_code,
            "duration_ms": int(duration * 1000),
            "payload_size": payload_size(attempt.output_payload),
        },
        idempotency_key=f"node_attempt:{attempt.id}:finished",
        workspace_id=run.workspace_id if run is not None else None,
    )
    record_workflow_node_attempt(
        node_type=attempt.node_type, result=attempt.status, duration=duration
    )
    return attempt


async def cancel_attempt(
    session: AsyncSession, *, attempt: NodeAttempt, error_code: str | None = None
) -> NodeAttempt:
    """Отменяет попытку: статус `cancelled`, ход получает запрос отмены (D10)."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_CANCELLED,
        error_code=error_code,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return attempt


async def lose_executor(session: AsyncSession, *, attempt: NodeAttempt) -> NodeAttempt:
    """Lease истёк, а попытка осталась работать: исполнитель потерян (D8)."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        error_code=ERROR_EXECUTOR_LOST,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return attempt


async def expire_attempt(session: AsyncSession, *, attempt: NodeAttempt) -> NodeAttempt:
    """Срок ноды истёк: попытка отказывает с кодом `node_timeout` (D8)."""

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    turn_id = attempt.turn_id
    await finish_attempt(
        session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        error_code=ERROR_NODE_TIMEOUT,
    )
    if turn_id is not None:
        await _request_turn_cancel(session, turn_id=turn_id)
        await _stop_turn_sandbox(session, turn_id=turn_id, reason=REASON_CANCELLED)
    return attempt


def max_attempts_for(node: PlanNode) -> int:
    """Предел попыток ноды: её собственное значение или настройка (D13)."""

    if node.max_attempts is not None:
        return int(node.max_attempts)
    return int(get_settings().workflow_max_attempts)


def should_retry(*, attempt: NodeAttempt, node: PlanNode, error_code: str | None) -> bool:
    """Повторяется ли нода: код повторяемый и число попыток меньше предела (D13)."""

    if error_code is None or error_code not in RETRYABLE_ATTEMPT_ERROR_CODES:
        return False
    return int(attempt.attempt) < max_attempts_for(node)


def payload_size(payload: Mapping[str, Any] | None) -> int:
    """Размер payload в байтах: в журнал попадает только размер, не значения (D14)."""

    if not payload:
        return 0
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


async def _request_turn_cancel(session: AsyncSession, *, turn_id: uuid.UUID) -> None:
    """Просит отменить ход попытки: завершённый ход отменять нечего."""

    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        return
    try:
        await request_cancel(session, turn=turn)
    except ConflictError:
        return


async def _stop_turn_sandbox(session: AsyncSession, *, turn_id: uuid.UUID, reason: str) -> None:
    """Останавливает песочницу хода: запись песочницы переходит в `stopped` (D8).

    Контейнер останавливает воркер в уборке песочниц: публичного помощника "остановить
    песочницу хода" в слое тулзов нет.
    """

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
