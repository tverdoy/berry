"""Маршрут реестра поверхностей проекта: `GET /projects/{project_id}/surfaces` (D11).

Реестр — единственный список поверхностей для backend и frontend: тулз `open_surface`
проверяет по нему вид и параметры поверхности, а клиентский роутер строит deep-link по
тем же ключам и маршрутам.

Право на чтение — `surface.read` с областью токена `surfaces:read`: область относится
только к реестру, право на поток поверхностей остаётся прежним — `events.read` (D14).
Чужой проект недоступен и не раскрывается: 404.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.surfaces import SURFACE_DEFINITIONS

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/surfaces",
    tags=["office"],
)


class SurfaceDescriptor(BaseModel):
    """Описание поверхности в ответе реестра (D11).

    Набор полей совпадает с клиентским `SurfaceDescriptor`: ключ, область, маршрут,
    право на чтение и параметры.
    """

    key: str
    scope: str
    route: str
    read_permission: str
    params: list[str]


@router.get("", response_model=list[SurfaceDescriptor])
async def list_project_surfaces(
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[SurfaceDescriptor]:
    """Реестр поверхностей проекта: ключ, область, маршрут, право и параметры."""

    workspace_id = (
        await session.execute(select(Project.workspace_id).where(Project.id == project_id))
    ).scalar_one_or_none()
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    await authorize(
        session,
        actor,
        Action.SURFACE_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    return [
        SurfaceDescriptor(
            key=definition.key,
            scope=definition.scope,
            route=definition.route,
            read_permission=definition.read_permission,
            params=list(definition.params),
        )
        for definition in SURFACE_DEFINITIONS
    ]
