"""Каталог профилей агентов, навыки проекта и назначение моделей на роль (v2, D1).

Маршруты чтения каталога профилей и эффективных назначений моделей открыты всем ролям
проекта с правом `role.read`. CRUD профилей и навыков требует `role.manage` (`owner`/`admin`),
а изменение цепочки моделей роли — `provider.manage` с публикацией `model.assignment_updated`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.assignments import (
    find_assignment,
    get_assignment,
    list_chain,
    list_chain_with_providers,
    replace_chain,
)
from app.agent.events import MODEL_ASSIGNMENT_UPDATED
from app.agent.models import MAX_CHAIN_LENGTH, SCOPE_ROLE
from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize
from app.office.models import ProjectSkill
from app.office.profiles import (
    ResolvedProfile,
    create_profile,
    create_skill,
    delete_project_profile,
    delete_skill,
    list_project_profiles,
    list_project_skills,
    resolve_profile,
    update_skill,
    upsert_project_profile,
)
from app.office.roles import role_alias_candidates

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/roles",
    tags=["office"],
)

skills_router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/projects/{project_id}/skills",
    tags=["office"],
)


class ModelSummaryItem(BaseModel):
    """Человекочитаемое представление модели в цепочке профиля (без сырых UUID в UI)."""

    id: uuid.UUID
    model_id: str
    display_name: str
    provider_name: str
    enabled: bool


class RoleAssignmentRequest(BaseModel):
    model_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_CHAIN_LENGTH)


class RoleAssignmentResponse(BaseModel):
    """Назначение роли: своя цепочка роли и эффективная цепочка хода."""

    scope: str
    role_key: str
    project_id: uuid.UUID
    model_ids: list[uuid.UUID]
    effective_model_ids: list[uuid.UUID]
    effective_models: list[ModelSummaryItem] = Field(default_factory=list)
    effective_scope: str | None


class RoleCatalogItem(BaseModel):
    """Профиль агента в каталоге проекта: контракт, группы тулзов, навыки и модели."""

    id: uuid.UUID | None = None
    role_key: str
    name: str
    purpose: str
    instructions: str
    tool_groups: list[str] = Field(default_factory=list)
    tool_names: list[str]
    allow_mcp: bool
    handoff_targets: list[str] = Field(default_factory=list)
    can_request_acceptance: bool
    skill_ids: list[str] = Field(default_factory=list)
    environment_profile: str | None = None
    is_builtin: bool = True
    enabled: bool = True
    scope: str = "builtin"
    effective_model_ids: list[uuid.UUID]
    effective_models: list[ModelSummaryItem] = Field(default_factory=list)
    effective_scope: str | None


class ProfileCreateRequest(BaseModel):
    role_key: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    purpose: str = ""
    instructions: str = ""
    tool_groups: list[str] = Field(default_factory=list)
    tool_names: list[str] = Field(default_factory=list)
    allow_mcp: bool = False
    can_request_acceptance: bool = False
    skill_ids: list[str] = Field(default_factory=list)
    environment_profile: str | None = None
    enabled: bool = True


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    purpose: str | None = None
    instructions: str | None = None
    tool_groups: list[str] | None = None
    tool_names: list[str] | None = None
    allow_mcp: bool | None = None
    can_request_acceptance: bool | None = None
    skill_ids: list[str] | None = None
    environment_profile: str | None = None
    enabled: bool | None = None


class SkillItem(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID | None
    slug: str
    name: str
    description: str
    content: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


class SkillCreateRequest(BaseModel):
    slug: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    content: str = Field(min_length=1)
    enabled: bool = True


class SkillUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    content: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    workspace_id = await session.scalar(
        select(Project.workspace_id).where(Project.id == project_id)
    )
    if workspace_id is None:
        raise NotFoundError("Проект не найден")
    return workspace_id


async def _require_profile(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID, role_key: str
) -> ResolvedProfile:
    profile = await resolve_profile(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
    if profile is None:
        raise NotFoundError("Роль не найдена")
    return profile


async def _role_assignment_response(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID, role_key: str
) -> RoleAssignmentResponse:
    own = await find_assignment(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
    effective = await get_assignment(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=role_key,
        fallback_role_keys=role_alias_candidates(role_key),
    )
    own_ids = [model.id for model in await list_chain(session, assignment=own)] if own else []
    resolved = (
        await list_chain_with_providers(session, assignment=effective)
        if effective is not None
        else []
    )
    return RoleAssignmentResponse(
        scope=SCOPE_ROLE,
        role_key=role_key,
        project_id=project_id,
        model_ids=own_ids,
        effective_model_ids=[item.model.id for item in resolved],
        effective_models=[
            ModelSummaryItem(
                id=item.model.id,
                model_id=item.model.model_id,
                display_name=item.model.display_name,
                provider_name=item.provider.name,
                enabled=bool(item.model.enabled and item.provider.enabled),
            )
            for item in resolved
        ],
        effective_scope=effective.scope if effective is not None else None,
    )


async def _catalog_item(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    profile: ResolvedProfile,
    chains: dict[uuid.UUID, list[ModelSummaryItem]],
) -> RoleCatalogItem:
    assignment = await get_assignment(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=profile.role_key,
        fallback_role_keys=role_alias_candidates(profile.role_key),
    )
    if assignment is None:
        models: list[ModelSummaryItem] = []
        effective_scope: str | None = None
    else:
        if assignment.id not in chains:
            resolved = await list_chain_with_providers(session, assignment=assignment)
            chains[assignment.id] = [
                ModelSummaryItem(
                    id=item.model.id,
                    model_id=item.model.model_id,
                    display_name=item.model.display_name,
                    provider_name=item.provider.name,
                    enabled=bool(item.model.enabled and item.provider.enabled),
                )
                for item in resolved
            ]
        models = chains[assignment.id]
        effective_scope = assignment.scope
    return RoleCatalogItem(
        id=profile.id,
        role_key=profile.role_key,
        name=profile.name,
        purpose=profile.purpose,
        instructions=profile.instructions,
        tool_groups=list(profile.tool_groups),
        tool_names=sorted(profile.tool_names),
        allow_mcp=profile.allow_mcp,
        handoff_targets=[],
        can_request_acceptance=profile.can_request_acceptance,
        skill_ids=list(profile.skill_ids),
        environment_profile=profile.environment_profile,
        is_builtin=profile.is_builtin,
        enabled=profile.enabled,
        scope=profile.scope,
        effective_model_ids=[item.id for item in models],
        effective_models=models,
        effective_scope=effective_scope,
    )


@router.get("", response_model=list[RoleCatalogItem])
async def list_project_roles_endpoint(
    project_id: uuid.UUID,
    include_disabled: bool = False,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[RoleCatalogItem]:
    """Каталог профилей агентов проекта с эффективной цепочкой моделей."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_READ, workspace_id=workspace_id, project_id=project_id
    )
    profiles = await list_project_profiles(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        include_disabled=include_disabled,
    )
    chains: dict[uuid.UUID, list[ModelSummaryItem]] = {}
    return [
        await _catalog_item(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            profile=profile,
            chains=chains,
        )
        for profile in profiles
    ]


