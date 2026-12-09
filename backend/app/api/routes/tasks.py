"""Маршруты задач и шагов офиса: доска, карточка, комментарии, отмена и запуск шага.

Маршруты `GET` и `POST /projects/{project_id}/tasks`, `GET /tasks/{task_id}`,
`POST /tasks/{task_id}/comments`, `POST /tasks/{task_id}/cancel` и
`POST /tasks/{task_id}/steps` реализуют доску и карточку задачи (D13).

Обработчики тонкие: право проверяет policy-слой (`authorize`), состояние меняет сервис
офиса (`app.office.tasks`, `app.office.steps`), ответ собирается из состояния.
Тексты названия, описания, комментариев, вопросов и ответов — это состояние задачи,
которое читает интерфейс, поэтому в ответе API они есть; в журнал событий они не
попадают — за это отвечает сервисный слой (D11).

Пути заданы без префикса workspace: workspace проекта берётся из самого проекта, а
workspace задачи — из самой задачи. Задача чужого workspace и проект чужого workspace
не раскрываются: policy-слой отвечает 404, недостаточная роль или область токена —
403 с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.events.reader import get_head_cursor
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.contracts import TASK_FINAL_STATUSES
from app.office.models import Approval, Artifact, Question, Task, TaskComment, TaskStep
from app.office.profiles import known_profile_keys, resolve_profile
from app.office.tasks import (
    HandoffEntry,
    TaskCard,
    TaskSummary,
    add_comment,
    cancel_task,
    create_task,
    get_task_card,
    list_project_tasks,
)
from app.workflow.models import ExecutionRun, NodeExecution
from app.workflow.plans import save_version
from app.workflow.playbooks import resolve_playbook, single_role_plan_definition
from app.workflow.runs import active_run, create_run

router = APIRouter(route_class=TransactionalRoute, tags=["office"])


class TaskCreateRequest(BaseModel):
    """Создание задачи человеком: название обязательно, описание и `playbook_slug` опциональны."""

    title: str
    description: str = ""
    playbook_slug: str | None = None


class TaskCommentRequest(BaseModel):
    """Комментарий к задаче: текст."""

    content: str


class TaskStepRequest(BaseModel):
    """Запуск задачи человеком: профиль `role_key` или плейбук `playbook_slug` и входной payload."""

    role_key: str | None = None
    playbook_slug: str | None = None
    input_payload: dict[str, Any] | None = None


class TaskResponse(BaseModel):
    """Задача: идентификаторы, название, описание, статус, роль и времена."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    title: str
    description: str
    status: str
    current_role: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ActiveStepResponse(BaseModel):
    """Активный шаг задачи в списке доски."""

    id: uuid.UUID
    seq: int
    role_key: str
    status: str


class TaskSummaryResponse(BaseModel):
    """Задача в списке доски: идентификатор, название, статус, роль, шаг и время."""

    id: uuid.UUID
    title: str
    status: str
    current_role: str | None
    active_step: ActiveStepResponse | None
    updated_at: datetime


class StepResponse(BaseModel):
    """Шаг задачи: порядковый номер, роль, статус, источник и входной payload."""

    id: uuid.UUID
    seq: int
    role_key: str
    status: str
    source: str
    from_role: str | None
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    input_payload: dict[str, Any]
    error_code: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class HandoffResponse(BaseModel):
    """Передача задачи между ролями: отправитель, получатель и время."""

    from_step_id: uuid.UUID | None
    from_role: str
    to_step_id: uuid.UUID
    to_role: str
    created_at: datetime


class QuestionResponse(BaseModel):
    """Вопрос роли человеку: текст, контекст, статус и ответ."""

    id: uuid.UUID
    status: str
    question: str
    context: str | None
    answer: str | None
    answered_by: uuid.UUID | None
    asked_at: datetime
    expires_at: datetime
    answered_at: datetime | None


class ApprovalResponse(BaseModel):
    """Подтверждение задачи: вид, статус, описание и решение."""

    id: uuid.UUID
    kind: str
    status: str
    tool_name: str | None
    summary: str | None
    task_id: uuid.UUID | None
    step_id: uuid.UUID | None
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: uuid.UUID | None
    comment: str | None


