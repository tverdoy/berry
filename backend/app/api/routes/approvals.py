"""Маршруты запросов подтверждения опасных вызовов тулзов (D4, D14).

Обработчики тонкие: право проверяется через policy-слой, решение принимает сервис
approval, а ответ собирается из доменного объекта. Решение по чужому workspace не
раскрывает существование запроса: отвечает 404.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError, ValidationError
from app.identity.policy import Action, ActorContext, authorize
from app.tools.approvals import DECISION_APPROVE, DECISION_DENY, decide_approval
from app.tools.contracts import APPROVAL_STATUSES
from app.tools.models import ToolApproval

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["approvals"],
)

# Фильтр без статуса: все запросы проекта.
STATUS_ALL = "all"


class ApprovalItem(BaseModel):
    """Запрос подтверждения опасного вызова тулза."""

    id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    tool_call_id: uuid.UUID
    tool_name: str
    arguments: dict[str, Any]
    status: str
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    decided_by: uuid.UUID | None = None
    comment: str | None = None


class ApprovalListResponse(BaseModel):
    approvals: list[ApprovalItem]


class ApprovalDecisionRequest(BaseModel):
    comment: str | None = Field(default=None, max_length=1000)


def _approval_item(approval: ToolApproval) -> ApprovalItem:
    return ApprovalItem(
        id=approval.id,
        session_id=approval.session_id,
        turn_id=approval.turn_id,
        tool_call_id=approval.tool_call_id,
        tool_name=approval.tool_name,
        arguments=approval.arguments,
        status=approval.status,
        requested_at=approval.requested_at,
        expires_at=approval.expires_at,
        decided_at=approval.decided_at,
        decided_by=approval.decided_by,
        comment=approval.comment,
    )


async def _find_approval(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    approval_id: uuid.UUID,
) -> ToolApproval:
    """Ищет запрос подтверждения в проекте: чужой проект даёт 404."""

    result = await session.execute(
        select(ToolApproval)
        .join(AgentSession, AgentSession.id == ToolApproval.session_id)
        .where(
            ToolApproval.id == approval_id,
            AgentSession.workspace_id == workspace_id,
            AgentSession.project_id == project_id,
        )
    )
    approval = result.scalar_one_or_none()
    if approval is None:
        raise NotFoundError("Запрос подтверждения не найден")
    return approval


@router.get("/approvals", response_model=ApprovalListResponse)
async def list_approvals_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    status: str = Query(default="pending", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ApprovalListResponse:
    """Запросы подтверждения проекта с фильтром по статусу."""

    await authorize(
        session, actor, Action.APPROVAL_READ, workspace_id=workspace_id, project_id=project_id
    )
    if status != STATUS_ALL and status not in APPROVAL_STATUSES:
        raise ValidationError(f"Недопустимый статус запроса подтверждения: {status}")
    stmt = (
        select(ToolApproval)
        .join(AgentSession, AgentSession.id == ToolApproval.session_id)
        .where(
            AgentSession.workspace_id == workspace_id,
            AgentSession.project_id == project_id,
        )
    )
    if status != STATUS_ALL:
        stmt = stmt.where(ToolApproval.status == status)
    result = await session.execute(stmt.order_by(ToolApproval.requested_at).limit(limit))
    return ApprovalListResponse(approvals=[_approval_item(item) for item in result.scalars().all()])


async def _decide(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    approval_id: uuid.UUID,
    decision: str,
    decided_by: uuid.UUID,
    comment: str | None,
) -> ApprovalItem:
    approval = await _find_approval(
        session, workspace_id=workspace_id, project_id=project_id, approval_id=approval_id
    )
    updated = await decide_approval(
        session,
        workspace_id=workspace_id,
        approval=approval,
        decision=decision,
        decided_by=decided_by,
        comment=comment,
    )
    return _approval_item(updated)


@router.post("/approvals/{id}/approve", response_model=ApprovalItem)
async def approve_approval_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    approval_id: uuid.UUID = Path(alias="id"),
    payload: ApprovalDecisionRequest | None = None,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ApprovalItem:
    """Подтверждение опасного вызова: ход продолжается после решения."""

    await authorize(
        session, actor, Action.APPROVAL_DECIDE, workspace_id=workspace_id, project_id=project_id
    )
    return await _decide(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        approval_id=approval_id,
        decision=DECISION_APPROVE,
        decided_by=actor.user_id,
        comment=payload.comment if payload is not None else None,
    )


@router.post("/approvals/{id}/deny", response_model=ApprovalItem)
async def deny_approval_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    approval_id: uuid.UUID = Path(alias="id"),
    payload: ApprovalDecisionRequest | None = None,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ApprovalItem:
    """Отклонение опасного вызова: модель получает результат с ошибкой."""

    await authorize(
        session, actor, Action.APPROVAL_DECIDE, workspace_id=workspace_id, project_id=project_id
    )
    return await _decide(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        approval_id=approval_id,
        decision=DECISION_DENY,
        decided_by=actor.user_id,
        comment=payload.comment if payload is not None else None,
    )
