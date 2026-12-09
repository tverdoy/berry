"""Маршруты плана задачи, прогона `ExecutionRun`, бюджета и live `steering` (v2, D1, D3, D12)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize
from app.office.models import Task
from app.office.profiles import known_profile_keys
from app.workflow.attempts import list_attempts
from app.workflow.budgets import change_budget
from app.workflow.models import ExecutionRun, NodeExecution, NodeSteeringNote, WorkflowVersion
from app.workflow.plans import TaskPlan, get_plan, save_version
from app.workflow.runs import (
    get_run,
    restart_run,
    run_response,
    run_view,
    start_run_for_version,
)
from app.workflow.steering import create_steering_note, list_steering_notes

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
    created_by_execution_id: uuid.UUID | None = None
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
    """Прогон в ответе маршрута: статус, текущая нода, счётчики, расход и лимиты."""

    id: uuid.UUID
    task_id: uuid.UUID
    plan_id: uuid.UUID
    version_id: uuid.UUID
    playbook_slug: str | None = None
    status: str
    current_node_key: str | None
    waiting_nodes_count: int = 0
    iterations: int
    rework_count: int
    spent_cost_usd: str
    spent_tokens: int
    limits: dict[str, float | int | None]
    error_code: str | None
    started_at: str | None
    finished_at: str | None


class AttemptView(BaseModel):
    """Исполнение узла `NodeExecution` в ответе маршрута."""

    id: uuid.UUID
    node_key: str
    node_type: str
    role_key: str | None
    attempt_number: int
    visit_seq: int = 1
    retry_seq: int = 0
    plan_version_id: uuid.UUID | None = None
    fanout_group_id: uuid.UUID | None = None
    git_branch: str | None = None
    head_commit_sha: str | None = None
    status: str
    outcome: str | None
    error_code: str | None
    step_id: uuid.UUID | None = None
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    started_at: str | None
    finished_at: str | None


class RunResponse(BaseModel):
    """Ответ о прогоне: прогон и его узлы исполнения."""

    run: RunView
    attempts: list[AttemptView]


class RunOnlyResponse(BaseModel):
    """Ответ об изменении бюджета: прогон без списка узлов."""

    run: RunView


class BudgetLimitsRequest(BaseModel):
    """Лимиты прогона в запросе: ключ — «применить», `null` — «снять лимит»."""

    cost_usd: float | None = None
    tokens: int | None = None
    max_iterations: int | None = None
    max_rework: int | None = None


class BudgetChangeRequest(BaseModel):
    """Запрос изменения бюджета прогона: набор лимитов."""

    limits: BudgetLimitsRequest


class SteeringCreateRequest(BaseModel):
    """Направляющее сообщение (`steering`) активному узлу прогона."""

    content: str = Field(min_length=1, max_length=10_000)
    node_execution_id: uuid.UUID | None = None


class SteeringNoteResponse(BaseModel):
    """Заметка steering: содержимое, целевой узел и статус доставки."""

    id: uuid.UUID
    task_id: uuid.UUID
    run_id: uuid.UUID
    node_execution_id: uuid.UUID
    turn_id: uuid.UUID | None
    author_id: uuid.UUID | None
    content: str
    created_at: datetime
    delivered_at: datetime | None


class SteeringListResponse(BaseModel):
    """Список steering-заметок задачи."""

    notes: list[SteeringNoteResponse]


async def _task_of(session: AsyncSession, *, task_id: uuid.UUID) -> Task:
    task = await session.get(Task, task_id)
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


def _version_response(version: WorkflowVersion) -> VersionResponse:
    return VersionResponse(
        id=version.id,
        version=version.version,
        status=version.status,
        definition=dict(version.definition),
        created_at=version.created_at,
        decided_at=version.decided_at,
        approval_id=version.approval_id,
        created_by_step_id=version.created_by_step_id,
        created_by_execution_id=version.created_by_execution_id,
        created_by_user_id=version.created_by_user_id,
    )


def _plan_response(task_plan: TaskPlan) -> WorkflowPlanResponse:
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


def _steering_response(note: NodeSteeringNote) -> SteeringNoteResponse:
    return SteeringNoteResponse(
        id=note.id,
        task_id=note.task_id,
        run_id=note.run_id,
        node_execution_id=note.node_execution_id,
        turn_id=note.turn_id,
        author_id=note.author_id,
        content=note.content,
        created_at=note.created_at,
        delivered_at=note.delivered_at,
    )


@router.get("/tasks/{task_id}/workflow", response_model=WorkflowPlanResponse)
async def get_task_workflow_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> WorkflowPlanResponse:
    """План задачи: активная версия и история версий."""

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
    """Сохраняет новую версию плана задачи (с валидацией по БД-профилям и активным узлам)."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.WORKFLOW_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    known_roles = await known_profile_keys(
        session, workspace_id=task.workspace_id, project_id=task.project_id
    )
    version = await save_version(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        definition=payload.definition,
        known_roles=known_roles,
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


def _run_view(run: ExecutionRun) -> RunView:
    return RunView.model_validate(run_view(run))


def _run_response(run: ExecutionRun, attempts: Sequence[NodeExecution]) -> RunResponse:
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
    """Прогон задачи: статус, активный узел, счётчики, расход и узлы исполнения."""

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
    """Перезапуск остановленного прогона с ноды остановки (запрещён для `done`/`cancelled`)."""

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
    """Изменение лимитов прогона; снятие потолка (`null`) требует `WORKFLOW_BUDGET_UNCAP`."""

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
        limits=limits,
        changed_by=actor.user_id,
    )
    return RunOnlyResponse(run=_run_view(run))


@router.post(
    "/tasks/{task_id}/workflow/steering",
    status_code=201,
    response_model=SteeringNoteResponse,
)
@router.post(
    "/tasks/{task_id}/steering",
    status_code=201,
    response_model=SteeringNoteResponse,
)
async def create_task_steering_endpoint(
    task_id: uuid.UUID,
    payload: SteeringCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SteeringNoteResponse:
    """Отправляет направляющее сообщение (`steering`) активному узлу без отмены прогона."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    note = await create_steering_note(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        content=payload.content,
        author_id=actor.user_id,
        node_execution_id=payload.node_execution_id,
    )
    return _steering_response(note)


@router.get("/tasks/{task_id}/workflow/steering", response_model=SteeringListResponse)
async def list_task_steering_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> SteeringListResponse:
    """Список направляющих сообщений (`steering`) задачи."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_READ,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    notes = await list_steering_notes(session, workspace_id=task.workspace_id, task_id=task.id)
    return SteeringListResponse(notes=[_steering_response(note) for note in notes])
