"""Планы задач и версии: валидация с `loc`, `plan_change` и атомарная подмена (v2, D2, D7)."""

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
from app.tools.models import ProjectToolPolicy
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ERROR_INVALID_PLAN,
    ERROR_PLAN_CHANGE_CONFLICT,
    RUN_ACTIVE_STATUSES,
    VERSION_ACTIVE,
    VERSION_EXPIRED,
    VERSION_PENDING_APPROVAL,
    VERSION_REJECTED,
    VERSION_SUPERSEDED,
)
from app.workflow.events import (
    PLAN_CREATED,
    PLAN_VERSION_ACTIVATED,
    VERSION_CREATED,
)
from app.workflow.events import (
    VERSION_APPROVED as EVENT_VERSION_APPROVED,
)
from app.workflow.events import (
    VERSION_EXPIRED as EVENT_VERSION_EXPIRED,
)
from app.workflow.events import (
    VERSION_REJECTED as EVENT_VERSION_REJECTED,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowPlan, WorkflowVersion
from app.workflow.validation import (
    PlanProblem,
    has_command_gate,
    validate_plan,
    validate_plan_change,
)

log = get_logger(__name__)


class InvalidPlanError(AppError):
    """План не прошёл валидацию: код `invalid_plan` и список проблем с точными `loc`."""

    status_code = 400
    code = ERROR_INVALID_PLAN
    message = "План не прошёл валидацию"

    def __init__(self, problems: tuple[PlanProblem, ...]) -> None:
        super().__init__(
            details={
                "problems": [
                    {
                        "code": problem.code,
                        "message": problem.message,
                        "node_key": problem.node_key,
                        "loc": list(problem.loc),
                    }
                    for problem in problems
                ]
            }
        )
        self.problems = problems


class PlanChangeConflictError(ConflictError):
    """Новая версия плана конфликтует с выполняемыми узлами активного прогона (409)."""

    code = ERROR_PLAN_CHANGE_CONFLICT
    message = "Новая версия плана удаляет или меняет тип активных узлов прогона"

    def __init__(self, conflicting_node_keys: tuple[str, ...]) -> None:
        super().__init__(
            self.message,
            details={"conflicting_node_keys": list(conflicting_node_keys)},
        )
        self.conflicting_node_keys = conflicting_node_keys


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
    statement = select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
    if for_update:
        statement = statement.with_for_update()
    task = (await session.execute(statement)).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


async def _project_shell_exec_mode(session: AsyncSession, *, project_id: uuid.UUID) -> str | None:
    """Эффективный режим `shell_exec` в проекте (если настроен в `project_tool_policies`)."""

    mode = (
        await session.execute(
            select(ProjectToolPolicy.mode).where(
                ProjectToolPolicy.project_id == project_id,
                ProjectToolPolicy.tool_name == "shell_exec",
            )
        )
    ).scalar_one_or_none()
    return str(mode) if mode is not None else None


async def get_plan(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskPlan:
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
    return (
        await session.execute(
            select(WorkflowVersion).where(
                WorkflowVersion.plan_id == plan_id,
                WorkflowVersion.status == VERSION_ACTIVE,
            )
        )
    ).scalar_one_or_none()


async def _supersede_active(session: AsyncSession, *, plan_id: uuid.UUID) -> uuid.UUID | None:
    previous = (
        (
            await session.execute(
                select(WorkflowVersion)
                .where(
                    WorkflowVersion.plan_id == plan_id,
                    WorkflowVersion.status == VERSION_ACTIVE,
                )
                .with_for_update()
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


async def _active_run_for_task(
    session: AsyncSession, *, task_id: uuid.UUID, for_update: bool = False
) -> ExecutionRun | None:
    stmt = select(ExecutionRun).where(
        ExecutionRun.task_id == task_id,
        ExecutionRun.status.in_(RUN_ACTIVE_STATUSES),
    )
    if for_update:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt.limit(1))).scalar_one_or_none()


async def _active_node_keys(session: AsyncSession, *, run_id: uuid.UUID) -> list[str]:
    result = await session.execute(
        select(NodeExecution.node_key).where(
            NodeExecution.run_id == run_id,
            NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
        )
    )
    return [str(row[0]) for row in result.all()]


async def _check_plan_change_compatibility(
    session: AsyncSession,
    *,
    active_run: ExecutionRun,
    new_plan: PlanDefinition,
) -> None:
    """Проверяет совместимость версии с активными узлами `ExecutionRun` (409 при конфликте)."""

    current_version = await session.get(WorkflowVersion, active_run.version_id)
    if current_version is None:
        return
    active_keys = await _active_node_keys(session, run_id=active_run.id)
    if not active_keys:
        return
    current_plan = PlanDefinition.model_validate(current_version.definition)
    conflicts = validate_plan_change(
        current_plan=current_plan,
        new_plan=new_plan,
        active_node_keys=active_keys,
    )
    if conflicts:
        raise PlanChangeConflictError(conflicts)


async def save_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    definition: Mapping[str, Any],
    known_roles: Collection[str],
    created_by_step_id: uuid.UUID | None = None,
    created_by_execution_id: uuid.UUID | None = None,
    created_by_user_id: uuid.UUID | None = None,
    summary: str | None = None,
    settings: Settings | None = None,
    from_approved_playbook: bool = False,
) -> WorkflowVersion:
    """Сохраняет валидную версию DAG-плана, проверяя совместимость с активным прогоном."""

    config = settings or get_settings()
    task = await _task(session, workspace_id=workspace_id, task_id=task_id, for_update=True)
    shell_mode = await _project_shell_exec_mode(session, project_id=task.project_id)

    validation = validate_plan(
        definition,
        known_roles=frozenset(known_roles),
        settings=config,
        shell_exec_mode=shell_mode,
    )
    if validation.plan is None or validation.problems:
        raise InvalidPlanError(validation.problems)

    active_run = await _active_run_for_task(session, task_id=task.id, for_update=True)
    if active_run is not None:
        await _check_plan_change_compatibility(
            session, active_run=active_run, new_plan=validation.plan
        )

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

    # Политика command_gate: если shell_exec = approval_required и план предложил агент
    # вне утверждённого плейбука, версия не становится активной без одобрения администратора.
    command_gate_needs_approval = (
        has_command_gate(validation.plan)
        and shell_mode == "approval_required"
        and created_by_user_id is None
        and not from_approved_playbook
    )
    needs_approval = active_run is not None or command_gate_needs_approval
    status = VERSION_PENDING_APPROVAL if needs_approval else VERSION_ACTIVE
    if status == VERSION_ACTIVE:
        await _supersede_active(session, plan_id=plan.id)

    version = WorkflowVersion(
        plan_id=plan.id,
        version=(last_version or 0) + 1,
        status=status,
        definition=validation.plan.model_dump(mode="json"),
        created_by_step_id=created_by_step_id,
        created_by_execution_id=created_by_execution_id,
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
            execution_run_id=active_run.id,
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
    execution_run_id: uuid.UUID,
    summary: str | None,
    settings: Settings,
) -> Approval:
    approval = await create_approval(
        session,
        workspace_id=workspace_id,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        task_id=task.id,
        plan_version_id=version.id,
        execution_run_id=execution_run_id,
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
    """Решение по версии плана: при одобрении атомарно переключает `ExecutionRun.version_id`."""

    if decision not in (DECISION_APPROVE, DECISION_DENY):
        raise ValidationError(f"Недопустимое решение по версии плана: {decision}")
    moment = now or datetime.now(UTC)

    locked_version = (
        await session.execute(
            select(WorkflowVersion).where(WorkflowVersion.id == version.id).with_for_update()
        )
    ).scalar_one_or_none()
    if locked_version is None:
        raise NotFoundError("Версия плана не найдена")
    plan = await session.get(WorkflowPlan, locked_version.plan_id)
    if plan is None:
        raise NotFoundError("План не найден")

    active_run = await _active_run_for_task(session, task_id=plan.task_id, for_update=True)
    previous_version_id: uuid.UUID | None = None
    if decision == DECISION_APPROVE:
        new_plan = PlanDefinition.model_validate(locked_version.definition)
        if active_run is not None:
            await _check_plan_change_compatibility(
                session, active_run=active_run, new_plan=new_plan
            )
        previous_version_id = await _supersede_active(session, plan_id=plan.id)
        locked_version.status = VERSION_ACTIVE
        event_type = EVENT_VERSION_APPROVED
    else:
        locked_version.status = VERSION_REJECTED
        event_type = EVENT_VERSION_REJECTED

    locked_version.decided_by = decided_by
    locked_version.decided_at = moment
    await session.flush()

    await publish(
        session,
        event_type=event_type,
        payload={
            "entity_id": str(locked_version.id),
            "workspace_id": str(workspace_id),
            "project_id": str(plan.project_id),
            "task_id": str(plan.task_id),
            "plan_id": str(plan.id),
            "version": locked_version.version,
            "status": locked_version.status,
            "approval_id": str(locked_version.approval_id) if locked_version.approval_id else None,
            "decided_by": str(decided_by) if decided_by is not None else None,
            "previous_version_id": (
                str(previous_version_id) if previous_version_id is not None else None
            ),
        },
        idempotency_key=f"workflow_version:{locked_version.id}:{locked_version.status}",
        workspace_id=workspace_id,
    )

    if decision == DECISION_APPROVE and active_run is not None:
        # Атомарное переключение активного прогона на новую версию (уже запущенные узлы
        # сохраняют свой `plan_version_id`).
        prev_run_version = active_run.version_id
        active_run.version_id = locked_version.id
        await session.flush()
        await publish(
            session,
            event_type=PLAN_VERSION_ACTIVATED,
            payload={
                "entity_id": str(active_run.id),
                "workspace_id": str(workspace_id),
                "project_id": str(plan.project_id),
                "task_id": str(plan.task_id),
                "run_id": str(active_run.id),
                "plan_id": str(plan.id),
                "previous_version_id": str(prev_run_version),
                "version_id": str(locked_version.id),
                "version": locked_version.version,
            },
            idempotency_key=f"execution_run:{active_run.id}:version:{locked_version.id}",
            workspace_id=workspace_id,
        )

    await signal_advance(session, task_id=plan.task_id)
    return locked_version


async def expire_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    version: WorkflowVersion,
    now: datetime | None = None,
) -> WorkflowVersion:
    """Истечение срока подтверждения версии: переводит версию в `expired` (v2, D7)."""

    moment = now or datetime.now(UTC)
    locked = (
        await session.execute(
            select(WorkflowVersion).where(WorkflowVersion.id == version.id).with_for_update()
        )
    ).scalar_one_or_none()
    if locked is None:
        raise NotFoundError("Версия плана не найдена")
    if locked.status != VERSION_PENDING_APPROVAL:
        return locked
    plan = await session.get(WorkflowPlan, locked.plan_id)
    if plan is None:
        raise NotFoundError("План не найден")

    locked.status = VERSION_EXPIRED
    locked.decided_by = None
    locked.decided_at = moment
    await session.flush()
    await publish(
        session,
        event_type=EVENT_VERSION_EXPIRED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(workspace_id),
            "project_id": str(plan.project_id),
            "task_id": str(plan.task_id),
            "plan_id": str(plan.id),
            "version": locked.version,
            "status": locked.status,
            "approval_id": str(locked.approval_id) if locked.approval_id else None,
            "decided_by": None,
            "previous_version_id": None,
        },
        idempotency_key=f"workflow_version:{locked.id}:{VERSION_EXPIRED}",
        workspace_id=workspace_id,
    )
    return locked
