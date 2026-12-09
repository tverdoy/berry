"""Подтверждения офиса: вызов тулза и приёмка задачи (D6, D10, D11).

Подтверждение — узкая запись состояния в таблице `approvals`: она переживает перезапуск
воркера, решение приходит через API, а исполнитель опрашивает статус раз в
`BERRY_AGENT_APPROVAL_POLL_SECONDS` и проверяет отмену хода (D4).

Вид подтверждения (`kind`) разделяет два случая: `tool_call` — опасный вызов тулза,
`task_acceptance` — приёмка задачи. Решение, истечение срока и отмена конкурируют за
одну строку: итоговый статус меняется условным `UPDATE` из `pending`, поэтому
параллельное решение получает конфликт (409), а первое решение остаётся в журнале.

Аргументы вызова, описание результата приёмки и комментарий решения хранятся в состоянии,
но в события event log не попадают: там только идентификаторы, вид, статус, срок, кто
решил и длина комментария (D10, D11).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import (
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.stream import append_event, approval_requested_data, approval_resolved_data
from app.agent.turns import enqueue_resume_turn, is_turn_cancelled
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.errors import ConflictError, NotFoundError, ValidationError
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
from app.tools.contracts import ApprovalExpired, ToolCancelled
from app.worker.pool import WAIT_KIND_ACCEPTANCE, WAIT_KIND_APPROVAL, waiting_slot

# Решения человека по подтверждению.
DECISION_APPROVE = "approve"
DECISION_DENY = "deny"
DECISIONS = (DECISION_APPROVE, DECISION_DENY)

# Событие event log по итоговому статусу запроса.
_RESOLVED_EVENTS: dict[str, str] = {
    APPROVAL_APPROVED: EVENT_APPROVAL_APPROVED,
    APPROVAL_DENIED: EVENT_APPROVAL_DENIED,
    APPROVAL_EXPIRED: EVENT_APPROVAL_EXPIRED,
    APPROVAL_CANCELLED: EVENT_APPROVAL_CANCELLED,
}

# Суффикс ключа идемпотентности события решения.
_RESOLVED_KEY_SUFFIX: dict[str, str] = {
    APPROVAL_APPROVED: "approved",
    APPROVAL_DENIED: "denied",
    APPROVAL_EXPIRED: "expired",
    APPROVAL_CANCELLED: "cancelled",
}


def approval_expiry(*, now: datetime, timeout_seconds: int, deadline: datetime | None) -> datetime:
    """Срок ожидания подтверждения: минимум из настройки и дедлайна хода (D4).

    Дедлайн ограничивает срок: запрос подтверждения не живёт дольше хода, поэтому
    отказ с кодом `approval_timeout` достижим всегда.
    """

    expires = now + timedelta(seconds=timeout_seconds)
    if deadline is not None and deadline < expires:
        return deadline
    return expires


def _default_timeout(kind: str) -> int:
    """Срок ожидания по умолчанию для вида подтверждения (D4, D5, D7).

    Вызов тулза ждёт человека `BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS`, приёмка задачи —
    `BERRY_OFFICE_ACCEPTANCE_TIMEOUT_SECONDS` (D5), смена версии плана —
    `BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS` (D7).
    """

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
) -> None:
    """Проверяет поля подтверждения по его виду (D6, D7).

    Вызов тулза ссылается на вызов, приёмка задачи — на задачу и шаг, смена версии плана —
    на задачу, прогон и версию. Сессия и ход обязательны у вызова и приёмки: их создаёт ход
    агента; подтверждение версии плана может создать человек.
    """

    if kind == APPROVAL_KIND_PLAN_CHANGE:
        if task_id is None or plan_version_id is None or run_id is None:
            raise ValidationError(
                "Подтверждение версии плана требует ссылки на задачу, прогон и версию"
            )
        return
    if session_id is None or turn_id is None:
        raise ValidationError("Подтверждение требует ссылку на сессию и ход")
    if kind == APPROVAL_KIND_TOOL_CALL:
        if tool_call_id is None:
            raise ValidationError("Подтверждение вызова тулза требует ссылку на вызов")
        return
    if kind == APPROVAL_KIND_TASK_ACCEPTANCE:
        if task_id is None or step_id is None:
            raise ValidationError("Подтверждение приёмки требует ссылку на задачу и шаг")
        return
    raise ValidationError(f"Недопустимый вид подтверждения: {kind}")


async def _project_id(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None,
    session_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Проект подтверждения для события: из сессии агента или из задачи.

    Проект в подтверждении не хранится: он выводится из сессии или задачи, обязательных
    у каждого вида подтверждения (D6, D7).
    """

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
    project_id: uuid.UUID | None = None,
    summary: str | None = None,
    deadline: datetime | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> Approval:
    """Создаёт запрос подтверждения и публикует события запроса (D4, D6, D7).

    Событие аудита и событие потока публикуются в той же транзакции, что и запись
    запроса: откат отменяет и состояние, и журнал (D10). Событие потока публикуется только
    у подтверждений с сессией и ходом: подтверждение версии плана может создать человек.
    """

    _validate_kind(
        kind,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        task_id=task_id,
        step_id=step_id,
        plan_version_id=plan_version_id,
        run_id=run_id,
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
            "run_id": str(run_id) if run_id is not None else None,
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
    """Принимает решение человека по запросу подтверждения (D4).

    Решение атомарно: статус меняется условным `UPDATE` из `pending`, поэтому
    параллельное решение не переписывает уже принятое и получает конфликт (409).
    Решение после истечения срока отклоняется тем же конфликтом: запрос к этому
    моменту уже истёк.
    """

    if decision not in DECISIONS:
        raise ValidationError(f"Недопустимое решение по запросу подтверждения: {decision}")
    moment = now or datetime.now(UTC)
    if moment >= approval.expires_at:
        # Срок ожидания истёк: запрос переводится в expired, решение не принимается.
        expired = await _expire(session, workspace_id=workspace_id, approval=approval, now=moment)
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
    await _publish_resolved(session, workspace_id=workspace_id, approval=approval)
    if approval.kind == APPROVAL_KIND_TOOL_CALL and approval.turn_id is not None:
        turn = await session.get(AgentTurn, approval.turn_id)
        if turn is not None and turn.status == TURN_WAITING_HUMAN:
            # Атомарно ставим задачу возобновления приостановленного хода в той же транзакции (D2).
            await enqueue_resume_turn(session, turn=turn)
    if approval.task_id is not None:
        # Решение человека возвращает прогон в работу: сигнал движку (D10).
        await signal_advance(session, task_id=approval.task_id)
    return approval


async def expire_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> Approval:
    """Переводит запрос в `expired`: срок ожидания истёк (D4)."""

    expired = await _expire(session, workspace_id=workspace_id, approval=approval, now=now)
    if expired and approval.kind == APPROVAL_KIND_TOOL_CALL and approval.turn_id is not None:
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
    """Переводит запрос в `cancelled`: ход завершился или отменён (D4).

    Переход атомарный: решение, уже принятое человеком, не переписывается отменой.
    """

    await _cancel(session, workspace_id=workspace_id, approval=approval, now=now)
    return approval


async def cancel_pending_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    turn_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    """Отменяет ожидающие запросы хода: он завершился в любом исходе (D4, D17)."""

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


async def list_session_approvals(session: AsyncSession, *, session_id: uuid.UUID) -> list[Approval]:
    """Подтверждения сессии: по ним дополняются вызовы тулзов (D14)."""

    result = await session.execute(select(Approval).where(Approval.session_id == session_id))
    return list(result.scalars().all())


async def list_task_approvals(
    session: AsyncSession, *, task_id: uuid.UUID, step_ids: Sequence[uuid.UUID]
) -> list[Approval]:
    """Подтверждения задачи: по самой задаче и по её шагам (D6)."""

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
    step_ids: Sequence[uuid.UUID],
    now: datetime | None = None,
) -> int:
    """Отменяет ожидающие подтверждения задачи (D3, D6).

    Переход атомарный: уже принятое решение человека отменой не переписывается.
    """

    moment = now or datetime.now(UTC)
    cancelled = 0
    for approval in await list_task_approvals(session, task_id=task_id, step_ids=step_ids):
        if approval.status != APPROVAL_PENDING:
            continue
        await cancel_approval(session, workspace_id=workspace_id, approval=approval, now=moment)
        if approval.status == APPROVAL_CANCELLED:
            cancelled += 1
    return cancelled


