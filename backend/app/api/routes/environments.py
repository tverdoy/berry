"""Маршруты настройки и сборки среды выполнения проекта (ProjectEnvironment, D4)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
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
from app.core.db import get_db_session, get_session_factory, session_scope
from app.identity.policy import Action, ActorContext, authorize
from app.tools.environments import (
    build_environment_detached,
    get_project_environment,
    save_project_environment,
)
from app.tools.models import ProjectEnvironment
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.sandbox.git import HostGitService

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["environments"],
)


class SidecarConfigPayload(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    image: str = Field(min_length=1, max_length=256)
    env: dict[str, str] = Field(default_factory=dict)
    command: list[str] | None = Field(default=None, max_length=32)
    ready_cmd: str | None = Field(default=None, max_length=512)


class EnvironmentUpdateRequest(BaseModel):
    base_image: str = Field(default="alpine:3.20", min_length=1, max_length=256)
    dockerfile_path: str | None = Field(default=None, max_length=512)
    build_context: str | None = Field(default=None, max_length=512)
    setup_commands: list[str] = Field(default_factory=list, max_length=32)
    cache_paths: list[str] = Field(default_factory=list, max_length=32)
    sidecars: list[SidecarConfigPayload] = Field(default_factory=list, max_length=8)
    cpu_limit: str = Field(default="1.0", max_length=16)
    memory_mb: int = Field(default=1024, ge=128, le=65536)
    disk_quota_mb: int = Field(default=4096, ge=256, le=102400)
    pids_limit: int = Field(default=256, ge=32, le=8192)
    allowed_domains: list[str] = Field(default_factory=list, max_length=64)


class EnvironmentResponse(BaseModel):
    configured: bool
    id: uuid.UUID | None = None
    project_id: uuid.UUID
    base_image: str | None = None
    dockerfile_path: str | None = None
    build_context: str | None = None
    setup_commands: list[str] = Field(default_factory=list)
    cache_paths: list[str] = Field(default_factory=list)
    sidecars: list[dict[str, Any]] = Field(default_factory=list)
    cpu_limit: str | None = None
    memory_mb: int | None = None
    disk_quota_mb: int | None = None
    pids_limit: int | None = None
    allowed_domains: list[str] = Field(default_factory=list)
    built_image_tag: str | None = None
    built_commit_sha: str | None = None
    build_status: str | None = None
    build_log: str | None = None
    approved_by: uuid.UUID | None = None
    approved_at: datetime | None = None
    updated_at: datetime | None = None


class EnvironmentBuildResponse(BaseModel):
    ok: bool
    build_status: str
    built_image_tag: str | None = None
    built_commit_sha: str | None = None
    build_log: str = ""


def _to_response(project_id: uuid.UUID, row: ProjectEnvironment | None) -> EnvironmentResponse:
    if row is None:
        return EnvironmentResponse(configured=False, project_id=project_id)
    return EnvironmentResponse(
        configured=True,
        id=row.id,
        project_id=row.project_id,
        base_image=row.base_image,
        dockerfile_path=row.dockerfile_path,
        build_context=row.build_context,
        setup_commands=list(row.setup_commands),
        cache_paths=list(row.cache_paths),
        sidecars=list(row.sidecars),
        cpu_limit=row.cpu_limit,
        memory_mb=row.memory_mb,
        disk_quota_mb=row.disk_quota_mb,
        pids_limit=row.pids_limit,
        allowed_domains=list(row.allowed_domains),
        built_image_tag=row.built_image_tag,
        built_commit_sha=row.built_commit_sha,
        build_status=row.build_status,
        build_log=row.build_log,
        approved_by=row.approved_by,
        approved_at=row.approved_at,
        updated_at=row.updated_at,
    )


@router.get("/environment", response_model=EnvironmentResponse)
async def get_environment_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> EnvironmentResponse:
    """Возвращает настройки среды выполнения проекта."""

    await authorize(
        session,
        actor,
        Action.ENVIRONMENT_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    row = await get_project_environment(session, project_id=project_id)
    return _to_response(project_id, row)


@router.put("/environment", response_model=EnvironmentResponse)
async def update_environment_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: EnvironmentUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> EnvironmentResponse:
    """Создаёт или обновляет одобренную администратором среду выполнения проекта."""

    await authorize(
        session,
        actor,
        Action.ENVIRONMENT_MANAGE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    row = await save_project_environment(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        approved_by=actor.user_id,
        base_image=payload.base_image,
        dockerfile_path=payload.dockerfile_path,
        build_context=payload.build_context,
        setup_commands=payload.setup_commands,
        cache_paths=payload.cache_paths,
        sidecars=[item.model_dump(exclude_none=True) for item in payload.sidecars],
        cpu_limit=payload.cpu_limit,
        memory_mb=payload.memory_mb,
        disk_quota_mb=payload.disk_quota_mb,
        pids_limit=payload.pids_limit,
        allowed_domains=payload.allowed_domains,
    )
    return _to_response(project_id, row)


@router.post("/environment/build", response_model=EnvironmentBuildResponse)
async def build_environment_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_short_lived),
    _: None = Depends(require_csrf_short_lived),
) -> EnvironmentBuildResponse:
    """Запускает Phase 1 сборку/прогрев среды строго из default_branch вне транзакции БД."""

    async with session_scope() as session:
        await authorize(
            session,
            actor,
            Action.ENVIRONMENT_MANAGE,
            workspace_id=workspace_id,
            project_id=project_id,
        )

    settings = get_settings()
    driver = DockerSandboxDriver(
        output_max_bytes=settings.sandbox_output_max_bytes,
        sandbox_root=settings.sandbox_root,
        host_root=settings.sandbox_host_root,
        daemon=sandbox_daemon(settings),
    )
    from pathlib import Path

    git_service = HostGitService(
        sandbox_root=Path(settings.sandbox_root),
        author_name=settings.git_author_name,
        author_email=settings.git_author_email,
        allow_local_repos=settings.git_allow_local_repos,
    )
    result = await build_environment_detached(
        session_factory=get_session_factory(),
        workspace_id=workspace_id,
        project_id=project_id,
        driver=driver,
        git_service=git_service,
        settings=settings,
    )
    return EnvironmentBuildResponse(
        ok=result.ok,
        build_status=result.build_status,
        built_image_tag=result.built_image_tag,
        built_commit_sha=result.built_commit_sha,
        build_log=result.build_log,
    )