class ArtifactResponse(BaseModel):
    """Артефакт задачи: вид, название, содержимое или адрес, версия."""

    id: uuid.UUID
    kind: str
    title: str
    content: str | None
    url: str | None
    metadata: dict[str, Any]
    version: int = 1
    node_execution_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime | None = None


class CommentResponse(BaseModel):
    """Комментарий задачи: текст, автор и время."""

    id: uuid.UUID
    author_id: uuid.UUID | None
    content: str
    created_at: datetime


class TimelineEntryResponse(BaseModel):
    """Запись таймлайна: вид записи, идентификатор и время появления."""

    kind: str
    id: uuid.UUID
    created_at: datetime


class TaskCardResponse(BaseModel):
    """Карточка задачи: задача, таймлайн и `head_cursor` журнала."""

    task: TaskResponse
    steps: list[StepResponse]
    handoffs: list[HandoffResponse]
    questions: list[QuestionResponse]
    approvals: list[ApprovalResponse]
    artifacts: list[ArtifactResponse]
    comments: list[CommentResponse]
    timeline: list[TimelineEntryResponse]
    head_cursor: str = "0:0"


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: идентификатор нужен policy-слою для проверки прав.

    Проверку прав делает policy-слой: обработчик только находит workspace проекта.
    """

    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


async def _task_of(session: AsyncSession, *, task_id: uuid.UUID) -> Task:
    """Задача по идентификатору: её workspace и проект нужны policy-слою.

    Права на саму задачу ещё нет, поэтому ищем её по идентификатору: чужая задача не
    раскрывается, policy-слой отвечает 404, когда участник не состоит в workspace
    задачи или не имеет доступа к её проекту.
    """

    task = await session.get(Task, task_id)
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


def _task_response(task: Task) -> TaskResponse:
    """Задача в ответе API."""

    return TaskResponse(
        id=task.id,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
        title=task.title,
        description=task.description,
        status=task.status,
        current_role=task.current_role,
        created_by=task.created_by,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def _summary_response(summary: TaskSummary) -> TaskSummaryResponse:
    """Задача в списке доски."""

    step = summary.active_step
    return TaskSummaryResponse(
        id=summary.id,
        title=summary.title,
        status=summary.status,
        current_role=summary.current_role,
        active_step=(
            ActiveStepResponse(
                id=step.id,
                seq=step.seq,
                role_key=step.role_key,
                status=step.status,
            )
            if step is not None
            else None
        ),
        updated_at=summary.updated_at,
    )


def _step_response(step: TaskStep) -> StepResponse:
    """Шаг задачи в ответе API."""

    return StepResponse(
        id=step.id,
        seq=step.seq,
        role_key=step.role_key,
        status=step.status,
        source=step.source,
        from_role=step.from_role,
        session_id=step.session_id,
        turn_id=step.turn_id,
        input_payload=dict(step.input_payload),
        error_code=step.error_code,
        started_at=step.started_at,
        finished_at=step.finished_at,
        created_at=step.created_at,
    )


def _handoff_response(entry: HandoffEntry) -> HandoffResponse:
    """Передача между ролями в ответе API."""

    return HandoffResponse(
        from_step_id=entry.from_step_id,
        from_role=entry.from_role,
        to_step_id=entry.to_step_id,
        to_role=entry.to_role,
        created_at=entry.created_at,
    )


def _question_response(question: Question) -> QuestionResponse:
    """Вопрос человеку в ответе API."""

    return QuestionResponse(
        id=question.id,
        status=question.status,
        question=question.question,
        context=question.context,
        answer=question.answer,
        answered_by=question.answered_by,
        asked_at=question.asked_at,
        expires_at=question.expires_at,
        answered_at=question.answered_at,
    )


def _approval_response(approval: Approval) -> ApprovalResponse:
    """Подтверждение задачи в ответе API."""

    return ApprovalResponse(
        id=approval.id,
        kind=approval.kind,
        status=approval.status,
        tool_name=approval.tool_name,
        summary=approval.summary,
        task_id=approval.task_id,
        step_id=approval.step_id,
        requested_at=approval.requested_at,
        expires_at=approval.expires_at,
        decided_at=approval.decided_at,
        decided_by=approval.decided_by,
        comment=approval.comment,
    )


def _artifact_response(artifact: Artifact) -> ArtifactResponse:
    """Артефакт задачи в ответе API."""

    return ArtifactResponse(
        id=artifact.id,
        kind=artifact.kind,
        title=artifact.title,
        content=artifact.content,
        url=artifact.url,
        metadata=dict(artifact.metadata_),
        version=int(artifact.version),
        node_execution_id=artifact.node_execution_id,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
    )


def _comment_response(comment: TaskComment) -> CommentResponse:
    """Комментарий задачи в ответе API."""

    return CommentResponse(
        id=comment.id,
        author_id=comment.author_id,
        content=comment.content,
        created_at=comment.created_at,
    )


def _card_response(card: TaskCard, *, head_cursor: str = "0:0") -> TaskCardResponse:
    """Карточка задачи с таймлайном в ответе API."""

    return TaskCardResponse(
        task=_task_response(card.task),
        steps=[_step_response(step) for step in card.steps],
        handoffs=[_handoff_response(entry) for entry in card.handoffs],
        questions=[_question_response(question) for question in card.questions],
        approvals=[_approval_response(approval) for approval in card.approvals],
        artifacts=[_artifact_response(artifact) for artifact in card.artifacts],
        comments=[_comment_response(comment) for comment in card.comments],
        timeline=[
            TimelineEntryResponse(kind=entry.kind, id=entry.id, created_at=entry.created_at)
            for entry in card.timeline
        ],
        head_cursor=head_cursor,
    )


@router.get("/projects/{project_id}/tasks", response_model=list[TaskSummaryResponse])
async def list_project_tasks_endpoint(
    project_id: uuid.UUID,
    response: Response,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[TaskSummaryResponse]:
    """Задачи проекта для доски: идентификатор, название, статус, роль, шаг и время."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.TASK_READ, workspace_id=workspace_id, project_id=project_id
    )
    head = await get_head_cursor(session)
    summaries = await list_project_tasks(session, workspace_id=workspace_id, project_id=project_id)
    response.headers["X-Berry-Head-Cursor"] = head.format()
    return [_summary_response(summary) for summary in summaries]