@router.post("", status_code=201, response_model=RoleCatalogItem)
async def create_project_role_endpoint(
    project_id: uuid.UUID,
    payload: ProfileCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RoleCatalogItem:
    """Создаёт пользовательский профиль агента в проекте (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    row = await create_profile(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=payload.role_key,
        name=payload.name,
        purpose=payload.purpose,
        instructions=payload.instructions,
        tool_groups=payload.tool_groups,
        tool_names=payload.tool_names,
        allow_mcp=payload.allow_mcp,
        can_request_acceptance=payload.can_request_acceptance,
        skill_ids=payload.skill_ids,
        environment_profile=payload.environment_profile,
        enabled=payload.enabled,
    )
    profile = await _require_profile(
        session, workspace_id=workspace_id, project_id=project_id, role_key=row.role_key
    )
    return await _catalog_item(
        session, workspace_id=workspace_id, project_id=project_id, profile=profile, chains={}
    )


@router.put("/{role_key}", response_model=RoleCatalogItem)
async def update_project_role_endpoint(
    project_id: uuid.UUID,
    role_key: str,
    payload: ProfileUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> RoleCatalogItem:
    """Обновляет или переопределяет профиль агента на уровне проекта (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    row = await upsert_project_profile(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=role_key,
        name=payload.name,
        purpose=payload.purpose,
        instructions=payload.instructions,
        tool_groups=payload.tool_groups,
        tool_names=payload.tool_names,
        allow_mcp=payload.allow_mcp,
        can_request_acceptance=payload.can_request_acceptance,
        skill_ids=payload.skill_ids,
        environment_profile=payload.environment_profile,
        enabled=payload.enabled,
    )
    profiles = await list_project_profiles(
        session, workspace_id=workspace_id, project_id=project_id, include_disabled=True
    )
    resolved = next((p for p in profiles if p.role_key == row.role_key), None)
    if resolved is None:  # pragma: no cover
        raise NotFoundError("Роль не найдена")
    return await _catalog_item(
        session, workspace_id=workspace_id, project_id=project_id, profile=resolved, chains={}
    )


@router.delete("/{role_key}", status_code=204)
async def delete_project_role_endpoint(
    project_id: uuid.UUID,
    role_key: str,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> Response:
    """Удаляет пользовательский профиль или проектное переопределение встроенного."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    await delete_project_profile(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
    return Response(status_code=204)


@router.get("/{role_key}/assignment", response_model=RoleAssignmentResponse)
async def get_role_assignment_endpoint(
    project_id: uuid.UUID,
    role_key: str,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> RoleAssignmentResponse:
    """Эффективное назначение модели на роль: доступно всем ролям с правом `role.read` (v2)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_READ, workspace_id=workspace_id, project_id=project_id
    )
    await _require_profile(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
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
    await _require_profile(
        session, workspace_id=workspace_id, project_id=project_id, role_key=role_key
    )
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


def _skill_item(skill: ProjectSkill) -> SkillItem:
    return SkillItem(
        id=skill.id,
        workspace_id=skill.workspace_id,
        project_id=skill.project_id,
        slug=skill.slug,
        name=skill.name,
        description=skill.description,
        content=skill.content,
        enabled=bool(skill.enabled),
        created_at=skill.created_at,
        updated_at=skill.updated_at,
    )


@skills_router.get("", response_model=list[SkillItem])
async def list_project_skills_endpoint(
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[SkillItem]:
    """Переиспользуемые навыки проекта и workspace."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_READ, workspace_id=workspace_id, project_id=project_id
    )
    skills = await list_project_skills(session, workspace_id=workspace_id, project_id=project_id)
    return [_skill_item(skill) for skill in skills]


@skills_router.post("", status_code=201, response_model=SkillItem)
async def create_project_skill_endpoint(
    project_id: uuid.UUID,
    payload: SkillCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SkillItem:
    """Создаёт навык в проекте (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    skill = await create_skill(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        slug=payload.slug,
        name=payload.name,
        description=payload.description,
        content=payload.content,
        enabled=payload.enabled,
    )
    return _skill_item(skill)


@skills_router.put("/{skill_id}", response_model=SkillItem)
async def update_project_skill_endpoint(
    project_id: uuid.UUID,
    skill_id: uuid.UUID,
    payload: SkillUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SkillItem:
    """Обновляет навык проекта (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    skill = await update_skill(
        session,
        workspace_id=workspace_id,
        skill_id=skill_id,
        name=payload.name,
        description=payload.description,
        content=payload.content,
        enabled=payload.enabled,
    )
    return _skill_item(skill)


@skills_router.delete("/{skill_id}", status_code=204)
async def delete_project_skill_endpoint(
    project_id: uuid.UUID,
    skill_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> Response:
    """Удаляет навык проекта (`owner`/`admin`)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.ROLE_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    await delete_skill(session, workspace_id=workspace_id, skill_id=skill_id)
    return Response(status_code=204)
