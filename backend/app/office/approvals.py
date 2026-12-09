"""Подтверждения офиса: вызов тулза, безмодельная приёмка и смена версии плана (v2, D6, D7).

Без polling-циклов (`wait_for_decision` и `worker/pool.py` удалены):
- `tool_call` и интерактивный `request_acceptance` используют durable suspend (`waiting_human`)
  и возобновляются задачей `agent.resume_turn` при решении человека;
- безмодельные `human_approval` и `plan_change` имеют `session_id=None, turn_id=None`,
  привязаны реальными FK к `execution_runs` / `node_executions` и продвигают DAG сигналом
  `execution.tick`;
- истечение срока в `decide_approval` фиксируется в отдельной транзакции ДО возврата 409,
  чтобы откат `TransactionalRoute` не терял переход в `expired`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.stream import append_event, approval_requested_data, approval_resolved_data
from app.agent.turns import enqueue_resume_turn
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.errors import ConflictError, ValidationError
from app.core.redaction import redact
from app.events.publisher import publish
from app.observability.metrics import record_approval
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
)
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_CANCELLED as EVENT_APPROVAL_CANCELLED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.office.events import (
    APPROVAL_EXPIRED as EVENT_APPROVAL_EXPIRED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.office.models import Approval, Task
from app.office.workflow_signals import signal_advance

DECISION_APPROVE = "approve"
DECISION_DENY = "deny"
DECISIONS = (DECISION_APPROVE, DECISION_DENY)

_RESOLVED_EVENTS: dict[str, str] = {
    APPROVAL_APPROVED: EVENT_APPROVAL_APPROVED,
    APPROVAL_DENIED: EVENT_APPROVAL_DENIED,
    APPROVAL_EXPIRED: EVENT_APPROVAL_EXPIRED,
    APPROVAL_CANCELLED: EVENT_APPROVAL_CANCELLED,
}

_RESOLVED_KEY_SUFFIX: dict[str, str] = {
    APPROVAL_APPROVED: "approved",
    APPROVAL_DENIED: "denied",
    APPROVAL_EXPIRED: "expired",
    APPROVAL_CANCELLED: "cancelled",
}


def approval_expiry(*, now: datetime, timeout_seconds: int, deadline: datetime | None) -> datetime:
    expires = now + timedelta(seconds=timeout_seconds)
    if deadline is not None and deadline < expires:
        return deadline
    return expires


def _default_timeout(kind: str) -> int:
    settings = get_settings()
    if kind == APPROVAL_KIND_TASK_ACCEPTANCE:
        return settings.office_acceptance_timeout_seconds
    if kind == APPROVAL_KIND_PLAN_CHANGE:
        return settings.workflow_plan_approval_timeout_seconds
    return settings.agent_approval_timeout_seconds


def _validate_kind(
    kind: str,
    *,
    session_id: uuid.UUID | None,
    turn_id: uuid.UUID | None,
    tool_call_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
    step_id: uuid.UUID | None,
    plan_version_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    execution_run_id: uuid.UUID | None,
    node_execution_id: uuid.UUID | None,
) -> None:
    if kind == APPROVAL_KIND_PLAN_CHANGE:
        if (
            task_id is None
            or plan_version_id is None
            or (run_id is None and execution_run_id is None)
        ):
            raise ValidationError(
                "Подтверждение версии плана требует ссылки на задачу, прогон и версию"
            )
        return
    if kind == APPROVAL_KIND_TOOL_CALL:
        if session_id is None or turn_id is None:
            raise ValidationError("Подтверждение вызова тулза требует ссылку на сессию и ход")
        if tool_call_id is None:
            raise ValidationError("Подтверждение вызова тулза требует ссылку на вызов")
        return
    if kind == APPROVAL_KIND_TASK_ACCEPTANCE:
        if task_id is None or (step_id is None and node_execution_id is None):
            raise ValidationError("Подтверждение приёмки требует ссылку на задачу и узел/шаг")
        return
    raise ValidationError(f"Недопустимый вид подтверждения: {kind}")


async def _project_id(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None,
    session_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
) -> uuid.UUID | None:
    if project_id is not None:
        return project_id
    if session_id is not None:
        return (
            await session.execute(
                select(AgentSession.project_id).where(AgentSession.id == session_id)
            )
        ).scalar_one_or_none()
    if task_id is not None:
        return (
            await session.execute(select(Task.project_id).where(Task.id == task_id))
        ).scalar_one_or_none()
    return None


async def create_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    session_id: uuid.UUID | None = None,
    turn_id: uuid.UUID | None = None,
    kind: str = APPROVAL_KIND_TOOL_CALL,
    tool_call_id: uuid.UUID | None = None,
    tool_name: str | None = None,
    arguments: dict[str, Any] | None = None,
    task_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
    plan_version_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    execution_run_id: uuid.UUID | None = None,
    node_execution_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    summary: str | None = None,
    deadline: datetime | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> Approval:
    """Создаёт запрос подтверждения (включая безмодельные с `session_id=None, turn_id=None`)."""

    _validate_kind(
        kind,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        task_id=task_id,
        step_id=step_id,
        plan_version_id=plan_version_id,
        run_id=run_id,
        execution_run_id=execution_run_id,
        node_execution_id=node_execution_id,
    )
    timeout = timeout_seconds if timeout_seconds is not None else _default_timeout(kind)
    moment = now or datetime.now(UTC)
    redacted_args = redact(arguments) if arguments is not None else None
    approval = Approval(
        kind=kind,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        arguments=arguments,
        arguments_redacted=redacted_args if isinstance(redacted_args, dict) else None,
        task_id=task_id,
        step_id=step_id,
        plan_version_id=plan_version_id,
        run_id=run_id,
        execution_run_id=execution_run_id,
        node_execution_id=node_execution_id,
        summary=summary,
        status=APPROVAL_PENDING,
        requested_at=moment,
        expires_at=approval_expiry(now=moment, timeout_seconds=timeout, deadline=deadline),
    )
    session.add(approval)
    await session.flush()
    resolved_project_id = await _project_id(
        session,
        project_id=project_id,
        session_id=session_id,
        task_id=task_id,
    )
    effective_run_id = execution_run_id or run_id
    await publish(
        session,
        event_type=EVENT_APPROVAL_REQUESTED,
        payload={
            "entity_id": str(approval.id),
            "kind": approval.kind,
            "workspace_id": str(workspace_id),
            "project_id": str(resolved_project_id) if resolved_project_id else None,
            "session_id": str(session_id) if session_id is not None else None,
            "turn_id": str(turn_id) if turn_id is not None else None,
            "tool_call_id": str(tool_call_id) if tool_call_id is not None else None,
            "tool_name": tool_name,
            "task_id": str(task_id) if task_id is not None else None,
            "step_id": str(step_id) if step_id is not None else None,
            "node_execution_id": str(node_execution_id) if node_execution_id is not None else None,
            "run_id": str(effective_run_id) if effective_run_id is not None else None,
            "plan_version_id": str(plan_version_id) if plan_version_id is not None else None,
            "status": APPROVAL_PENDING,
            "expires_at": approval.expires_at.isoformat(),
        },
        idempotency_key=f"approval:{approval.id}:requested",
        workspace_id=workspace_id,
    )
    if session_id is None or turn_id is None:
        return approval
    await append_event(
        session,
        session_id=session_id,
        turn_id=turn_id,
        type=STREAM_APPROVAL_REQUESTED,
        data=dict(
            approval_requested_data(
                approval_id=approval.id,
                kind=approval.kind,
                tool_call_id=tool_call_id,
                turn_id=turn_id,
                tool_name=tool_name,
                status=APPROVAL_PENDING,
                expires_at=approval.expires_at.isoformat(),
            )
        ),
    )
    return approval


async def decide_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    decision: str,
    decided_by: uuid.UUID,
    comment: str | None = None,
    now: datetime | None = None,
) -> Approval:
    """Атомарно принимает решение по подтверждению; при просрочке фиксирует `expired` ДО 409."""

    if decision not in DECISIONS:
        raise ValidationError(f"Недопустимое решение по запросу подтверждения: {decision}")
    moment = now or datetime.now(UTC)
    if moment >= approval.expires_at:
        # Фиксируем переход в `expired` в изолированной транзакции, чтобы откат HTTP-запроса
        # на 409 не терял истечение срока и событие `approval.expired` (v2, D6).
        expired = await _expire_isolated(
            session, workspace_id=workspace_id, approval=approval, now=moment
        )
        if expired:
            raise ConflictError("Срок ожидания подтверждения истёк")
        raise _conflict(approval)

    status = APPROVAL_APPROVED if decision == DECISION_APPROVE else APPROVAL_DENIED
    decided = await _transition(
        session,
        approval=approval,
        values={
            "status": status,
            "decided_at": moment,
            "decided_by": decided_by,
            "comment": comment,
        },
    )
    if not decided:
        raise _conflict(approval)
    wait_seconds = max(0.0, (moment - approval.requested_at).total_seconds())
    record_approval(kind=approval.kind, result=approval.status, wait_seconds=wait_seconds)
    await _publish_resolved(session, workspace_id=workspace_id, approval=approval)
    if approval.turn_id is not None:
        turn = await session.get(AgentTurn, approval.turn_id)
        if turn is not None and turn.status == TURN_WAITING_HUMAN:
            await enqueue_resume_turn(session, turn=turn)
    if approval.task_id is not None:
        await signal_advance(session, task_id=approval.task_id)
    return approval


async def expire_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> Approval:
    """Переводит запрос в `expired` и при необходимости будит приостановленный ход."""

    expired = await _expire(session, workspace_id=workspace_id, approval=approval, now=now)
    if expired and approval.turn_id is not None:
        turn = await session.get(AgentTurn, approval.turn_id)
        if turn is not None and turn.status == TURN_WAITING_HUMAN:
            await enqueue_resume_turn(session, turn=turn)
    return approval


async def cancel_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> Approval:
    await _cancel(session, workspace_id=workspace_id, approval=approval, now=now)
    return approval


async def cancel_pending_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    turn_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    result = await session.execute(
        select(Approval).where(
            Approval.turn_id == turn_id,
            Approval.status == APPROVAL_PENDING,
        )
    )
    approvals = list(result.scalars().all())
    moment = now or datetime.now(UTC)
    cancelled = 0
    for approval in approvals:
        await cancel_approval(session, workspace_id=workspace_id, approval=approval, now=moment)
        if approval.status == APPROVAL_CANCELLED:
            cancelled += 1
    return cancelled


async def cancel_node_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    node_execution_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    """Отменяет ожидающие подтверждения конкретного `NodeExecution` (например, при `fail_fast`)."""

    result = await session.execute(
        select(Approval).where(
            Approval.node_execution_id == node_execution_id,
            Approval.status == APPROVAL_PENDING,
        )
    )
    approvals = list(result.scalars().all())
    moment = now or datetime.now(UTC)
    cancelled = 0
    for approval in approvals:
        await cancel_approval(session, workspace_id=workspace_id, approval=approval, now=moment)
        if approval.status == APPROVAL_CANCELLED:
            cancelled += 1
    return cancelled


async def list_session_approvals(session: AsyncSession, *, session_id: uuid.UUID) -> list[Approval]:
    result = await session.execute(select(Approval).where(Approval.session_id == session_id))
    return list(result.scalars().all())


async def list_task_approvals(
    session: AsyncSession, *, task_id: uuid.UUID, step_ids: Sequence[uuid.UUID] = ()
) -> list[Approval]:
    conditions = [Approval.task_id == task_id]
    if step_ids:
        conditions.append(Approval.step_id.in_(step_ids))
    result = await session.execute(
        select(Approval).where(or_(*conditions)).order_by(Approval.requested_at)
    )
    return list(result.scalars().all())


async def cancel_task_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    step_ids: Sequence[uuid.UUID] = (),
    now: datetime | None = None,
) -> int:
    moment = now or datetime.now(UTC)
    cancelled = 0
    for approval in await list_task_approvals(session, task_id=task_id, step_ids=step_ids):
        if approval.status != APPROVAL_PENDING:
            continue
        await cancel_approval(session, workspace_id=workspace_id, approval=approval, now=moment)
        if approval.status == APPROVAL_CANCELLED:
            cancelled += 1
    return cancelled


async def _expire_isolated(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime,
) -> bool:
    """Фиксирует `expired` вне откатываемой транзакции вызывающего (если запись уже в БД)."""

    factory = get_session_factory()
    async with factory() as exp_session:
        fresh = await exp_session.get(Approval, approval.id)
        if fresh is not None:
            expired = await _expire(exp_session, workspace_id=workspace_id, approval=fresh, now=now)
            if expired and fresh.turn_id is not None:
                turn = await exp_session.get(AgentTurn, fresh.turn_id)
                if turn is not None and turn.status == TURN_WAITING_HUMAN:
                    await enqueue_resume_turn(exp_session, turn=turn)
            await exp_session.commit()
            await session.refresh(approval)
            return expired
    # Fallback для юнит/интеграционных тестов, где approval создан в незакоммиченной транзакции.
    expired = await _expire(session, workspace_id=workspace_id, approval=approval, now=now)
    if expired:
        await session.commit()
    return expired


async def _cancel(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> bool:
    cancelled = await _transition(
        session,
        approval=approval,
        values={"status": APPROVAL_CANCELLED, "decided_at": now or datetime.now(UTC)},
    )
    if not cancelled:
        return False
    await _publish_resolved(session, workspace_id=workspace_id, approval=approval)
    return True


async def _transition(
    session: AsyncSession,
    *,
    approval: Approval,
    values: dict[str, Any],
) -> bool:
    result = await session.execute(
        update(Approval)
        .where(Approval.id == approval.id, Approval.status == APPROVAL_PENDING)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(approval)
    return isinstance(result, CursorResult) and result.rowcount > 0


def _conflict(approval: Approval) -> ConflictError:
    if approval.status == APPROVAL_EXPIRED:
        return ConflictError("Срок ожидания подтверждения истёк")
    return ConflictError("По запросу подтверждения уже принято решение")


async def _expire(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> bool:
    moment = now or datetime.now(UTC)
    expired = await _transition(
        session,
        approval=approval,
        values={"status": APPROVAL_EXPIRED, "decided_at": moment},
    )
    if not expired:
        return False
    wait_seconds = max(0.0, (moment - approval.requested_at).total_seconds())
    record_approval(kind=approval.kind, result=APPROVAL_EXPIRED, wait_seconds=wait_seconds)
    await _publish_resolved(session, workspace_id=workspace_id, approval=approval)
    return True


async def _publish_resolved(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    project_id: uuid.UUID | None = None,
) -> None:
    event_type = _RESOLVED_EVENTS[approval.status]
    suffix = _RESOLVED_KEY_SUFFIX[approval.status]
    comment = approval.comment or ""
    resolved_project_id = await _project_id(
        session,
        project_id=project_id,
        session_id=approval.session_id,
        task_id=approval.task_id,
    )
    effective_run_id = approval.execution_run_id or approval.run_id
    await publish(
        session,
        event_type=event_type,
        payload={
            "entity_id": str(approval.id),
            "kind": approval.kind,
            "workspace_id": str(workspace_id),
            "project_id": str(resolved_project_id) if resolved_project_id else None,
            "session_id": str(approval.session_id) if approval.session_id else None,
            "turn_id": str(approval.turn_id) if approval.turn_id else None,
            "tool_call_id": str(approval.tool_call_id) if approval.tool_call_id else None,
            "tool_name": approval.tool_name,
            "task_id": str(approval.task_id) if approval.task_id is not None else None,
            "step_id": str(approval.step_id) if approval.step_id is not None else None,
            "node_execution_id": (
                str(approval.node_execution_id) if approval.node_execution_id is not None else None
            ),
            "run_id": str(effective_run_id) if effective_run_id is not None else None,
            "plan_version_id": (
                str(approval.plan_version_id) if approval.plan_version_id is not None else None
            ),
            "status": approval.status,
            "decided_by": str(approval.decided_by) if approval.decided_by is not None else None,
            "comment_length": len(comment),
        },
        idempotency_key=f"approval:{approval.id}:{suffix}",
        workspace_id=workspace_id,
    )
    if approval.session_id is None or approval.turn_id is None:
        return
    await append_event(
        session,
        session_id=approval.session_id,
        turn_id=approval.turn_id,
        type=STREAM_APPROVAL_RESOLVED,
        data=dict(
            approval_resolved_data(
                approval_id=approval.id,
                kind=approval.kind,
                tool_call_id=approval.tool_call_id,
                turn_id=approval.turn_id,
                tool_name=approval.tool_name,
                status=approval.status,
                decided_at=approval.decided_at.isoformat() if approval.decided_at else None,
                decided_by=str(approval.decided_by) if approval.decided_by is not None else None,
                comment=approval.comment,
            )
        ),
    )
