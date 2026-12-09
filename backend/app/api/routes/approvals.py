"""Маршруты общей очереди подтверждений: список и решение (D6, D13).

Подтверждение — единая сущность с видами `tool_call`, `task_acceptance` и
`plan_change`. Очередь общая для workspace участника: `GET /approvals` отдаёт
подтверждения с фильтрами по статусу, виду и проекту, а
`POST /approvals/{approval_id}/decide` принимает решение по подтверждению любого вида.

Решение возвращает не только подтверждение, но и обновлённые статусы шага, задачи
и прогона: панель показывает состояние сразу, не дожидаясь следующего события потока (D8).

Обработчики тонкие: право проверяет policy-слой (`authorize`) до доменной операции,
решение принимает сервис подтверждений (`app.office.approvals`), изменяющий запрос
требует CSRF, а транзакция коммитится до ответа клиенту.

Пути заданы без префикса workspace: workspace и проект подтверждения берутся из его
сессии, а у подтверждения версии плана — из его задачи: сессии у него нет (D7).
Подтверждение чужого workspace не раскрывается: policy-слой отвечает 404,
недостаточная роль или область токена — 403 с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.api.deps import get_actor, require_csrf
from app.api.routes.queues import workflow_run_status
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.redaction import redact
from app.events.reader import get_head_cursor
from app.identity.models import Membership, Project
from app.identity.policy import Action, ActorContext, authorize
from app.identity.roles import Role
from app.identity.workspaces import visible_project_ids
from app.office.approvals import DECISIONS, decide_approval
from app.office.contracts import (
    APPROVAL_EXPIRED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KINDS,
    APPROVAL_STATUSES,
)
from app.office.models import Approval, Task
from app.office.queues import action_statuses
from app.workflow.models import WorkflowVersion
from app.workflow.plans import decide_version, expire_version

router = APIRouter(route_class=TransactionalRoute, tags=["office"])

# Фильтр без статуса: все подтверждения workspace.
STATUS_ALL = "all"
# Статус очереди по умолчанию: ожидающие решения человека.
DEFAULT_STATUS = "pending"
# Размер страницы очереди по умолчанию и максимум.
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class ApprovalQueueItem(BaseModel):
    """Подтверждение в общей очереди: поля вида зависят от `kind` (D6, D13)."""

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
    # Сессия и ход есть у вызова тулза и приёмки; подтверждение версии плана их не имеет (D7).
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    tool_call_id: uuid.UUID | None
    arguments: dict[str, Any] | None
    # Прогон и версия плана: они есть только у подтверждения вида plan_change (D7).
    run_id: uuid.UUID | None
    plan_version_id: uuid.UUID | None


class ApprovalListResponse(BaseModel):
    """Очередь подтверждений участника."""

    approvals: list[ApprovalQueueItem]
    head_cursor: str = "0:0"


class EntityStatus(BaseModel):
    """Идентификатор и статус сущности: шага, задачи или прогона (D8)."""

    id: uuid.UUID | None
    status: str | None


class ApprovalDecisionResponse(ApprovalQueueItem):
    """Решение человека: подтверждение и обновлённые статусы шага, задачи и прогона (D8)."""

    step: EntityStatus | None
    task: EntityStatus | None
    run: EntityStatus | None


class ApprovalDecisionRequest(BaseModel):
    """Решение человека по подтверждению: `approve` или `deny`."""

    decision: str
    comment: str | None = Field(default=None, max_length=1000)


def _queue_item(approval: Approval, *, project_id: uuid.UUID) -> ApprovalQueueItem:
    """Подтверждение в ответе API: поля вида зависят от `kind` (D6)."""

    safe_args = (
        approval.arguments_redacted
        if approval.arguments_redacted is not None
        else (redact(approval.arguments) if approval.arguments is not None else None)
    )
    return ApprovalQueueItem(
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
        project_id=project_id,
        session_id=approval.session_id,
        turn_id=approval.turn_id,
        tool_call_id=approval.tool_call_id,
        arguments=safe_args if isinstance(safe_args, dict) else None,
        run_id=approval.execution_run_id or approval.run_id,
        plan_version_id=approval.plan_version_id,
    )


async def _member_workspace_ids(session: AsyncSession, *, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Workspace участника: очередь подтверждений общая для всех его workspace (D13)."""

    result = await session.execute(
        select(Membership.workspace_id)
        .where(Membership.user_id == user_id)
        .order_by(Membership.workspace_id)
    )
    return list(result.scalars().all())


