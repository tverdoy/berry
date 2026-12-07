"""Планы задач и их версии: сохранение валидной версии, статусы и чтение истории (D2, D7).

План принадлежит задаче; версия неизменяема — изменение плана создаёт новую версию.
Содержимое плана в события не попадает: публикуются идентификаторы, номер версии, статус
и размер плана (D14). Версия без активного прогона становится `active`, прежняя активная
уходит в `superseded`; версия во время прогона ждёт подтверждения человека (D7).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.events.publisher import publish
from app.office.models import Task
from app.workflow.contracts import (
    ERROR_INVALID_PLAN,
    RUN_ACTIVE_STATUSES,
    VERSION_ACTIVE,
    VERSION_PENDING_APPROVAL,
    VERSION_SUPERSEDED,
)
from app.workflow.events import PLAN_CREATED, VERSION_CREATED
from app.workflow.models import WorkflowPlan, WorkflowRun, WorkflowVersion
from app.workflow.validation import PlanProblem, validate_plan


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


async def _supersede_active(session: AsyncSession, *, plan_id: uuid.UUID) -> None:
    """Прежняя активная версия уходит в историю: активной остаётся одна (D7)."""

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
    for version in previous:
        version.status = VERSION_SUPERSEDED
    if previous:
        await session.flush()


async def save_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    definition: Mapping[str, Any],
    known_roles: Collection[str],
    created_by_step_id: uuid.UUID | None = None,
    created_by_user_id: uuid.UUID | None = None,
    settings: Settings | None = None,
) -> WorkflowVersion:
    """Сохраняет новую версию плана задачи: валидную, пронумерованную и неизменяемую (D2, D7).

    Невалидный план не создаёт версию: вызывающий получает `InvalidPlanError` со списком
    проблем. Первая версия и версия без активного прогона становятся `active`; версия при
    активном прогоне получает `pending_approval` и ждёт решения человека.
    """

    # Блокировка задачи сериализует параллельные сохранения: номер версии и смена активной
    # версии считаются под одной блокировкой.
    task = await _task(session, workspace_id=workspace_id, task_id=task_id, for_update=True)

    validation = validate_plan(definition, known_roles=frozenset(known_roles), settings=settings)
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
    return version