@router.post("/projects/{project_id}/tasks", status_code=201, response_model=TaskResponse)
async def create_project_task_endpoint(
    project_id: uuid.UUID,
    payload: TaskCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> TaskResponse:
    """Создаёт задачу проекта (и при указании `playbook_slug` сразу запускает `ExecutionRun`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.TASK_CREATE, workspace_id=workspace_id, project_id=project_id
    )
    task = await create_task(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=payload.title,
        description=payload.description,
        created_by=actor.user_id,
    )
    if payload.playbook_slug and payload.playbook_slug.strip():
        slug = payload.playbook_slug.strip()
        playbook = await resolve_playbook(
            session, workspace_id=workspace_id, project_id=project_id, slug=slug
        )
        if playbook is None or not playbook.enabled:
            raise ValidationError(f"Плейбук `{slug}` не найден или отключён")
        known_roles = await known_profile_keys(
            session, workspace_id=workspace_id, project_id=project_id
        )
        version = await save_version(
            session,
            workspace_id=workspace_id,
            task_id=task.id,
            definition=dict(playbook.definition),
            known_roles=known_roles,
            created_by_user_id=actor.user_id,
        )
        await create_run(
            session,
            workspace_id=workspace_id,
            task_id=task.id,
            version_id=version.id,
            playbook_slug=playbook.slug,
            source="human",
        )
        await session.refresh(task)
    return _task_response(task)


@router.get("/tasks/{task_id}", response_model=TaskCardResponse)
async def get_task_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> TaskCardResponse:
    """Карточка задачи с шагами, handoff, вопросами, подтверждениями и комментариями."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_READ,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    head = await get_head_cursor(session)
    card = await get_task_card(session, workspace_id=task.workspace_id, task_id=task_id)
    return _card_response(card, head_cursor=head.format())


@router.post("/tasks/{task_id}/comments", status_code=201, response_model=CommentResponse)
async def add_task_comment_endpoint(
    task_id: uuid.UUID,
    payload: TaskCommentRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> CommentResponse:
    """Добавляет комментарий к задаче."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    comment = await add_comment(
        session,
        workspace_id=task.workspace_id,
        task=task,
        content=payload.content,
        author_id=actor.user_id,
    )
    return _comment_response(comment)


@router.post("/tasks/{task_id}/cancel", response_model=TaskResponse)
async def cancel_task_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> TaskResponse:
    """Отменяет задачу: активный шаг, ожидающие вопросы и подтверждения — `cancelled`."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    cancelled = await cancel_task(
        session,
        workspace_id=task.workspace_id,
        task=task,
        cancelled_by=actor.user_id,
    )
    # updated_at считается на стороне БД: без refresh чтение атрибута делает ленивый запрос.
    await session.refresh(cancelled)
    return _task_response(cancelled)


def _node_execution_as_step(execution: NodeExecution, *, seq: int) -> StepResponse:
    """Представляет `NodeExecution` в совместимом формате `StepResponse`."""

    return StepResponse(
        id=execution.id,
        seq=seq,
        role_key=execution.role_key or execution.node_type,
        status=execution.status,
        source=execution.source,
        from_role=execution.from_role,
        session_id=execution.session_id,
        turn_id=execution.turn_id,
        input_payload=dict(execution.input_payload),
        error_code=execution.error_code,
        started_at=execution.started_at,
        finished_at=execution.finished_at,
        created_at=execution.created_at,
    )


@router.post("/tasks/{task_id}/steps", status_code=201, response_model=StepResponse)
async def start_task_step_endpoint(
    task_id: uuid.UUID,
    payload: TaskStepRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> StepResponse:
    """Запускает единый `ExecutionRun` по профилю `role_key` или плейбуку `playbook_slug`."""

    task = await _task_of(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.TASK_WRITE,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    if task.status in TASK_FINAL_STATUSES:
        raise ConflictError("Завершённую или отменённую задачу нельзя запустить повторно")
    if await active_run(session, task_id=task.id) is not None:
        raise ConflictError("У задачи уже есть активный прогон")

    known_roles = await known_profile_keys(
        session, workspace_id=task.workspace_id, project_id=task.project_id
    )
    playbook_slug: str | None = None
    if payload.playbook_slug and payload.playbook_slug.strip():
        slug = payload.playbook_slug.strip()
        playbook = await resolve_playbook(
            session,
            workspace_id=task.workspace_id,
            project_id=task.project_id,
            slug=slug,
        )
        if playbook is None or not playbook.enabled:
            raise ValidationError(f"Плейбук `{slug}` не найден или отключён")
        definition = dict(playbook.definition)
        playbook_slug = playbook.slug
    elif payload.role_key and payload.role_key.strip():
        profile = await resolve_profile(
            session,
            workspace_id=task.workspace_id,
            project_id=task.project_id,
            role_key=payload.role_key.strip(),
        )
        if profile is None:
            raise ValidationError(f"Профиль `{payload.role_key}` не найден в проекте")
        definition = single_role_plan_definition(role_key=profile.role_key, title=profile.name)
    else:
        raise ValidationError("Укажите `role_key` или `playbook_slug`")

    version = await save_version(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        definition=definition,
        known_roles=known_roles,
        created_by_user_id=actor.user_id,
    )
    run: ExecutionRun = await create_run(
        session,
        workspace_id=task.workspace_id,
        task_id=task.id,
        version_id=version.id,
        playbook_slug=playbook_slug,
        initial_payload=payload.input_payload or {},
        source="human",
    )
    execution = (
        (
            await session.execute(
                select(NodeExecution)
                .where(NodeExecution.run_id == run.id)
                .order_by(NodeExecution.created_at, NodeExecution.id)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if execution is None:
        raise ConflictError("Не удалось создать стартовый узел прогона")
    return _node_execution_as_step(execution, seq=1)
