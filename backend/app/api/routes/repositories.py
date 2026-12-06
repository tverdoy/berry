"""Маршруты Phase 3: настройки репозитория проекта и открытые pull request'ы.

Заглушка: доменная логика ещё не реализована, обработчики отвечают 501. Схема путей и
методов зафиксирована design.md (D14) и другими воркерами не меняется.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["repositories"],
)


class RepositoryResponse(BaseModel):
    """Настройки репозитория проекта: значение токена не возвращается."""

    configured: bool
    provider: str | None = None
    url: str | None = None
    default_branch: str | None = None
    token_mask: str | None = None
    updated_at: datetime | None = None


class RepositoryUpdateRequest(BaseModel):
    url: str = Field(min_length=1, max_length=512)
    default_branch: str = Field(min_length=1, max_length=255)
    token: str | None = Field(default=None, max_length=2048)


class PullRequestItem(BaseModel):
    """Pull request, открытый агентом."""

    id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    provider: str
    repository: str
    number: int
    url: str
    title: str
    head_branch: str
    base_branch: str
    status: str
    created_at: datetime


class PullRequestListResponse(BaseModel):
    pull_requests: list[PullRequestItem]


@router.get("/repository", response_model=RepositoryResponse)
async def get_repository_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> RepositoryResponse:
    """Настройки репозитория проекта: только маска токена."""

    await authorize(
        session,
        actor,
        Action.REPOSITORY_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Настройки репозитория ещё не реализованы")


@router.put("/repository", response_model=RepositoryResponse)
async def update_repository_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: RepositoryUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RepositoryResponse:
    """Настройки репозитория: URL, ветка и токен."""

    await authorize(
        session,
        actor,
        Action.REPOSITORY_MANAGE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Настройки репозитория ещё не реализованы")


@router.delete("/repository", status_code=204)
async def delete_repository_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    """Удаление настроек репозитория проекта."""

    await authorize(
        session,
        actor,
        Action.REPOSITORY_MANAGE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Удаление настроек репозитория ещё не реализовано")


@router.get("/pull-requests", response_model=PullRequestListResponse)
async def list_pull_requests_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> PullRequestListResponse:
    """Pull request'ы, открытые агентом в проекте."""

    await authorize(
        session,
        actor,
        Action.REPOSITORY_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    raise HTTPException(status_code=501, detail="Список pull request'ов ещё не реализован")
