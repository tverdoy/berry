"""Назначение модели на роль проекта: маршруты ролей офиса.

Маршруты `GET` и `PUT /projects/{project_id}/roles/{role_key}/assignment` задают и читают
цепочку моделей роли проекта. Изменение требует права `provider.manage` и публикует событие
`model.assignment_updated` с областью `role` (D8, D13).

Каталог ролей (`GET /projects/{project_id}/roles`) появится вместе с задачей 7.3 change
`office-core`: до тех пор модуль содержит только маршруты назначения.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.assignments import find_assignment, get_assignment, list_chain, replace_chain
from app.agent.events import MODEL_ASSIGNMENT_UPDATED
from app.agent.models import MAX_CHAIN_LENGTH, SCOPE_ROLE
from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.roles import role_exists

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/roles",
    tags=["office"],
)


class RoleAssignmentRequest(BaseModel):
    model_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_CHAIN_LENGTH)


class RoleAssignmentResponse(BaseModel):
    """Назначение роли: своя цепочка роли и эффективная цепочка хода."""

    scope: str
    role_key: str
    project_id: uuid.UUID
    model_ids: list[uuid.UUID]
    effective_model_ids: list[uuid.UUID]
    effective_scope: str | None


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: идентификатор нужен policy-слою для проверки прав.

    Проверку прав делает policy-слой: обработчик только находит workspace проекта.
    """

    workspace_id = await session.scalar(
        select(Project.workspace_id).where(Project.id == project_id)
    )
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    return workspace_id


def _require_role(role_key: str) -> None:
    """Роль из каталога офиса: неизвестная роль — 404."""

    if not role_exists(role_key):
        raise NotFoundError("Роль не найдена")


async def _role_assignment_response(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID, role_key: str
) -> RoleAssignmentResponse:
    """Своя цепочка роли и эффективная цепочка: роль, затем проект, затем workspace."""

    own = await find_assignment(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
    effective = await get_assignment(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
    own_ids = [model.id for model in await list_chain(session, assignment=own)] if own else []
    effective_ids = (
        [model.id for model in await list_chain(session, assignment=effective)] if effective else []
    )
    return RoleAssignmentResponse(
        scope=SCOPE_ROLE,
        role_key=role_key,
        project_id=project_id,
        model_ids=own_ids,
        effective_model_ids=effective_ids,
        effective_scope=effective.scope if effective is not None else None,
    )


@router.get("/{role_key}/assignment", response_model=RoleAssignmentResponse)
async def get_role_assignment_endpoint(
    project_id: uuid.UUID,
    role_key: str,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> RoleAssignmentResponse:
    """Назначение роли: своя цепочка и эффективная цепочка хода роли."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    _require_role(role_key)
    return await _role_assignment_response(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )


@router.put("/{role_key}/assignment", response_model=RoleAssignmentResponse)
async def set_role_assignment_endpoint(
    project_id: uuid.UUID,
    role_key: str,
    payload: RoleAssignmentRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RoleAssignmentResponse:
    """Задаёт цепочку моделей роли проекта и публикует событие назначения."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    _require_role(role_key)
    change = await replace_chain(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=payload.model_ids,
        role_key=role_key,
    )
    await publish(
        session,
        event_type=MODEL_ASSIGNMENT_UPDATED,
        payload={
            "entity_id": str(change.assignment.id),
            "scope": SCOPE_ROLE,
            "project_id": str(project_id),
            # Ключ роли — идентификатор: он попадает в событие аудита назначения (D8).
            "role_key": role_key,
            "previous_model_ids": [str(model_id) for model_id in change.previous_model_ids],
            "new_model_ids": [str(model_id) for model_id in change.new_model_ids],
        },
        idempotency_key=f"model_assignment:{change.assignment.id}:updated:{uuid.uuid4()}",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return await _role_assignment_response(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
