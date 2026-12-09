"""Тулз приёмки задачи: запрос подтверждения у человека и ожидание решения в ходе (D5, D6, D7).

Тулз живёт в шаге задачи: вне шага приёмку запросить нечем — вызов возвращает модели
ошибку `invalid_arguments`. Запрос создаётся в транзакции вызова (события журнала и потока
публикуются вместе с ним), задача переходит в `awaiting_acceptance`, а решение ждётся
отдельными опросами: ход останавливается на ожидании человека и продолжается после решения.

Пока человек решает, шаг стоит в `waiting_human`, а задача — в `awaiting_acceptance`.
Подтверждение возвращает шаг в `running` и переводит задачу в `done`; отклонение
возвращает модели результат с ошибкой `acceptance_denied` и комментарием человека,
возвращает задачу в `in_progress` и шаг в `running` — ход продолжается. Истечение срока
и отмена хода поднимает сервис ожидания
(`ApprovalExpired` и `ToolCancelled`): исполнитель записывает вызов как неуспешный и
переводит ход в отказ с кодом причины `approval_timeout` или в отмену. Тулз эти ошибки не
перехватывает (D5).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.office.approvals import create_approval, wait_for_decision
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ERROR_ACCEPTANCE_DENIED,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    TASK_AWAITING_ACCEPTANCE,
    TASK_DONE,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Task, TaskStep
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.tasks import OfficeError, OfficeValidationError, change_task_status
from app.office.tools.base import (
    ERROR_INVALID_ARGUMENTS,
    load_step_context,
    office_session,
    tool_failure,
    tool_success,
)
from app.office.tools.specs import REQUEST_ACCEPTANCE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext

log = get_logger(__name__)


class RequestAcceptanceTool:
    """Приёмка задачи: ждёт решения человека в ходе и отдаёт его модели (D5, D7)."""

    name = REQUEST_ACCEPTANCE_SPEC.name
    spec = REQUEST_ACCEPTANCE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запрашивает приёмку, ждёт решения и отдаёт модели итог.

        Ошибки офиса возвращаются модели результатом с доменным кодом; истечение срока и
        отмена хода поднимаются сервисом ожидания и не перехватываются.
        """

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = step_context.task
                step = step_context.step
                if task is None or step is None:
                    raise OfficeValidationError(
                        "Приёмка запрашивается только из шага задачи",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
                approval = await create_approval(
                    session,
                    workspace_id=ctx.workspace_id,
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    kind=APPROVAL_KIND_TASK_ACCEPTANCE,
                    task_id=task.id,
                    step_id=step.id,
                    summary=_summary(arguments.get("summary")),
                    deadline=ctx.deadline,
                )
                await change_task_status(
                    session,
                    workspace_id=ctx.workspace_id,
                    task=task,
                    new_status=TASK_AWAITING_ACCEPTANCE,
                )
                await _wait_for_acceptance(session, workspace_id=ctx.workspace_id, step=step)
                await _notify_deciders(
                    session,
                    workspace_id=ctx.workspace_id,
                    task=task,
                    approval_id=approval.id,
                )
                approval_id = approval.id
        except OfficeError as exc:
            return tool_failure(exc)

        decided = await wait_for_decision(
            approval_id=approval_id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
        )
        if decided.status == APPROVAL_APPROVED:
            async with office_session() as session:
                task = await _task_of(session, decided)
                if task is not None and task.status not in TASK_FINAL_STATUSES:
                    # Шаг возвращается в работу до перевода задачи в `done`: ход ещё
                    # продолжается, а итог шага подведёт исполнитель шага (D3).
                    await _resume_step(session, workspace_id=ctx.workspace_id, approval=decided)
                    await change_task_status(
                        session,
                        workspace_id=ctx.workspace_id,
                        task=task,
                        new_status=TASK_DONE,
                    )
            return tool_success(
                {
                    "approval_id": str(decided.id),
                    "status": APPROVAL_APPROVED,
                    "task_status": TASK_DONE,
                    "comment": decided.comment or "",
                }
            )

        async with office_session() as session:
            await _resume_after_denial(session, workspace_id=ctx.workspace_id, approval=decided)
        return ToolResult(
            content=json.dumps(
                {
                    "approval_id": str(decided.id),
                    "status": APPROVAL_DENIED,
                    "task_status": TASK_IN_PROGRESS,
                    "comment": decided.comment or "",
                },
                ensure_ascii=False,
                default=str,
            ),
            is_error=True,
            error_code=ERROR_ACCEPTANCE_DENIED,
        )


def _summary(value: Any) -> str:
    """Описание результата для приёмки: непустое. Пустое — `invalid_arguments`."""

    if not isinstance(value, str):
        raise OfficeValidationError(
            "Описание результата должно быть строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    text = value.strip()
    if not text:
        raise OfficeValidationError(
            "Описание результата не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return text


async def _task_of(session: AsyncSession, approval: Approval) -> Task | None:
    """Задача приёмки: её статус меняется по решению человека."""

    if approval.task_id is None:
        return None
    return await session.get(Task, approval.task_id)


async def _wait_for_acceptance(
    session: AsyncSession, *, workspace_id: uuid.UUID, step: TaskStep
) -> None:
    """Шаг ждёт решения человека: `waiting_human` на время приёмки (D5).

    Локальный импорт шагов: модуль шагов импортирует задачи, а тулз уже зависит от них.
    """

    from app.office.steps import STEP_REASON_ACCEPTANCE, wait_for_human

    await wait_for_human(
        session,
        workspace_id=workspace_id,
        step=step,
        reason=STEP_REASON_ACCEPTANCE,
    )


async def _resume_step(
    session: AsyncSession, *, workspace_id: uuid.UUID, approval: Approval
) -> None:
    """Возвращает шаг приёмки в работу: `waiting_human` -> `running` (D5).

    Шаг, который не ждёт человека, не меняется. Локальный импорт шагов: модуль шагов
    импортирует задачи, а тулз уже зависит от них.
    """

    from app.office.steps import resume_step

    if approval.step_id is None:
        return
    step = await session.get(TaskStep, approval.step_id)
    if step is not None:
        await resume_step(session, workspace_id=workspace_id, step=step)


async def _resume_after_denial(
    session: AsyncSession, *, workspace_id: uuid.UUID, approval: Approval
) -> None:
    """Возвращает задачу и шаг в работу после отклонения приёмки (D5, D7).

    Задача в итоговом статусе не трогается: её закрыла отмена, пока человек решал.
    """

    task = await _task_of(session, approval)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return
    await _resume_step(session, workspace_id=workspace_id, approval=approval)
    if task.status == TASK_AWAITING_ACCEPTANCE:
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_IN_PROGRESS,
        )


async def _notify_deciders(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, approval_id: uuid.UUID
) -> None:
    """Создаёт уведомление участникам с правом решения (D10).

    Без зарегистрированного резолвера получателей уведомление не создаётся, а запрос
    приёмки остаётся: переход задачи не откатывается из-за отсутствия резолвера.
    """

    if get_recipient_resolver() is None:
        log.warning(
            "office.notification_resolver_missing",
            kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
            task_id=str(task.id),
            approval_id=str(approval_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
        task_id=task.id,
        approval_id=approval_id,
    )