def _wait_kind(kind: str) -> str:
    """Вид ожидания для метрики: подтверждение тулза или приёмка задачи (D8)."""

    if kind == APPROVAL_KIND_TASK_ACCEPTANCE:
        return WAIT_KIND_ACCEPTANCE
    return WAIT_KIND_APPROVAL


async def wait_for_decision(
    *,
    approval_id: uuid.UUID,
    turn_id: uuid.UUID,
    workspace_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    poll_seconds: float | None = None,
) -> Approval:
    """Ждёт решения человека: опрос, срок ожидания и отмена хода (D4).

    Возвращает решённый запрос. Истечение срока поднимает `ApprovalExpired` — ход
    отказывает с кодом `approval_timeout`, отмена хода — `ToolCancelled`.

    Пока ход ждёт решения, он не держит слот активного пула воркера: ход занимает слот
    пула ожидания и возвращается в активный пул после решения (D8).
    """

    factory = session_factory or get_session_factory()
    settings = get_settings()
    interval = poll_seconds if poll_seconds is not None else settings.agent_approval_poll_seconds
    started = time.monotonic()
    approval = await _load(factory, approval_id)
    async with waiting_slot(turn_id=turn_id, kind=_wait_kind(approval.kind)):
        while True:
            if approval.status in (APPROVAL_APPROVED, APPROVAL_DENIED):
                record_approval(
                    kind=approval.kind,
                    result=approval.status,
                    wait_seconds=time.monotonic() - started,
                )
                return approval
            if approval.status == APPROVAL_EXPIRED:
                record_approval(
                    kind=approval.kind,
                    result=APPROVAL_EXPIRED,
                    wait_seconds=time.monotonic() - started,
                )
                raise ApprovalExpired("Срок ожидания подтверждения истёк")
            if approval.status == APPROVAL_CANCELLED:
                record_approval(
                    kind=approval.kind,
                    result=APPROVAL_CANCELLED,
                    wait_seconds=time.monotonic() - started,
                )
                raise ToolCancelled("Запрос подтверждения отменён")
            now = datetime.now(UTC)
            if now >= approval.expires_at:
                expired = await _expire_in_own_transaction(
                    factory,
                    approval_id=approval_id,
                    workspace_id=workspace_id,
                    now=now,
                )
                if not expired:
                    # Решение или отмена приняты раньше истечения срока: возвращаем их, а не отказ.
                    decided = await _load(factory, approval_id)
                    if decided.status in (APPROVAL_APPROVED, APPROVAL_DENIED):
                        record_approval(
                            kind=decided.kind,
                            result=decided.status,
                            wait_seconds=time.monotonic() - started,
                        )
                        return decided
                    if decided.status == APPROVAL_CANCELLED:
                        record_approval(
                            kind=decided.kind,
                            result=APPROVAL_CANCELLED,
                            wait_seconds=time.monotonic() - started,
                        )
                        raise ToolCancelled("Запрос подтверждения отменён")
                record_approval(
                    kind=approval.kind,
                    result=APPROVAL_EXPIRED,
                    wait_seconds=time.monotonic() - started,
                )
                raise ApprovalExpired("Срок ожидания подтверждения истёк")
            if await _turn_cancelled(factory, turn_id):
                await _cancel_in_own_transaction(
                    factory,
                    approval_id=approval_id,
                    workspace_id=workspace_id,
                    now=now,
                )
                record_approval(
                    kind=approval.kind,
                    result=APPROVAL_CANCELLED,
                    wait_seconds=time.monotonic() - started,
                )
                raise ToolCancelled("Ход отменён во время ожидания подтверждения")
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                await _cancel_in_own_transaction(
                    factory,
                    approval_id=approval_id,
                    workspace_id=workspace_id,
                    now=datetime.now(UTC),
                )
                raise
            approval = await _load(factory, approval_id)


