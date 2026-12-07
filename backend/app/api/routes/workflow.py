"""Маршруты плана задачи: чтение плана и сохранение новой версии (D2, D7).

Маршруты `GET /tasks/{task_id}/workflow` и `POST /tasks/{task_id}/workflow/versions`
отдают план задачи с активной версией и историей версий и сохраняют новую версию.

Обработчики тонкие: право проверяет policy-слой (`authorize`) до доменной операции,
изменяющий запрос требует CSRF, а транзакция коммитится до ответа клиенту.

Пути заданы без префикса workspace: workspace и проект задачи берутся из самой задачи.
Задача чужого workspace не раскрывается: policy-слой отвечает 404, недостаточная роль
или область токена — 403 с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize
from app.office.models import Task
from app.office.roles import ROLES
from app.workflow.models import WorkflowVersion
from app.workflow.plans import TaskPlan, get_plan, save_version

router = APIRouter(route_class=TransactionalRoute, tags=["office"])


class PlanSummaryResponse(BaseModel):
    """План задачи: идентификатор, задача и время создания."""

    id: uuid.UUID
    task_id: uuid.UUID
    created_at: datetime


class VersionResponse(BaseModel):
    """Версия плана: номер, статус, содержимое, автор и решение человека."""

    id: uuid.UUID
    version: int
    status: str
    definition: dict[str, Any]
    created_at: datetime
    decided_at: datetime | None
    approval_id: uuid.UUID | None
    created_by_step_id: uuid.UUID | None
    created_by_user_id: uuid.UUID | None


class WorkflowPlanResponse(BaseModel):
    """План задачи: план, активная версия и история версий."""

    plan: PlanSummaryResponse
    active_version: VersionResponse | None
    versions: list[VersionResponse]


class VersionCreateRequest(BaseModel):
    """Новая версия плана: содержимое плана и необязательное описание изменений."""

    definition: dict[str, Any]
    summary: str | None = None


async def _task_of(session: AsyncSession, *, task_id: uuid.UUID) -> Task:
    """Задача по идентификатору: её workspace и проект нужны policy-слою.

    Права на задачу ещё нет, поэтому ищем её по идентификатору: чужая задача не
    раскрывается, policy-слой отвечает 404, когда участник не состоит в workspace
    задачи или не имеет доступа к её проекту.
    """

    task = await session.get(Task, task_id)
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


def _version_response(version: WorkflowVersion) -> VersionResponse:
    """Версия плана в ответе API."""

    return VersionResponse(
        id=version.id,
        version=version.version,
        status=version.status,
        definition=dict(version.definition),
        created_at=version.created_at,
        decided_at=version.decided_at,
        approval_id=version.approval_id,
        created_by_step_id=version.created_by_step_id,
        created_by_user_id=version.created_by_user_id,
    )


def _plan_response(task_plan: TaskPlan) -> WorkflowPlanResponse:
    """План задачи в ответе API: план, активная версия и история версий."""

    active = task_plan.active_version
    return WorkflowPlanResponse(
        plan=PlanSummaryResponse(
            id=task_plan.plan.id,
            task_id=task_plan.plan.task_id,
            created_at=task_plan.plan.created_at,
        ),
        active_version=_version_response(active) if active is not None else None,
        versions=[_version_response(version) for version in task_plan.versions],
    )


@router.get("/tasks/{task_id}/workflow", response_model=WorkflowPlanResponse)
async def get_task_workflow_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> WorkflowPlanResponse:
    """План задачи: активная версия и история версий.

    У задачи без плана — 404, у задачи чужого workspace — 404.
    """

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_READ,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    task_plan = await get_plan(session, workspace_id=task.workspace_id, task_id=task_id)
    return _plan_response(task_plan)


@router.post("/tasks/{task_id}/workflow/versions", status_code=201, response_model=VersionResponse)
async def create_task_workflow_version_endpoint(
    task_id: uuid.UUID,
    payload: VersionCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> VersionResponse:
    """Сохраняет новую версию плана задачи.

    Невалидный план версии не создаёт: ответ — 400 с кодом `invalid_plan` и списком
    проблем. Версия во время прогона ждёт подтверждения человека (D7).
    """

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    version = await save_version(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        definition=payload.definition,
        known_roles=frozenset(ROLES),
        created_by_user_id=actor.user_id,
        summary=payload.summary,
    )
    return _version_response(version)
