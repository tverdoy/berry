"""Маршруты Phase 3: каталог тулзов, политика тулзов, вызовы тулзов и песочница сессии.

Заглушка: доменная логика ещё не реализована, обработчики отвечают 501. Схема путей и
методов зафиксирована design.md (D14) и другими воркерами не меняется.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["tools"],
)

ToolMode = Literal["disabled", "allowed", "approval_required"]


class ToolItem(BaseModel):
    """Тулз каталога с эффективным режимом."""

    name: str
    description: str
    kind: str
    default_mode: str
    mode: str
    approval_mandatory: bool
    requires_sandbox: bool


class ToolCatalogResponse(BaseModel):
    tools: list[ToolItem]


class ToolPolicyUpdateRequest(BaseModel):
    mode: ToolMode


class ToolPolicyResponse(BaseModel):
    name: str
    mode: str


class ToolApprovalSummary(BaseModel):
    """Запрос подтверждения, связанный с вызовом тулза."""

    id: uuid.UUID
    status: str
    decided_by: uuid.UUID | None = None
    decided_at: datetime | None = None
    comment: str | None = None


class ToolCallItem(BaseModel):
    id: uuid.UUID
    turn_id: uuid.UUID
    seq: int
    iteration: int
    name: str
    kind: str
    arguments: dict[str, Any]
    status: str
    result: str | None = None
    result_length: int
    is_error: bool
    error_code: str | None = None
    approval: ToolApprovalSummary | None = None
    sandbox_run_id: uuid.UUID | None = None
    subagent_session_id: uuid.UUID | None = None
    mcp_server_id: uuid.UUID | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime


class ToolCallListResponse(BaseModel):
    tool_calls: list[ToolCallItem]


class SandboxRunItem(BaseModel):
    """Песочница хода: контейнер и рабочая копия репозитория."""

    id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    status: str
    image: str | None = None
    container_id: str | None = None
    worktree_path: str | None = None
    exit_code: int | None = None
    started_at: datetime | None = None
    stopped_at: datetime | None = None
    created_at: datetime


@router.get("/tools", response_model=ToolCatalogResponse)
async def list_tools_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ToolCatalogResponse:
    """Каталог тулзов проекта с эффективным режимом."""

    await authorize(
        session, actor, Action.TOOL_READ, workspace_id=workspace_id, project_id=project_id
    )
    raise HTTPException(status_code=501, detail="Каталог тулзов ещё не реализован")


@router.put("/tools/{tool_name}", response_model=ToolPolicyResponse)
async def update_tool_policy_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tool_name: str,
    payload: ToolPolicyUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ToolPolicyResponse:
    """Режим тулза в проекте: disabled, allowed или approval_required."""

    await authorize(
        session, actor, Action.TOOL_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    raise HTTPException(status_code=501, detail="Политика тулзов ещё не реализована")


@router.get("/agent-sessions/{session_id}/tool-calls", response_model=ToolCallListResponse)
async def list_tool_calls_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    limit: int = Query(default=200, ge=1, le=500),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ToolCallListResponse:
    """Вызовы тулзов сессии."""

    await authorize(
        session,
        actor,
        Action.AGENT_SESSION_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Список вызовов тулзов ещё не реализован")


@router.get("/agent-sessions/{session_id}/sandbox", response_model=SandboxRunItem | None)
async def get_session_sandbox_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> SandboxRunItem | None:
    """Последняя песочница сессии или null."""

    await authorize(
        session,
        actor,
        Action.AGENT_SESSION_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Песочница сессии ещё не реализована")