async def _load(factory: async_sessionmaker[AsyncSession], approval_id: uuid.UUID) -> Approval:
    async with factory() as session:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            raise NotFoundError("Запрос подтверждения не найден")
        return approval


async def _turn_cancelled(factory: async_sessionmaker[AsyncSession], turn_id: uuid.UUID) -> bool:
    async with factory() as session:
        return await is_turn_cancelled(session, turn_id)


async def _expire_in_own_transaction(
    factory: async_sessionmaker[AsyncSession],
    *,
    approval_id: uuid.UUID,
    workspace_id: uuid.UUID,
    now: datetime,
) -> bool:
    """Переводит запрос в `expired` в отдельной транзакции.

    Возврат — признак выполненного перехода: `False` означает, что решение
    человека принято раньше и переписывать его нельзя.
    """

    async with factory() as session:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return False
        expired = await _expire(session, workspace_id=workspace_id, approval=approval, now=now)
        await session.commit()
        return expired


async def _cancel_in_own_transaction(
    factory: async_sessionmaker[AsyncSession],
    *,
    approval_id: uuid.UUID,
    workspace_id: uuid.UUID,
    now: datetime,
) -> bool:
    """Переводит запрос в `cancelled` в отдельной транзакции.

    Возврат — признак выполненного перехода: `False` означает, что решение
    человека принято раньше и переписывать его нельзя.
    """

    async with factory() as session:
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return False
        cancelled = await _cancel(session, workspace_id=workspace_id, approval=approval, now=now)
        await session.commit()
        return cancelled


