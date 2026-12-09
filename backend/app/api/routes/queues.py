"""Маршрут очередей человека: ожидающие вопросы и подтверждения workspace (D7, D13).

Маршрут `GET /workspaces/{workspace_id}/queues` отдаёт обе очереди одним ответом:
списки, фильтры и счётчики. Счётчик в шапке не требует отдельного запроса, а
счётчики ответа совпадают с числом элементов списков (D7).

Обработчик тонкий: право проверяет policy-слой (`authorize`) до выборки, данные
собирает сервис очередей (`app.office.queues`), а ответ — из доменных объектов.
Тексты вопросов и описаний подтверждений в ответе есть — их читает интерфейс;
в журнал событий, метрики, логи и спаны они не попадают (D11).

Путь задан с префиксом workspace: очередь принадлежит workspace, а не проекту.
Чужой workspace не раскрывается: policy-слой отвечает 404, недостаточная роль или
область токена — 403 с событием отказа (D14).
"""

from __future__ import annotations

import importlib
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ValidationError
from app.core.redaction import redact
from app.events.reader import get_head_cursor
from app.identity.policy import Action, ActorContext, authorize
from app.identity.workspaces import visible_project_ids
from app.observability.metrics import record_surface_queue_item
from app.office.contracts import APPROVAL_KINDS
from app.office.models import Question
from app.office.queues import ApprovalEntry, workspace_queues

router = APIRouter(route_class=TransactionalRoute, tags=["office"])


class QueueQuestionItem(BaseModel):
    """Вопрос в очереди workspace: текст, контекст, задача, проект и срок (v2, D7)."""

    id: uuid.UUID
    task_id: uuid.UUID
    project_id: uuid.UUID
    step_id: uuid.UUID | None
    node_execution_id: uuid.UUID | None = None
    status: str
    question: str
    context: str | None
    asked_at: datetime
    expires_at: datetime


class QueueApprovalItem(BaseModel):
    """Подтверждение в очереди workspace (`session_id`/`turn_id` nullable)."""

    id: uuid.UUID
    kind: str
    status: str
    tool_name: str | None
    summary: str | None
    task_id: uuid.UUID | None
    step_id: uuid.UUID | None
    node_execution_id: uuid.UUID | None = None
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: uuid.UUID | None
    comment: str | None
    project_id: uuid.UUID
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    tool_call_id: uuid.UUID | None
    arguments: dict[str, Any] | None
    run_id: uuid.UUID | None = None
    plan_version_id: uuid.UUID | None = None


class QueueCountsItem(BaseModel):
    """Счётчики очередей: вопросы, подтверждения и подтверждения по видам (D7)."""

    questions: int
    approvals: int
    approvals_by_kind: dict[str, int]


class WorkspaceQueuesResponse(BaseModel):
    """Очереди workspace: списки, счётчики и `head_cursor` одним ответом (D7, D10)."""

    questions: list[QueueQuestionItem]
    approvals: list[QueueApprovalItem]
    counts: QueueCountsItem
    head_cursor: str


def _question_item(question: Question) -> QueueQuestionItem:
    """Вопрос в ответе очереди: текст, контекст, задача, проект и срок."""

    return QueueQuestionItem(
        id=question.id,
        task_id=question.task_id,
        project_id=question.project_id,
        step_id=question.step_id,
        node_execution_id=question.node_execution_id,
        status=question.status,
        question=question.question,
        context=question.context,
        asked_at=question.asked_at,
        expires_at=question.expires_at,
    )


