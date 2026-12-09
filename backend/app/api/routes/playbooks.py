"""CRUD-маршруты шаблонов DAG-плейбуков проекта (v2, D1, D3)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.profiles import known_profile_keys
from app.workflow.playbooks import (
    ResolvedPlaybook,
    create_playbook,
    delete_project_playbook,
    list_project_playbooks,
    upsert_project_playbook,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/playbooks",
    tags=["office"],
)


class PlaybookItem(BaseModel):
    id: uuid.UUID | None = None
    slug: str
    name: str
    description: str
    definition: dict[str, Any]
    is_builtin: bool
    enabled: bool
    scope: str


class PlaybookCreateRequest(BaseModel):
    slug: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    definition: dict[str, Any]
    enabled: bool = True


class PlaybookUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    definition: dict[str, Any] | None = None
    enabled: bool | None = None


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    workspace_id = await session.scalar(
        select(Project.workspace_id).where(Project.id == project_id)
    )
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    return workspace_id


def _item(pb: ResolvedPlaybook) -> PlaybookItem:
    return PlaybookItem(
        id=pb.id,
        slug=pb.slug,
        name=pb.name,
        description=pb.description,
        definition=dict(pb.definition),
        is_builtin=pb.is_builtin,
        enabled=pb.enabled,
        scope=pb.scope,
    )


@router.get("", response_model=list[PlaybookItem])
async def list_project_playbooks_endpoint(
    project_id: uuid.UUID,
    include_disabled: bool = False,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[PlaybookItem]:
    """Список доступных DAG-плейбуков проекта (встроенные и пользовательские)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.WORKFLOW_READ, workspace_id=workspace_id, project_id=project_id
    )
    playbooks = await list_project_playbooks(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        include_disabled=include_disabled,
    )
    return [_item(pb) for pb in playbooks]


@router.post("", status_code=201, response_model=PlaybookItem)
async def create_project_playbook_endpoint(
    project_id: uuid.UUID,
    payload: PlaybookCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> PlaybookItem:
    """Создаёт пользовательский плейбук в проекте (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    roles = await known_profile_keys(session, workspace_id=workspace_id, project_id=project_id)
    row = await create_playbook(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        slug=payload.slug,
        name=payload.name,
        description=payload.description,
        definition=payload.definition,
        known_roles=roles,
        enabled=payload.enabled,
    )
    return PlaybookItem(
        id=row.id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        definition=dict(row.definition),
        is_builtin=bool(row.is_builtin),
        enabled=bool(row.enabled),
        scope="project",
    )


@router.put("/{slug}", response_model=PlaybookItem)
async def update_project_playbook_endpoint(
    project_id: uuid.UUID,
    slug: str,
    payload: PlaybookUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> PlaybookItem:
    """Обновляет или переопределяет плейбук проекта (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    roles = await known_profile_keys(session, workspace_id=workspace_id, project_id=project_id)
    row = await upsert_project_playbook(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        slug=slug,
        known_roles=roles,
        name=payload.name,
        description=payload.description,
        definition=payload.definition,
        enabled=payload.enabled,
    )
    return PlaybookItem(
        id=row.id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        definition=dict(row.definition),
        is_builtin=bool(row.is_builtin),
        enabled=bool(row.enabled),
        scope="project",
    )


@router.delete("/{slug}", status_code=204)
async def delete_project_playbook_endpoint(
    project_id: uuid.UUID,
    slug: str,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> Response:
    """Удаляет пользовательский плейбук или проектное переопределение встроенного."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    await delete_project_playbook(
        session, workspace_id=workspace_id, project_id=project_id, slug=slug
    )
    return Response(status_code=204)