async def _cancel(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    now: datetime | None = None,
) -> bool:
    """Переводит запрос в `cancelled` и публикует событие аудита (D4).

    Переход атомарный: уже принятое решение человека отменой не переписывается.
    Возврат — признак выполненного перехода.
    """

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
    """Переводит запрос подтверждения в новый статус атомарно.

    Условный `UPDATE` меняет статус только из `pending`: параллельное решение,
    отмена и истечение срока конкурируют за одну строку, и переход выигрывает
    ровно один. Возврат — признак выполненного перехода: `False` означает, что
    статус изменил другой участник.
    """

    result = await session.execute(
        update(Approval)
        .where(Approval.id == approval.id, Approval.status == APPROVAL_PENDING)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    # Объект приводится в соответствие с базой: решение мог принять другой
    # участник, и оно не переписывается.
    await session.refresh(approval)
    # Результат не-UPDATE считаем отсутствием перехода: решение отклоняется.
    return isinstance(result, CursorResult) and result.rowcount > 0


def _conflict(approval: Approval) -> ConflictError:
    """Отказ по решённому запросу: сообщение зависит от того, кто его закрыл."""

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
    """Переводит запрос в `expired` и публикует событие аудита (D4).

    Переход атомарный: если решение человека уже принято, статус не меняется
    и событие не публикуется.
    """

    expired = await _transition(
        session,
        approval=approval,
        values={"status": APPROVAL_EXPIRED, "decided_at": now or datetime.now(UTC)},
    )
    if not expired:
        return False
    await _publish_resolved(session, workspace_id=workspace_id, approval=approval)
    return True


async def _publish_resolved(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    project_id: uuid.UUID | None = None,
) -> None:
    """Публикует решение: в журнале — длина комментария, в потоке — сам комментарий.

    Проект подтверждения выводится из сессии или задачи; событие потока публикуется только
    у подтверждений с сессией и ходом (D6, D7).
    """

    event_type = _RESOLVED_EVENTS[approval.status]
    suffix = _RESOLVED_KEY_SUFFIX[approval.status]
    comment = approval.comment or ""
    resolved_project_id = await _project_id(
        session,
        project_id=project_id,
        session_id=approval.session_id,
        task_id=approval.task_id,
    )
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
            "run_id": str(approval.run_id) if approval.run_id is not None else None,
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
