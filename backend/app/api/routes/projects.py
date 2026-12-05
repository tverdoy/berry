"""Проекты workspace: список, создание, изменение, удаление."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ValidationError
from app.events.publisher import publish
from app.identity.events import PROJECT_CREATED, PROJECT_DELETED, PROJECT_UPDATED
from app.identity.policy import Action, ActorContext, authorize
from app.identity.workspaces import (
    create_project,
    delete_project,
    list_projects,
    update_project,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects",
    tags=["projects"],
)

VISIBILITIES = ("workspace", "restricted")


class ProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    visibility: str = "workspace"


class ProjectResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    visibility: str
    created_at: datetime


def _validate_visibility(value: str) -> str:
    if value not in VISIBILITIES:
        raise ValidationError(f"visibility должна быть одной из: {', '.join(VISIBILITIES)}")
    return value


@router.get("", response_model=list[ProjectResponse])
async def list_projects_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProjectResponse]:
    auth = await authorize(session, actor, Action.PROJECT_READ, workspace_id=workspace_id)
    projects = await list_projects(
        session, workspace_id=workspace_id, user_id=actor.user_id, role=auth.role
    )
    return [
        ProjectResponse(
            id=project.id,
            workspace_id=project.workspace_id,
            name=project.name,
            visibility=project.visibility,
            created_at=project.created_at,
        )
        for project in projects
    ]


@router.post("", status_code=201, response_model=ProjectResponse)
async def create_project_endpoint(
    workspace_id: uuid.UUID,
    payload: ProjectRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProjectResponse:
    await authorize(session, actor, Action.PROJECT_CREATE, workspace_id=workspace_id)
    visibility = _validate_visibility(payload.visibility)
    project = await create_project(
        session,
        workspace_id=workspace_id,
        name=payload.name,
        created_by=actor.user_id,
        visibility=visibility,
    )
    await publish(
        session,
        event_type=PROJECT_CREATED,
        payload={
            "entity_id": str(project.id),
            "name": project.name,
            "visibility": project.visibility,
        },
        idempotency_key=f"project:{project.id}:created",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return ProjectResponse(
        id=project.id,
        workspace_id=project.workspace_id,
        name=project.name,
        visibility=project.visibility,
        created_at=project.created_at,
    )


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ProjectResponse:
    """Проект доступен участнику workspace; ограниченный проект — только по явному доступу."""

    auth = await authorize(
        session, actor, Action.PROJECT_READ, workspace_id=workspace_id, project_id=project_id
    )
    project = auth.project
    assert project is not None  # noqa: S101 - authorize гарантирует наличие проекта
    return ProjectResponse(
        id=project.id,
        workspace_id=project.workspace_id,
        name=project.name,
        visibility=project.visibility,
        created_at=project.created_at,
    )


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: ProjectRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProjectResponse:
    auth = await authorize(
        session, actor, Action.PROJECT_UPDATE, workspace_id=workspace_id, project_id=project_id
    )
    project = auth.project
    assert project is not None  # noqa: S101 - authorize гарантирует наличие проекта
    await update_project(
        session,
        project=project,
        name=payload.name,
        visibility=_validate_visibility(payload.visibility),
    )
    await publish(
        session,
        event_type=PROJECT_UPDATED,
        payload={
            "entity_id": str(project.id),
            "name": project.name,
            "visibility": project.visibility,
        },
        idempotency_key=f"project:{project.id}:updated:{uuid.uuid4()}",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return ProjectResponse(
        id=project.id,
        workspace_id=project.workspace_id,
        name=project.name,
        visibility=project.visibility,
        created_at=project.created_at,
    )


@router.delete("/{project_id}", status_code=204)
async def delete_project_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    auth = await authorize(
        session, actor, Action.PROJECT_DELETE, workspace_id=workspace_id, project_id=project_id
    )
    project = auth.project
    assert project is not None  # noqa: S101 - authorize гарантирует наличие проекта
    await publish(
        session,
        event_type=PROJECT_DELETED,
        payload={"entity_id": str(project.id), "name": project.name},
        idempotency_key=f"project:{project.id}:deleted",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    await delete_project(session, project=project)
