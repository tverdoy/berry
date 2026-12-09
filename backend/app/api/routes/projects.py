"""Проекты workspace и участники закрытых проектов: список, создание, изменение, удаление."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError, ValidationError
from app.events.publisher import publish
from app.identity.audit import audit_key
from app.identity.events import (
    PROJECT_CREATED,
    PROJECT_DELETED,
    PROJECT_MEMBER_ADDED,
    PROJECT_MEMBER_REMOVED,
    PROJECT_UPDATED,
)
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.identity.workspaces import (
    add_project_member,
    create_project,
    delete_project,
    list_project_members,
    list_projects,
    remove_project_member,
    update_project,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects",
    tags=["projects"],
)

project_members_router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/members",
    tags=["projects"],
)

VISIBILITIES = ("workspace", "restricted")


class ProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    visibility: str = "workspace"
    allow_member_acceptance: bool | None = None


class ProjectResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    visibility: str
    allow_member_acceptance: bool = False
    created_at: datetime


class ProjectMemberCreateRequest(BaseModel):
    user_id: uuid.UUID


class ProjectMemberResponse(BaseModel):
    project_id: uuid.UUID
    user_id: uuid.UUID
    username: str
    added_at: datetime


def _validate_visibility(value: str) -> str:
    if value not in VISIBILITIES:
        raise ValidationError(f"visibility должна быть одной из: {', '.join(VISIBILITIES)}")
    return value


def _project_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        workspace_id=project.workspace_id,
        name=project.name,
        visibility=project.visibility,
        allow_member_acceptance=project.allow_member_acceptance,
        created_at=project.created_at,
    )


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
    return [_project_response(project) for project in projects]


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
    if payload.allow_member_acceptance is not None:
        project.allow_member_acceptance = payload.allow_member_acceptance
        await session.flush()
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
    return _project_response(project)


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
    return _project_response(project)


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
        allow_member_acceptance=payload.allow_member_acceptance,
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
    return _project_response(project)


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


async def _list_members_impl(
    session: AsyncSession,
    *,
    actor: ActorContext,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> list[ProjectMemberResponse]:
    await authorize(
        session, actor, Action.PROJECT_READ, workspace_id=workspace_id, project_id=project_id
    )
    rows = await list_project_members(session, project_id=project_id)
    return [
        ProjectMemberResponse(
            project_id=grant.project_id,
            user_id=user.id,
            username=user.username,
            added_at=grant.created_at,
        )
        for grant, user in rows
    ]


async def _add_member_impl(
    session: AsyncSession,
    *,
    actor: ActorContext,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> ProjectMemberResponse:
    await authorize(
        session,
        actor,
        Action.PROJECT_MEMBER_MANAGE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    grant, user = await add_project_member(
        session, workspace_id=workspace_id, project_id=project_id, user_id=user_id
    )
    await publish(
        session,
        event_type=PROJECT_MEMBER_ADDED,
        payload={
            "entity_id": f"{project_id}:{user_id}",
            "project_id": str(project_id),
            "user_id": str(user_id),
        },
        idempotency_key=audit_key(PROJECT_MEMBER_ADDED),
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return ProjectMemberResponse(
        project_id=grant.project_id,
        user_id=user.id,
        username=user.username,
        added_at=grant.created_at,
    )


async def _remove_member_impl(
    session: AsyncSession,
    *,
    actor: ActorContext,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    await authorize(
        session,
        actor,
        Action.PROJECT_MEMBER_MANAGE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    await remove_project_member(session, project_id=project_id, user_id=user_id)
    await publish(
        session,
        event_type=PROJECT_MEMBER_REMOVED,
        payload={
            "entity_id": f"{project_id}:{user_id}",
            "project_id": str(project_id),
            "user_id": str(user_id),
        },
        idempotency_key=audit_key(PROJECT_MEMBER_REMOVED),
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )


async def _project_workspace_id(session: AsyncSession, project_id: uuid.UUID) -> uuid.UUID:
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


@router.get("/{project_id}/members", response_model=list[ProjectMemberResponse])
async def list_workspace_project_members_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProjectMemberResponse]:
    return await _list_members_impl(
        session, actor=actor, workspace_id=workspace_id, project_id=project_id
    )


@router.post("/{project_id}/members", status_code=201, response_model=ProjectMemberResponse)
async def add_workspace_project_member_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: ProjectMemberCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProjectMemberResponse:
    return await _add_member_impl(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=payload.user_id,
    )


@router.delete("/{project_id}/members/{user_id}", status_code=204)
async def remove_workspace_project_member_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    await _remove_member_impl(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=user_id,
    )


@project_members_router.get("", response_model=list[ProjectMemberResponse])
async def list_project_members_endpoint(
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProjectMemberResponse]:
    workspace_id = await _project_workspace_id(session, project_id)
    return await _list_members_impl(
        session, actor=actor, workspace_id=workspace_id, project_id=project_id
    )


@project_members_router.post("", status_code=201, response_model=ProjectMemberResponse)
async def add_project_member_endpoint(
    project_id: uuid.UUID,
    payload: ProjectMemberCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProjectMemberResponse:
    workspace_id = await _project_workspace_id(session, project_id)
    return await _add_member_impl(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=payload.user_id,
    )


@project_members_router.delete("/{user_id}", status_code=204)
async def remove_project_member_endpoint(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    workspace_id = await _project_workspace_id(session, project_id)
    await _remove_member_impl(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=user_id,
    )
