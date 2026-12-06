"""Маршруты Phase 3: запросы подтверждения опасных вызовов тулзов.

Заглушка: доменная логика ещё не реализована, обработчики отвечают 501. Схема путей и
методов зафиксирована design.md (D14) и другими воркерами не меняется.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["approvals"],
)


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
    raise HTTPException(status_code=501, detail="Список запросов подтверждения ещё не реализован")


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
    raise HTTPException(status_code=501, detail="Подтверждение запроса ещё не реализовано")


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
    raise HTTPException(status_code=501, detail="Отклонение запроса ещё не реализовано")