async def _authorized_workspace_ids(
    session: AsyncSession, actor: ActorContext, action: Action
) -> list[tuple[uuid.UUID, Role]]:
    """Workspace участника и его роль в них: очередь общая для всех его workspace (D13).

    Право проверяется до выборки: участник без членства не видит чужих workspace (404),
    а недостаточная роль или область токена дают 403 с событием отказа.
    """

    workspace_ids = await _member_workspace_ids(session, user_id=actor.user_id)
    if not workspace_ids:
        raise NotFoundError("Workspace не найден")
    memberships: list[tuple[uuid.UUID, Role]] = []
    for workspace_id in workspace_ids:
        auth = await authorize(session, actor, action, workspace_id=workspace_id)
        memberships.append((workspace_id, auth.role))
    return memberships


async def _approval_context(
    session: AsyncSession, *, approval_id: uuid.UUID
) -> tuple[Approval, uuid.UUID, uuid.UUID]:
    """Подтверждение с его workspace и проектом: они нужны policy-слою.

    Права на подтверждение ещё нет, поэтому ищем его по идентификатору: чужое
    подтверждение не раскрывается, policy-слой отвечает 404, когда участник не состоит
    в workspace сессии или не имеет доступа к её проекту.

    Вызов тулза и приёмка ссылаются на сессию агента, подтверждение версии плана — на
    задачу: сессии у него нет, его может создать человек (D7).
    """

    approval = await session.get(Approval, approval_id)
    if approval is None:
        raise NotFoundError("Запрос подтверждения не найден")
    if approval.session_id is not None:
        agent_session = await session.get(AgentSession, approval.session_id)
        if agent_session is None:
            raise NotFoundError("Запрос подтверждения не найден")
        return approval, agent_session.workspace_id, agent_session.project_id
    if approval.task_id is not None:
        task = await session.get(Task, approval.task_id)
        if task is not None:
            return approval, task.workspace_id, task.project_id
    raise NotFoundError("Запрос подтверждения не найден")


