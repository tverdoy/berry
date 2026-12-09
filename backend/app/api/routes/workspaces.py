"""Workspaces: список, создание, изменение и удаление."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.identity.events import WORKSPACE_CREATED, WORKSPACE_DELETED, WORKSPACE_UPDATED
from app.identity.policy import Action, ActorContext, authorize, authorize_token_scope
from app.identity.workspaces import (
    create_workspace,
    delete_workspace,
    get_workspace,
    list_workspaces_for_user,
    update_workspace,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces",
    tags=["workspaces"],
)


class WorkspaceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class WorkspaceResponse(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    role: str | None = None
    created_at: datetime


@router.get("", response_model=list[WorkspaceResponse])
async def list_my_workspaces(
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[WorkspaceResponse]:
    """Список workspaces, в которых состоит пользователь."""

    await authorize_token_scope(actor, Action.WORKSPACE_READ, resource_type="workspace")
    rows = await list_workspaces_for_user(session, user_id=actor.user_id)
    return [
        WorkspaceResponse(
            id=workspace.id,
            name=workspace.name,
            slug=workspace.slug,
            role=role.value,
            created_at=workspace.created_at,
        )
        for workspace, role in rows
    ]


@router.post("", status_code=201, response_model=WorkspaceResponse)
async def create_workspace_endpoint(
    payload: WorkspaceRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> WorkspaceResponse:
    """Создаёт workspace: создатель становится его owner (не суперадмином)."""

    await authorize_token_scope(actor, Action.WORKSPACE_CREATE, resource_type="workspace")
    workspace = await create_workspace(session, name=payload.name, created_by=actor.user_id)
    await publish(
        session,
        event_type=WORKSPACE_CREATED,
        payload={
            "entity_id": str(workspace.id),
            "name": workspace.name,
            "slug": workspace.slug,
        },
        idempotency_key=f"workspace:{workspace.id}:created",
        workspace_id=workspace.id,
        actor=actor.as_actor(),
    )
    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        slug=workspace.slug,
        role="owner",
        created_at=workspace.created_at,
    )


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> WorkspaceResponse:
    auth = await authorize(session, actor, Action.WORKSPACE_READ, workspace_id=workspace_id)
    workspace = await get_workspace(session, workspace_id)
    if workspace is None:  # pragma: no cover - членство без workspace невозможно
        raise NotFoundError("Workspace не найден")
    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        slug=workspace.slug,
        role=auth.role.value,
        created_at=workspace.created_at,
    )


@router.patch("/{workspace_id}", response_model=WorkspaceResponse)
async def update_workspace_endpoint(
    workspace_id: uuid.UUID,
    payload: WorkspaceRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> WorkspaceResponse:
    auth = await authorize(session, actor, Action.WORKSPACE_UPDATE, workspace_id=workspace_id)
    workspace = await get_workspace(session, workspace_id)
    if workspace is None:  # pragma: no cover
        raise NotFoundError("Workspace не найден")
    await update_workspace(session, workspace=workspace, name=payload.name)
    await publish(
        session,
        event_type=WORKSPACE_UPDATED,
        payload={"entity_id": str(workspace.id), "name": workspace.name},
        idempotency_key=f"workspace:{workspace.id}:updated:{uuid.uuid4()}",
        workspace_id=workspace.id,
        actor=actor.as_actor(),
    )
    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        slug=workspace.slug,
        role=auth.role.value,
        created_at=workspace.created_at,
    )


@router.delete("/{workspace_id}", status_code=204)
async def delete_workspace_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    """Удаление workspace доступно только owner."""

    await authorize(session, actor, Action.WORKSPACE_DELETE, workspace_id=workspace_id)
    workspace = await get_workspace(session, workspace_id)
    if workspace is None:  # pragma: no cover
        raise NotFoundError("Workspace не найден")
    await publish(
        session,
        event_type=WORKSPACE_DELETED,
        payload={"entity_id": str(workspace.id), "name": workspace.name},
        idempotency_key=f"workspace:{workspace.id}:deleted",
        workspace_id=workspace.id,
        actor=actor.as_actor(),
    )
    await delete_workspace(session, workspace=workspace)
