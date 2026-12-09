"""Очереди человека: ожидающие вопросы и подтверждения workspace (D7, D8).

Очередь — проекция существующих таблиц `questions` и `approvals`: отдельной
сущности нет, поэтому сервис читает состояние напрямую и ничего не пишет.
Счётчики считаются по тем же спискам, что отдаются в ответе: счётчик всегда
совпадает с числом элементов списка (D7).

Предел очереди задаёт настройка `BERRY_SURFACE_QUEUE_LIMIT`: запрошенный клиентом
лимит ограничивается ею, поэтому ответ не растёт выше предела.

Права проверяет policy-слой: сервис очередей не знает ни ролей, ни областей токена,
а маршрут `GET /workspaces/{workspace_id}/queues` проверяет `question.read` и
`approval.read` до выборки (D14).

Тексты вопросов, контекста и описаний подтверждений — состояние задачи, которое
читает интерфейс; в журнал событий, метрики, логи и спаны они не попадают (D11).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.core.config import get_settings
from app.office.contracts import APPROVAL_PENDING, QUESTION_PENDING
from app.office.models import Approval, Question, Task, TaskStep


@dataclass(frozen=True, slots=True)
class ApprovalEntry:
    """Подтверждение очереди вместе с проектом его сессии (D7)."""

    approval: Approval
    project_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class QueueCounts:
    """Счётчики очередей: они совпадают с числом элементов списков (D7)."""

    questions: int
    approvals: int
    approvals_by_kind: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkspaceQueues:
    """Очереди workspace: ожидающие вопросы и подтверждения со счётчиками (D7)."""

    questions: list[Question]
    approvals: list[ApprovalEntry]
    counts: QueueCounts


@dataclass(frozen=True, slots=True)
class ActionStatuses:
    """Статусы шага и задачи после действия человека (D8)."""

    step_id: uuid.UUID | None = None
    step_status: str | None = None
    task_id: uuid.UUID | None = None
    task_status: str | None = None


def queue_limit(limit: int | None = None) -> int:
    """Предел очереди: настройка `BERRY_SURFACE_QUEUE_LIMIT` (D7).

    Запрошенный лимит ограничивается настройкой: очередь не растёт выше предела,
    даже если клиент запросил больше.
    """

    maximum = max(1, get_settings().surface_queue_limit)
    if limit is None:
        return maximum
    return max(1, min(limit, maximum))


async def pending_questions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    project_ids: Sequence[uuid.UUID] | None = None,
    limit: int | None = None,
) -> list[Question]:
    """Ожидающие вопросы workspace: от более ранних к более поздним.

    Первым в очереди тот, кто ждёт дольше: порядок совпадает с порядком
    подтверждений в общей очереди (D7).

    Чужой workspace не раскрывается: выборка идёт по workspace, а проект —
    фильтр очереди, а не источник доступа (D7). Перечень видимых проектов
    ограничивает очередь: вопрос закрытого проекта не попадает в очередь
    участника без доступа к нему (D14).
    """

    stmt = select(Question).where(
        Question.workspace_id == workspace_id,
        Question.status == QUESTION_PENDING,
    )
    if project_id is not None:
        stmt = stmt.where(Question.project_id == project_id)
    if project_ids is not None:
        stmt = stmt.where(Question.project_id.in_(list(project_ids)))
    stmt = stmt.order_by(Question.asked_at, Question.id).limit(queue_limit(limit))
    return list((await session.execute(stmt)).scalars().all())


async def pending_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    project_ids: Sequence[uuid.UUID] | None = None,
    kind: str | None = None,
    limit: int | None = None,
) -> list[ApprovalEntry]:
    """Ожидающие подтверждения workspace (`LEFT OUTER JOIN AgentSession + Task`)."""

    resolved_project = func.coalesce(AgentSession.project_id, Task.project_id)
    resolved_workspace = func.coalesce(AgentSession.workspace_id, Task.workspace_id)
    stmt = (
        select(Approval, resolved_project)
        .outerjoin(AgentSession, AgentSession.id == Approval.session_id)
        .outerjoin(Task, Task.id == Approval.task_id)
        .where(
            resolved_workspace == workspace_id,
            Approval.status == APPROVAL_PENDING,
        )
    )
    if project_id is not None:
        stmt = stmt.where(
            or_(
                and_(
                    AgentSession.workspace_id == workspace_id,
                    AgentSession.project_id == project_id,
                ),
                and_(
                    Task.workspace_id == workspace_id,
                    Task.project_id == project_id,
                ),
            )
        )
    if project_ids is not None:
        allowed_projects = list(project_ids)
        if not allowed_projects:
            return []
        stmt = stmt.where(
            or_(
                and_(
                    AgentSession.workspace_id == workspace_id,
                    AgentSession.project_id.in_(allowed_projects),
                ),
                and_(
                    Task.workspace_id == workspace_id,
                    Task.project_id.in_(allowed_projects),
                ),
            )
        )
    if kind is not None:
        stmt = stmt.where(Approval.kind == kind)
    stmt = stmt.order_by(Approval.requested_at, Approval.id).limit(queue_limit(limit))
    rows = (await session.execute(stmt)).all()
    return [ApprovalEntry(approval=approval, project_id=project) for approval, project in rows]


async def workspace_queues(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    project_ids: Sequence[uuid.UUID] | None = None,
    kind: str | None = None,
    limit: int | None = None,
) -> WorkspaceQueues:
    """Очереди workspace: вопросы, подтверждения и счётчики одним чтением (D7).

    Счётчики считаются по отданным спискам: счётчик в ответе всегда совпадает с
    числом элементов списка, а сумма счётчиков по видам — с числом подтверждений.
    """

    questions = await pending_questions(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        project_ids=project_ids,
        limit=limit,
    )
    approvals = await pending_approvals(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        project_ids=project_ids,
        kind=kind,
        limit=limit,
    )
    by_kind: dict[str, int] = {}
    for entry in approvals:
        by_kind[entry.approval.kind] = by_kind.get(entry.approval.kind, 0) + 1
    return WorkspaceQueues(
        questions=questions,
        approvals=approvals,
        counts=QueueCounts(
            questions=len(questions),
            approvals=len(approvals),
            approvals_by_kind=by_kind,
        ),
    )


async def action_statuses(
    session: AsyncSession,
    *,
    task_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
) -> ActionStatuses:
    """Статусы шага и задачи после действия человека (D8).

    Шаг и задача читаются из той же сессии, что и действие: в ней уже виден
    переход, сделанный сервисом (ответ вернул шаг в `running`, задачу — в
    `in_progress`).
    """

    step = await session.get(TaskStep, step_id) if step_id is not None else None
    task = await session.get(Task, task_id) if task_id is not None else None
    return ActionStatuses(
        step_id=step.id if step is not None else None,
        step_status=step.status if step is not None else None,
        task_id=task.id if task is not None else None,
        task_status=task.status if task is not None else None,
    )