@router.get("/approvals", response_model=ApprovalListResponse)
async def list_approvals_endpoint(
    status: str = Query(default=DEFAULT_STATUS, max_length=32),
    kind: str | None = Query(default=None, max_length=32),
    project_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ApprovalListResponse:
    """Очередь подтверждений участника: фильтры по статусу, виду и проекту.

    Без проекта очередь общая для всех workspace участника, с проектом — только
    подтверждения этого проекта. Недопустимый статус или вид — 400, чужой проект — 404.
    Закрытый проект не раскрывается: в очереди без фильтра по проекту видны только
    подтверждения проектов, доступных участнику (D14).
    """

    if status != STATUS_ALL and status not in APPROVAL_STATUSES:
        raise ValidationError(f"Недопустимый статус запроса подтверждения: {status}")
    if kind is not None and kind not in APPROVAL_KINDS:
        raise ValidationError(f"Недопустимый вид подтверждения: {kind}")

    # Подтверждение версии плана не ссылается на сессию агента: его workspace и проект
    # берутся из задачи, поэтому соединение с сессией — внешнее (D7).
    stmt = (
        select(Approval, func.coalesce(AgentSession.project_id, Task.project_id))
        .outerjoin(AgentSession, AgentSession.id == Approval.session_id)
        .outerjoin(Task, Task.id == Approval.task_id)
    )
    if project_id is not None:
        project = await session.get(Project, project_id)
        if project is None:
            raise NotFoundError("Проект не найден")
        await authorize(
            session,
            actor,
            Action.APPROVAL_READ,
            workspace_id=project.workspace_id,
            project_id=project_id,
        )
        stmt = stmt.where(
            or_(
                and_(
                    AgentSession.workspace_id == project.workspace_id,
                    AgentSession.project_id == project_id,
                ),
                and_(
                    Task.workspace_id == project.workspace_id,
                    Task.project_id == project_id,
                ),
            )
        )
    else:
        memberships = await _authorized_workspace_ids(session, actor, Action.APPROVAL_READ)
        workspace_ids = [workspace_id for workspace_id, _ in memberships]
        project_ids: list[uuid.UUID] = []
        for workspace_id, role in memberships:
            project_ids.extend(
                await visible_project_ids(
                    session, workspace_id=workspace_id, user_id=actor.user_id, role=role
                )
            )
        stmt = stmt.where(
            or_(
                and_(
                    AgentSession.workspace_id.in_(workspace_ids),
                    AgentSession.project_id.in_(project_ids),
                ),
                and_(
                    Task.workspace_id.in_(workspace_ids),
                    Task.project_id.in_(project_ids),
                ),
            )
        )
    if status != STATUS_ALL:
        stmt = stmt.where(Approval.status == status)
    if kind is not None:
        stmt = stmt.where(Approval.kind == kind)
    result = await session.execute(stmt.order_by(Approval.requested_at).limit(limit))
    rows = result.all()
    head = await get_head_cursor(session)
    return ApprovalListResponse(
        approvals=[_queue_item(approval, project_id=project) for approval, project in rows],
        head_cursor=head.format(),
    )


@router.post("/approvals/{approval_id}/decide", response_model=ApprovalDecisionResponse)
async def decide_approval_endpoint(
    approval_id: uuid.UUID,
    payload: ApprovalDecisionRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ApprovalDecisionResponse:
    """Решение человека по подтверждению любого вида.

    Ответ содержит обновлённые статусы шага, задачи и прогона (D8).

    Повторное решение и истёкший срок — 409, недопустимое решение — 400,
    подтверждение чужого workspace — 404, недостаточная роль или область токена — 403.
    Решение по подтверждению версии плана переводит саму версию: подтверждение делает её
    активной, отклонение или истёкший срок — отклонённой (D7).
    """

    approval, workspace_id, project_id = await _approval_context(session, approval_id=approval_id)
    if approval.kind == APPROVAL_KIND_PLAN_CHANGE:
        decide_action = Action.APPROVAL_DECIDE_PLAN
    elif approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE:
        decide_action = Action.APPROVAL_DECIDE_ACCEPTANCE
    else:
        decide_action = Action.APPROVAL_DECIDE_TOOL
    await authorize(
        session,
        actor,
        decide_action,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    if payload.decision not in DECISIONS:
        raise ValidationError(f"Недопустимое решение по запросу подтверждения: {payload.decision}")
    try:
        decided = await decide_approval(
            session,
            workspace_id=workspace_id,
            approval=approval,
            decision=payload.decision,
            decided_by=actor.user_id,
            comment=payload.comment,
        )
    except ConflictError:
        # Истёкший срок: версия плана отклоняется, а решение не принимается. Переходы
        # фиксируются до ответа: откат запроса их бы отменил (D7).
        await _reject_expired_version(session, workspace_id=workspace_id, approval=approval)
        raise
    if approval.kind == APPROVAL_KIND_PLAN_CHANGE:
        await _decide_plan_version(
            session,
            workspace_id=workspace_id,
            approval=decided,
            decision=payload.decision,
            decided_by=actor.user_id,
        )
    statuses = await action_statuses(session, task_id=decided.task_id, step_id=decided.step_id)
    run_id, run_status = await workflow_run_status(session, task_id=decided.task_id)
    item = _queue_item(decided, project_id=project_id)
    return ApprovalDecisionResponse(
        **item.model_dump(),
        step=EntityStatus(id=statuses.step_id, status=statuses.step_status),
        task=EntityStatus(id=statuses.task_id, status=statuses.task_status),
        run=EntityStatus(id=run_id, status=run_status),
    )


async def _decide_plan_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
    decision: str,
    decided_by: uuid.UUID,
) -> None:
    """Решение по версии плана: версия становится активной или отклонённой (D7)."""

    if approval.plan_version_id is None:
        return
    version = await session.get(WorkflowVersion, approval.plan_version_id)
    if version is None:
        return
    await decide_version(
        session,
        workspace_id=workspace_id,
        version=version,
        decision=decision,
        decided_by=decided_by,
    )


async def _reject_expired_version(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    approval: Approval,
) -> None:
    """Истёкший срок подтверждения версии: версия отклоняется (D7).

    Прогон продолжает исполнять прежнюю версию: переход прогона делает движок.
    """

    if approval.kind != APPROVAL_KIND_PLAN_CHANGE or approval.status != APPROVAL_EXPIRED:
        return
    if approval.plan_version_id is None:
        return
    version = await session.get(WorkflowVersion, approval.plan_version_id)
    if version is None:
        return
    await expire_version(session, workspace_id=workspace_id, version=version)
    # Коммит до ответа: иначе откат запроса отменил бы и решение по сроку, и статус версии.
    await session.commit()
