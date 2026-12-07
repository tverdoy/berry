"""Планы задач и их версии: сохранение валидной версии, статусы и чтение истории (D2, D7).

План принадлежит задаче; версия неизменяема — изменение плана создаёт новую версию.
Содержимое плана в события не попадает: публикуются идентификаторы, номер версии, статус
и размер плана (D14). Версия без активного прогона становится `active`, прежняя активная
уходит в `superseded`; версия во время прогона ждёт подтверждения человека (D7).

Подтверждение версии создаётся здесь же, в той же транзакции: его вид — `plan_change`,
срок — `BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS`, а решение человека переводит
версию в `active` или `rejected` и публикует `workflow.version_approved` или
`workflow.version_rejected`. Переход прогона на новую версию делает движок.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import AppError, ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.office.approvals import DECISION_APPROVE, DECISION_DENY, create_approval
from app.office.contracts import APPROVAL_KIND_PLAN_CHANGE, NOTIFICATION_ACCEPTANCE_REQUESTED
from app.office.models import Approval, Task
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.workflow_signals import signal_advance
from app.workflow.contracts import (
    ERROR_INVALID_PLAN,
    RUN_ACTIVE_STATUSES,
    VERSION_ACTIVE,
    VERSION_PENDING_APPROVAL,
    VERSION_REJECTED,
    VERSION_SUPERSEDED,
)
from app.workflow.events import PLAN_CREATED, VERSION_CREATED
from app.workflow.events import VERSION_APPROVED as EVENT_VERSION_APPROVED
from app.workflow.events import VERSION_REJECTED as EVENT_VERSION_REJECTED
from app.workflow.models import WorkflowPlan, WorkflowRun, WorkflowVersion
from app.workflow.validation import PlanProblem, validate_plan

log = get_logger(__name__)


class InvalidPlanError(AppError):
    """План не прошёл валидацию: код `invalid_plan` и список проблем для модели."""

    status_code = 400
    code = ERROR_INVALID_PLAN
    message = "План не прошёл валидацию"

    def __init__(self, problems: tuple[PlanProblem, ...]) -> None:
        super().__init__(
            details={
                "problems": [
                    {"code": problem.code, "message": problem.message, "node_key": problem.node_key}
                    for problem in problems
                ]
            }
        )
        self.problems = problems


@dataclass(frozen=True, slots=True)
class TaskPlan:
    """План задачи: активная версия и история версий по номеру."""

    plan: WorkflowPlan
    active_version: WorkflowVersion | None
    versions: tuple[WorkflowVersion, ...]


async def _task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    for_update: bool = False,
) -> Task:
    """Задача workspace; задача чужого workspace не раскрывается."""

    statement = select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
    if for_update:
        statement = statement.with_for_update()
    task = (await session.execute(statement)).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


async def get_plan(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskPlan:
    """План задачи с активной версией и историей версий.

    У задачи без плана и у задачи чужого workspace — 404: чужой план не раскрывается.
    """

    task = await _task(session, workspace_id=workspace_id, task_id=task_id)
    plan = (
        await session.execute(select(WorkflowPlan).where(WorkflowPlan.task_id == task.id))
    ).scalar_one_or_none()
    if plan is None:
        raise NotFoundError("У задачи нет плана")

    versions = tuple(
        (
            await session.execute(
                select(WorkflowVersion)
                .where(WorkflowVersion.plan_id == plan.id)
                .order_by(WorkflowVersion.version)
            )
        )
        .scalars()
        .all()
    )
    active = next((version for version in versions if version.status == VERSION_ACTIVE), None)
    return TaskPlan(plan=plan, active_version=active, versions=versions)


async def get_active_version(
    session: AsyncSession,
    *,
    plan_id: uuid.UUID,
) -> WorkflowVersion | None:
    """Активная версия плана; None, если активной версии нет."""

    return (
        await session.execute(
            select(WorkflowVersion).where(
                WorkflowVersion.plan_id == plan_id,
                WorkflowVersion.status == VERSION_ACTIVE,
            )
        )
    ).scalar_one_or_none()


async def _supersede_active(session: AsyncSession, *, plan_id: uuid.UUID) -> uuid.UUID | None:
    """Прежняя активная версия уходит в историю: активной остаётся одна (D7).

    Возврат — идентификатор прежней активной версии: он попадает в событие решения.
    """

    previous = (
        (
            await session.execute(
                select(WorkflowVersion).where(
                    WorkflowVersion.plan_id == plan_id,
                    WorkflowVersion.status == VERSION_ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    previous_id = previous[0].id if previous else None
    for version in previous:
        version.status = VERSION_SUPERSEDED
    if previous:
        await session.flush()
    return previous_id


async def save_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    definition: Mapping[str, Any],
    known_roles: Collection[str],
    created_by_step_id: uuid.UUID | None = None,
    created_by_user_id: uuid.UUID | None = None,
    summary: str | None = None,
    settings: Settings | None = None,
) -> WorkflowVersion:
    """Сохраняет новую версию плана задачи: валидную, пронумерованную и неизменяемую (D2, D7).

    Невалидный план не создаёт версию: вызывающий получает `InvalidPlanError` со списком
    проблем. Первая версия и версия без активного прогона становятся `active`; версия при
    активном прогоне получает `pending_approval`, подтверждение вида `plan_change` и ждёт
    решения человека. Описание изменений (`summary`) хранится в подтверждении и в журнал
    событий не попадает (D14).
    """

    config = settings or get_settings()
    # Блокировка задачи сериализует параллельные сохранения: номер версии и смена активной
    # версии считаются под одной блокировкой.
    task = await _task(session, workspace_id=workspace_id, task_id=task_id, for_update=True)

    validation = validate_plan(definition, known_roles=frozenset(known_roles), settings=config)
    if validation.plan is None or validation.problems:
        raise InvalidPlanError(validation.problems)

    plan = (
        await session.execute(select(WorkflowPlan).where(WorkflowPlan.task_id == task.id))
    ).scalar_one_or_none()
    if plan is None:
        plan = WorkflowPlan(
            workspace_id=task.workspace_id,
            project_id=task.project_id,
            task_id=task.id,
        )
        session.add(plan)
        try:
            await session.flush()
        except IntegrityError as error:
            raise ConflictError("План задачи уже создан") from error
        await publish(
            session,
            event_type=PLAN_CREATED,
            payload={
                "entity_id": str(plan.id),
                "workspace_id": str(task.workspace_id),
                "project_id": str(task.project_id),
                "task_id": str(task.id),
            },
            idempotency_key=f"workflow_plan:{plan.id}:created",
            workspace_id=task.workspace_id,
        )

    last_version = (
        await session.execute(
            select(func.max(WorkflowVersion.version)).where(WorkflowVersion.plan_id == plan.id)
        )
    ).scalar_one()
    active_run = (
        await session.execute(
            select(WorkflowRun.id)
            .where(
                WorkflowRun.task_id == task.id,
                WorkflowRun.status.in_(RUN_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    status = VERSION_PENDING_APPROVAL if active_run is not None else VERSION_ACTIVE
    if status == VERSION_ACTIVE:
        await _supersede_active(session, plan_id=plan.id)

    version = WorkflowVersion(
        plan_id=plan.id,
        version=(last_version or 0) + 1,
        status=status,
        # В таблицу попадает нормализованный план: он прошёл схему и проверки.
        definition=validation.plan.model_dump(mode="json"),
        created_by_step_id=created_by_step_id,
        created_by_user_id=created_by_user_id,
    )
    session.add(version)
    await session.flush()
    await publish(
        session,
        event_type=VERSION_CREATED,
        payload={
            "entity_id": str(version.id),
            "workspace_id": str(task.workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "plan_id": str(plan.id),
            "version": version.version,
            "status": version.status,
            "node_count": len(validation.plan.nodes),
            "edge_count": len(validation.plan.edges),
            "created_by_step_id": str(created_by_step_id) if created_by_step_id else None,
            "created_by_user_id": str(created_by_user_id) if created_by_user_id else None,
        },
        idempotency_key=f"workflow_version:{version.id}:created",
        workspace_id=task.workspace_id,
    )
    if status == VERSION_PENDING_APPROVAL and active_run is not None:
        await _request_version_approval(
            session,
            workspace_id=task.workspace_id,
            project_id=task.project_id,
            task=task,
            version=version,
            run_id=active_run,
            summary=summary,
            settings=config,
        )
    return version


async def _request_version_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    version: WorkflowVersion,
    run_id: uuid.UUID,
    summary: str | None,
    settings: Settings,
) -> Approval:
    """Создаёт подтверждение версии плана: версия ждёт решения человека (D7).

    Подтверждение ссылается на задачу, прогон и версию, его срок —
    `BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS`. Описание изменений хранится в
    подтверждении, но в события не попадает (D14).
    """

    approval = await create_approval(
        session,
        workspace_id=workspace_id,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        task_id=task.id,
        plan_version_id=version.id,
        run_id=run_id,
        project_id=project_id,
        summary=summary,
        timeout_seconds=settings.workflow_plan_approval_timeout_seconds,
    )
    version.approval_id = approval.id
    await session.flush()
    await _notify_version_deciders(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=task,
        approval_id=approval.id,
    )
    return approval


async def _notify_version_deciders(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    approval_id: uuid.UUID,
) -> None:
    """Уведомляет участников с правом решения о новой версии плана (D7, D10).

    Получатели — участники проекта с правом `approval.decide`. Без зарегистрированного
    резолвера уведомление не создаётся, а подтверждение версии остаётся: откат из-за
    отсутствия резолвера сорвал бы прогон.
    """

    if get_recipient_resolver() is None:
        log.warning(
            "workflow.notification_resolver_missing",
            kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
            task_id=str(task.id),
            approval_id=str(approval_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
        task_id=task.id,
        approval_id=approval_id,
    )


async def decide_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    version: WorkflowVersion,
    decision: str,
    decided_by: uuid.UUID | None = None,
    now: datetime | None = None,
) -> WorkflowVersion:
    """Решение человека по версии плана: подтверждение или отклонение (D7).

    Подтверждение переводит версию в `active`, а прежнюю активную — в `superseded`;
    отклонение переводит версию в `rejected`. Оба исхода публикуют событие в той же
    транзакции: `workflow.version_approved` или `workflow.version_rejected`.
    """

    if decision not in (DECISION_APPROVE, DECISION_DENY):
        raise ValidationError(f"Недопустимое решение по версии плана: {decision}")
    moment = now or datetime.now(UTC)
    plan = await session.get(WorkflowPlan, version.plan_id)
    if plan is None:
        raise NotFoundError("План не найден")

    previous_version_id: uuid.UUID | None = None
    if decision == DECISION_APPROVE:
        # Прежняя активная версия уходит в историю до новой: активной остаётся одна (D7).
        previous_version_id = await _supersede_active(session, plan_id=plan.id)
        version.status = VERSION_ACTIVE
        event_type = EVENT_VERSION_APPROVED
    else:
        version.status = VERSION_REJECTED
        event_type = EVENT_VERSION_REJECTED
    version.decided_by = decided_by
    version.decided_at = moment
    await session.flush()
    await publish(
        session,
        event_type=event_type,
        payload={
            "entity_id": str(version.id),
            "workspace_id": str(workspace_id),
            "project_id": str(plan.project_id),
            "task_id": str(plan.task_id),
            "plan_id": str(plan.id),
            "version": version.version,
            "status": version.status,
            "approval_id": str(version.approval_id) if version.approval_id else None,
            "decided_by": str(decided_by) if decided_by is not None else None,
            "previous_version_id": (
                str(previous_version_id) if previous_version_id is not None else None
            ),
        },
        idempotency_key=f"workflow_version:{version.id}:{version.status}",
        workspace_id=workspace_id,
    )
    # Решение по версии возвращает прогон в работу: сигнал движку (D10).
    await signal_advance(session, task_id=plan.task_id)
    return version


async def expire_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    version: WorkflowVersion,
    now: datetime | None = None,
) -> WorkflowVersion:
    """Истечение срока подтверждения: версия плана отклоняется (D7).

    Прогон продолжает исполнять прежнюю версию: переход прогона делает движок.
    """

    return await decide_version(
        session,
        workspace_id=workspace_id,
        version=version,
        decision=DECISION_DENY,
        decided_by=None,
        now=now,
    )
