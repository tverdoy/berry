"""Маршруты вопросов офиса: список вопросов проекта и ответ человека (D5, D13).

Маршруты `GET /projects/{project_id}/questions` и `POST /questions/{question_id}/answer`
отдают вопросы проекта с фильтром по статусу и лимитом и принимают ответ человека.

Ответ человека возвращает не только вопрос, но и обновлённые статусы шага, задачи и
прогона: панель показывает состояние сразу, не дожидаясь следующего события потока (D8).

Обработчики тонкие: право проверяет policy-слой (`authorize`) до операции, состояние
меняет сервис вопросов (`app.office.questions`), ответ собирается из доменного объекта.
Тексты вопроса, контекста и ответа — состояние задачи, которое читает интерфейс, поэтому
в ответе API они есть; в журнал событий, метрики, логи и спаны они не попадают — за это
отвечает сервисный слой (D11).

Пути заданы без префикса workspace: workspace проекта берётся из самого проекта, а
workspace вопроса — из самого вопроса. Проект и вопрос чужого workspace не раскрываются:
policy-слой отвечает 404, недостаточная роль или область токена — 403 с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.routes.queues import workflow_run_status
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.models import Question
from app.office.questions import (
    MAX_QUESTIONS_LIMIT,
    answer_question,
    list_project_questions,
)
from app.office.queues import ActionStatuses, action_statuses

router = APIRouter(route_class=TransactionalRoute, tags=["office"])

# Размер страницы вопросов по умолчанию: панели ассистента и карточке задачи хватает полусотни.
DEFAULT_LIMIT = 50


class ProjectQuestionItem(BaseModel):
    """Вопрос проекта: текст, контекст, задача, шаг/узел, срок и ответ."""

    id: uuid.UUID
    task_id: uuid.UUID
    step_id: uuid.UUID | None
    node_execution_id: uuid.UUID | None = None
    status: str
    question: str
    context: str | None
    answer: str | None
    answered_by: uuid.UUID | None
    asked_at: datetime
    expires_at: datetime
    answered_at: datetime | None


class QuestionListResponse(BaseModel):
    """Вопросы проекта от свежих к старым."""

    questions: list[ProjectQuestionItem]


class EntityStatus(BaseModel):
    """Идентификатор и статус сущности: шага, задачи или прогона (D8)."""

    id: uuid.UUID | None
    status: str | None


class QuestionAnswerResponse(ProjectQuestionItem):
    """Ответ человека: вопрос и обновлённые статусы шага, задачи и прогона (D8)."""

    step: EntityStatus | None
    task: EntityStatus | None
    run: EntityStatus | None


class AnswerRequest(BaseModel):
    """Ответ человека на вопрос роли."""

    answer: str


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: идентификатор нужен policy-слою для проверки прав.

    Проверку прав делает policy-слой: обработчик только находит workspace проекта.
    """

    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


async def _question_of(session: AsyncSession, *, question_id: uuid.UUID) -> Question:
    """Вопрос по идентификатору: его workspace и проект нужны policy-слою.

    Права на сам вопрос ещё нет, поэтому ищем его по идентификатору: чужой вопрос не
    раскрывается, policy-слой отвечает 404, когда участник не состоит в workspace вопроса
    или не имеет доступа к его проекту.
    """

    question = await session.get(Question, question_id)
    if question is None:
        raise NotFoundError("Вопрос не найден")
    return question


def _item(question: Question) -> ProjectQuestionItem:
    """Вопрос в ответе API: текст, контекст, задача, шаг/узел, срок и ответ."""

    return ProjectQuestionItem(
        id=question.id,
        task_id=question.task_id,
        step_id=question.step_id,
        node_execution_id=question.node_execution_id,
        status=question.status,
        question=question.question,
        context=question.context,
        answer=question.answer,
        answered_by=question.answered_by,
        asked_at=question.asked_at,
        expires_at=question.expires_at,
        answered_at=question.answered_at,
    )


def _answer_item(
    question: Question,
    *,
    statuses: ActionStatuses,
    run_id: uuid.UUID | None,
    run_status: str | None,
) -> QuestionAnswerResponse:
    """Ответ в ответе API: вопрос и обновлённые статусы шага, задачи и прогона (D8)."""

    item = _item(question)
    return QuestionAnswerResponse(
        **item.model_dump(),
        step=EntityStatus(id=statuses.step_id, status=statuses.step_status),
        task=EntityStatus(id=statuses.task_id, status=statuses.task_status),
        run=EntityStatus(id=run_id, status=run_status),
    )


@router.get("/projects/{project_id}/questions", response_model=QuestionListResponse)
async def list_project_questions_endpoint(
    project_id: uuid.UUID,
    status: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_QUESTIONS_LIMIT),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> QuestionListResponse:
    """Вопросы проекта от свежих к старым: фильтр по статусу и лимит."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.QUESTION_READ, workspace_id=workspace_id, project_id=project_id
    )
    questions = await list_project_questions(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        status=status,
        limit=limit,
    )
    return QuestionListResponse(questions=[_item(question) for question in questions])


@router.post("/questions/{question_id}/answer", response_model=QuestionAnswerResponse)
async def answer_question_endpoint(
    question_id: uuid.UUID,
    payload: AnswerRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> QuestionAnswerResponse:
    """Принимает ответ человека на ожидающий вопрос: ход роли продолжается после ответа.

    Ответ содержит обновлённые статусы шага, задачи и прогона: шаг возвращается в
    `running`, задача — в `in_progress` (D8).

    Повторный ответ — 409, пустой ответ — 400, вопрос чужого workspace — 404.
    """

    question = await _question_of(session, question_id=question_id)
    await authorize(
        session,
        actor,
        Action.QUESTION_ANSWER,
        workspace_id=question.workspace_id,
        project_id=question.project_id,
    )
    answered = await answer_question(
        session,
        question=question,
        answer=payload.answer,
        answered_by=actor.user_id,
    )
    statuses = await action_statuses(session, task_id=answered.task_id, step_id=answered.step_id)
    run_id, run_status = await workflow_run_status(session, task_id=answered.task_id)
    return _answer_item(answered, statuses=statuses, run_id=run_id, run_status=run_status)
