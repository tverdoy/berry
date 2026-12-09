"""Маршруты плана задачи и прогона: чтение, версии, перезапуск и бюджет (D2, D7, D10, D12).

Маршруты `GET /tasks/{task_id}/workflow` и `POST /tasks/{task_id}/workflow/versions`
отдают план задачи с активной версией и историей версий и сохраняют новую версию.
Маршруты прогона `GET /tasks/{task_id}/workflow/run`,
`POST /tasks/{task_id}/workflow/restart` и `PUT /tasks/{task_id}/workflow/budget`
отдают прогон с попытками, перезапускают остановленный прогон и меняют его лимиты.

Обработчики тонкие: право проверяет policy-слой (`authorize`) до доменной операции,
изменяющий запрос требует CSRF, а транзакция коммитится до ответа клиенту.

Пути заданы без префикса workspace: workspace и проект задачи берутся из самой задачи.
Задача чужого workspace не раскрывается: policy-слой отвечает 404, недостаточная роль
или область токена — 403 с событием отказа.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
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
from app.workflow.attempts import list_attempts
from app.workflow.budgets import change_budget
from app.workflow.models import NodeAttempt, WorkflowRun, WorkflowVersion
from app.workflow.plans import TaskPlan, get_plan, save_version
from app.workflow.runs import (
    get_run,
    restart_run,
    run_response,
    run_view,
    start_run_for_version,
)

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


class RunView(BaseModel):
    """Прогон в ответе маршрута: статус, текущая нода, счётчики, расход и лимиты (D10)."""

    id: uuid.UUID
    task_id: uuid.UUID
    plan_id: uuid.UUID
    version_id: uuid.UUID
    status: str
    current_node_key: str | None
    iterations: int
    rework_count: int
    # Стоимость отдаётся строкой: точная десятичная сумма не теряет разрядов.
    spent_cost_usd: str
    spent_tokens: int
    # Лимиты прогона: всегда четыре ключа, отсутствие лимита — `null` (D12).
    limits: dict[str, float | int | None]
    error_code: str | None
    started_at: str | None
    finished_at: str | None


class AttemptView(BaseModel):
    """Попытка ноды в ответе маршрута: нода, номер, статус и исход (D10)."""

    id: uuid.UUID
    node_key: str
    node_type: str
    role_key: str | None
    attempt_number: int
    status: str
    outcome: str | None
    error_code: str | None
    step_id: uuid.UUID | None
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    started_at: str | None
    finished_at: str | None


class RunResponse(BaseModel):
    """Ответ о прогоне: прогон и его попытки (D10)."""

    run: RunView
    attempts: list[AttemptView]


class RunOnlyResponse(BaseModel):
    """Ответ об изменении бюджета: прогон без попыток (D12)."""

    run: RunView


class BudgetLimitsRequest(BaseModel):
    """Лимиты прогона в запросе: ключ — «применить», `null` — «снять лимит» (D12).

    Отсутствующий ключ лимит не меняет: в ответе остаются четыре ключа, а снятый
    лимит приходит значением `null`.
    """

    cost_usd: float | None = None
    tokens: int | None = None
    max_iterations: int | None = None
    max_rework: int | None = None


class BudgetChangeRequest(BaseModel):
    """Запрос изменения бюджета прогона: набор лимитов (D12)."""

    limits: BudgetLimitsRequest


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
    проблем. Версия во время прогона ждёт подтверждения человека (D7). Первая версия
    плана запускает прогон задачи (workflow-runs).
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
    await start_run_for_version(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        version=version,
    )
    return _version_response(version)


def _run_view(run: WorkflowRun) -> RunView:
    """Прогон в ответе маршрута: сервисный вид приводится к схеме API (D10)."""

    return RunView.model_validate(run_view(run))


def _run_response(run: WorkflowRun, attempts: Sequence[NodeAttempt]) -> RunResponse:
    """Ответ о прогоне: прогон и его попытки (D10)."""

    payload = run_response(run, attempts)
    return RunResponse(
        run=RunView.model_validate(payload["run"]),
        attempts=[AttemptView.model_validate(attempt) for attempt in payload["attempts"]],
    )


@router.get("/tasks/{task_id}/workflow/run", response_model=RunResponse)
async def get_task_workflow_run_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> RunResponse:
    """Прогон задачи: статус, текущая нода, счётчики, расход и попытки (D10).

    Отдаётся последний прогон задачи: после перезапуска он новый. У задачи без
    прогона — 404, у задачи чужого workspace — 404.
    """

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_READ,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    run = await get_run(session, workspace_id=task.workspace_id, task_id=task.id)
    attempts = await list_attempts(session, run=run)
    return _run_response(run, attempts)


@router.post("/tasks/{task_id}/workflow/restart", status_code=201, response_model=RunResponse)
async def restart_task_workflow_run_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RunResponse:
    """Перезапуск остановленного прогона: новый прогон с ноды остановки (D12).

    Активный прогон перезапустить нельзя — 409. Новый прогон создаётся на активной
    версии плана, начинается с ноды остановки, получает тот же входной payload и
    сохраняет накопленный расход: перезапуск не обходит бюджет. Если бюджет прежнего
    прогона не восстановлен, новый прогон сразу останавливается с кодом
    `budget_exhausted` — состояние прогона видно в ответе.
    """

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    run = await get_run(session, workspace_id=task.workspace_id, task_id=task.id)
    new_run = await restart_run(session, workspace_id=task.workspace_id, run=run)
    attempts = await list_attempts(session, run=new_run)
    return _run_response(new_run, attempts)


@router.put("/tasks/{task_id}/workflow/budget", response_model=RunOnlyResponse)
async def change_task_workflow_budget_endpoint(
    task_id: uuid.UUID,
    payload: BudgetChangeRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RunOnlyResponse:
    """Изменение лимитов прогона: накопленный расход сохраняется (D12).

    Бюджет меняется и у остановленного прогона: сценарий «продолжение после
    исчерпания» — участник поднимает лимит и перезапускает прогон. Лимит ниже
    накопленного расхода допустим, но новые попытки тогда не создаются.

    Ключ в теле — «применить», отсутствующий ключ — «не менять», а явный `null` —
    «снять лимит»: снятый лимит сохраняется в прогоне и больше не ограничивает его.
    """

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    limits = payload.limits.model_dump(exclude_unset=True)
    if any(value is None for value in limits.values()):
        await authorize(
            session,
            actor,
            Action.WORKFLOW_BUDGET_UNCAP,
            workspace_id=task.workspace_id,
            project_id=task.project_id,
        )
    run = await get_run(session, workspace_id=task.workspace_id, task_id=task.id)
    await change_budget(
        session,
        run=run,
        # Только переданные ключи: отсутствующий — «не менять», `null` — «снять».
        limits=limits,
        changed_by=actor.user_id,
    )
    return RunOnlyResponse(run=_run_view(run))
