"""Маршруты настроек репозитория проекта и открытых pull request'ов (D7, D14).

Обработчики тонкие: право проверяется через policy-слой, доменные операции
выполняет слой тулзов. Значение токена репозитория API не возвращает ни одной
роли — только маску (D7, D8).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.config import get_settings
from app.core.db import get_db_session
from app.identity.policy import Action, ActorContext, authorize
from app.tools.git.pull_requests import list_pull_requests
from app.tools.git.repositories import (
    RepositorySettings,
    remove_repository,
    repository_settings,
    save_repository,
)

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
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None
    provider: str
    repository: str
    number: int | None = None
    url: str | None = None
    title: str | None = None
    head_branch: str
    base_branch: str
    status: str
    created_at: datetime


class PullRequestListResponse(BaseModel):
    pull_requests: list[PullRequestItem]


def _response(settings: RepositorySettings | None) -> RepositoryResponse:
    """Ответ API по настройкам репозитория: только маска токена."""

    if settings is None:
        return RepositoryResponse(configured=False)
    return RepositoryResponse(
        configured=True,
        provider=settings.provider,
        url=settings.url,
        default_branch=settings.default_branch,
        token_mask=settings.token_mask,
        updated_at=settings.updated_at,
    )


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
    settings = await repository_settings(session, project_id=project_id)
    return _response(settings)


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
    settings = await save_repository(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        url=payload.url,
        default_branch=payload.default_branch,
        token=payload.token,
        allow_local_repos=get_settings().git_allow_local_repos,
    )
    return _response(settings)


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
    await remove_repository(session, workspace_id=workspace_id, project_id=project_id)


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
    rows = await list_pull_requests(session, project_id=project_id, limit=limit)
    return PullRequestListResponse(
        pull_requests=[
            PullRequestItem(
                id=row.id,
                session_id=row.session_id,
                turn_id=row.turn_id,
                provider=row.provider,
                repository=row.repository,
                number=row.number,
                url=row.url,
                title=row.title,
                head_branch=row.head_branch,
                base_branch=row.base_branch,
                status=row.status,
                created_at=row.created_at,
            )
            for row in rows
        ]
    )
