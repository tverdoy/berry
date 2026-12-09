"""Маршруты настроек репозитория проекта, проверки подключения и pull request'ов (v2, D5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_actor,
    get_actor_short_lived,
    require_csrf,
    require_csrf_short_lived,
)
from app.api.transactions import TransactionalRoute
from app.core.config import get_settings
from app.core.db import get_db_session, session_scope
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize
from app.tools.contracts import GIT_PROVIDER_GITHUB
from app.tools.git.pull_requests import list_pull_requests
from app.tools.git.repositories import (
    RepositorySettings,
    check_repository_connection,
    get_repository_row,
    remove_repository,
    repository_settings,
    save_repository,
)
from app.tools.sandbox.git import repository_config

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["repositories"],
)


class RepositoryResponse(BaseModel):
    """Настройки репозитория проекта: значения секретов не возвращаются."""

    configured: bool
    provider: str | None = None
    url: str | None = None
    api_base_url: str | None = None
    default_branch: str | None = None
    token_mask: str | None = None
    webhook_secret_mask: str | None = None
    updated_at: datetime | None = None


class RepositoryUpdateRequest(BaseModel):
    provider: str = Field(default=GIT_PROVIDER_GITHUB, min_length=1, max_length=32)
    url: str = Field(min_length=1, max_length=1024)
    api_base_url: str | None = Field(default=None, max_length=512)
    default_branch: str = Field(min_length=1, max_length=255)
    token: str | None = Field(default=None, max_length=2048)
    clear_token: bool = False
    webhook_secret: str | None = Field(default=None, max_length=2048)


class RepositoryCheckResponse(BaseModel):
    """Итог проверки подключения репозитория (вне транзакции БД)."""

    ok: bool
    provider: str
    repository: str | None = None
    default_branch: str | None = None
    permissions: dict[str, bool] = Field(default_factory=dict)
    error_code: str | None = None
    message: str | None = None


class PullRequestItem(BaseModel):
    """Pull request, открытый агентом."""

    id: uuid.UUID
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    provider: str
    repository: str
    number: int | None = None
    url: str | None = None
    title: str | None = None
    head_branch: str
    base_branch: str
    status: str
    ci_status: str | None = None
    review_summary: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class PullRequestListResponse(BaseModel):
    pull_requests: list[PullRequestItem]


def _response(settings: RepositorySettings | None) -> RepositoryResponse:
    if settings is None:
        return RepositoryResponse(configured=False)
    return RepositoryResponse(
        configured=True,
        provider=settings.provider,
        url=settings.url,
        api_base_url=settings.api_base_url,
        default_branch=settings.default_branch,
        token_mask=settings.token_mask,
        webhook_secret_mask=settings.webhook_secret_mask,
        updated_at=settings.updated_at,
    )


@router.get("/repository", response_model=RepositoryResponse)
async def get_repository_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> RepositoryResponse:
    """Настройки репозитория проекта: только маски секретов."""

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
    """Настройки репозитория: провайдер, URL, per-repo API URL, ветка, токен и секрет вебхука."""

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
        provider=payload.provider,
        url=payload.url,
        api_base_url=payload.api_base_url,
        default_branch=payload.default_branch,
        token=payload.token,
        clear_token=payload.clear_token,
        webhook_secret=payload.webhook_secret,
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


@router.post("/repository/check", response_model=RepositoryCheckResponse)
async def check_repository_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_short_lived),
    _: None = Depends(require_csrf_short_lived),
) -> RepositoryCheckResponse:
    """Проверяет доступность репозитория и права токена полностью вне транзакции БД (D5)."""

    async with session_scope() as session:
        await authorize(
            session,
            actor,
            Action.REPOSITORY_MANAGE,
            workspace_id=workspace_id,
            project_id=project_id,
        )
        row = await get_repository_row(session, project_id=project_id)
        if row is None:
            raise NotFoundError("Репозиторий проекта не настроен")
        config = repository_config(row)

    result = await check_repository_connection(config)
    return RepositoryCheckResponse(
        ok=result.ok,
        provider=result.provider,
        repository=result.repository,
        default_branch=result.default_branch,
        permissions=dict(result.permissions),
        error_code=result.error_code,
        message=result.message,
    )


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
                task_id=row.task_id,
                provider=row.provider,
                repository=row.repository,
                number=row.number,
                url=row.url,
                title=row.title,
                head_branch=row.head_branch,
                base_branch=row.base_branch,
                status=row.status,
                ci_status=row.ci_status,
                review_summary=row.review_summary,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
            for row in rows
        ]
    )