def _approval_item(entry: ApprovalEntry) -> QueueApprovalItem:
    """Подтверждение в ответе очереди: аргументы строго отредактированы (D6)."""

    approval = entry.approval
    safe_args = (
        approval.arguments_redacted
        if approval.arguments_redacted is not None
        else (redact(approval.arguments) if approval.arguments is not None else None)
    )
    return QueueApprovalItem(
        id=approval.id,
        kind=approval.kind,
        status=approval.status,
        tool_name=approval.tool_name,
        summary=approval.summary,
        task_id=approval.task_id,
        step_id=approval.step_id,
        node_execution_id=approval.node_execution_id,
        requested_at=approval.requested_at,
        expires_at=approval.expires_at,
        decided_at=approval.decided_at,
        decided_by=approval.decided_by,
        comment=approval.comment,
        project_id=entry.project_id,
        session_id=approval.session_id,
        turn_id=approval.turn_id,
        tool_call_id=approval.tool_call_id,
        arguments=safe_args if isinstance(safe_args, dict) else None,
        run_id=approval.execution_run_id or approval.run_id,
        plan_version_id=approval.plan_version_id,
    )


@lru_cache(maxsize=1)
def _workflow_run_model() -> Any | None:
    """Модель прогона `ExecutionRun` единого DAG-движка."""

    try:
        module = importlib.import_module("app.workflow.models")
    except ModuleNotFoundError:
        return None
    model = getattr(module, "ExecutionRun", None) or getattr(module, "WorkflowRun", None)
    return model if isinstance(model, type) else None


async def workflow_run_status(
    session: AsyncSession, *, task_id: uuid.UUID | None
) -> tuple[uuid.UUID | None, str | None]:
    """Идентификатор и статус последнего прогона задачи в порядке `(created_at DESC, id DESC)`."""

    model = _workflow_run_model()
    if model is None or task_id is None:
        return None, None
    result = await session.execute(
        select(model)
        .where(model.task_id == task_id)
        .order_by(model.created_at.desc(), model.id.desc())
        .limit(1)
    )
    run = result.scalars().first()
    if run is None:
        return None, None
    return uuid.UUID(str(run.id)), str(run.status)


@router.get("/workspaces/{workspace_id}/queues", response_model=WorkspaceQueuesResponse)
async def workspace_queues_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None = Query(default=None),
    kind: str | None = Query(default=None, max_length=32),
    limit: int | None = Query(default=None, ge=1),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> WorkspaceQueuesResponse:
    """Очереди человека workspace: ожидающие вопросы и подтверждения (D7).

    Фильтры: проект сужает обе очереди, вид — очередь подтверждений, лимит
    ограничен настройкой `BERRY_SURFACE_QUEUE_LIMIT`. Счётчики ответа совпадают
    с числом элементов списков.

    Чужой workspace — 404, недостаточная роль или область токена — 403 с
    событием отказа, недопустимый вид подтверждения — 400. Закрытый проект не
    раскрывается: в очередь попадают только проекты, видимые участнику (D14).
    """

    if kind is not None and kind not in APPROVAL_KINDS:
        raise ValidationError(f"Недопустимый вид подтверждения: {kind}")
    auth = await authorize(
        session, actor, Action.QUESTION_READ, workspace_id=workspace_id, project_id=project_id
    )
    await authorize(
        session, actor, Action.APPROVAL_READ, workspace_id=workspace_id, project_id=project_id
    )
    project_ids = await visible_project_ids(
        session, workspace_id=workspace_id, user_id=actor.user_id, role=auth.role
    )
    queues = await workspace_queues(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        project_ids=project_ids,
        kind=kind,
        limit=limit,
    )
    # Показанные записи очередей: вид записи и результат показа, без текстов (D15).
    for _ in queues.questions:
        record_surface_queue_item(kind="question", result="shown")
    for _ in queues.approvals:
        record_surface_queue_item(kind="approval", result="shown")
    head = await get_head_cursor(session)
    return WorkspaceQueuesResponse(
        questions=[_question_item(question) for question in queues.questions],
        approvals=[_approval_item(entry) for entry in queues.approvals],
        counts=QueueCountsItem(
            questions=queues.counts.questions,
            approvals=queues.counts.approvals,
            approvals_by_kind=queues.counts.approvals_by_kind,
        ),
        head_cursor=head.format(),
    )
