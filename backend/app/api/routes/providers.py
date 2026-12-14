"""Провайдеры моделей, их модели, назначения и проверка подключения.

Обработчики тонкие: проверка прав через policy-слой, доменная операция, публикация события,
ответ. Значение ключа провайдера не возвращается ни в одном ответе — только маска.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.assignments import (
    find_assignment,
    get_assignment,
    list_chain,
    replace_chain,
)
from app.agent.connection import check_connection
from app.agent.events import (
    MODEL_ASSIGNMENT_UPDATED,
    PROVIDER_CREATED,
    PROVIDER_DELETED,
    PROVIDER_MODEL_CREATED,
    PROVIDER_MODEL_DELETED,
    PROVIDER_MODEL_UPDATED,
    PROVIDER_UPDATED,
)
from app.agent.models import (
    SCOPE_ROLE,
    ModelAssignment,
    ModelAssignmentTarget,
    ModelProvider,
    ProviderModel,
)
from app.agent.providers import (
    UNSET,
    create_model,
    create_provider,
    delete_model,
    delete_provider,
    get_model,
    get_provider,
    list_models,
    list_providers,
    provider_api_key,
    provider_proxy_url,
    update_model,
    update_provider,
)
from app.api.deps import (
    get_actor,
    get_actor_short_lived,
    require_csrf,
    require_csrf_short_lived,
)
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, session_scope
from app.core.errors import ConflictError
from app.events.publisher import publish
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/providers",
    tags=["providers"],
)
assignments_router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/model-assignments",
    tags=["model-assignments"],
)
project_assignments_router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}/model-assignments",
    tags=["model-assignments"],
)


class ProviderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    type: str = Field(min_length=1, max_length=32)
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str = Field(min_length=1, max_length=512)
    proxy_url: str | None = Field(default=None, max_length=1024)
    enabled: bool = True
    extra_headers: dict[str, str] = Field(default_factory=dict)


class ProviderUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    type: str | None = Field(default=None, min_length=1, max_length=32)
    base_url: str | None = Field(default=None, min_length=1, max_length=512)
    api_key: str | None = Field(default=None, min_length=1, max_length=512)
    proxy_url: str | None = Field(default=None, max_length=1024)
    enabled: bool | None = None
    extra_headers: dict[str, str] | None = None


class ProviderResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    type: str
    base_url: str
    key_mask: str
    proxy_url_mask: str | None = None
    extra_headers: dict[str, str]
    enabled: bool
    created_at: datetime
    updated_at: datetime


class ModelRequest(BaseModel):
    model_id: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    context_window: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    supports_streaming: bool = True
    supports_tools: bool = False
    supports_images: bool = False
    supports_prompt_caching: bool = False
    supports_extended_thinking: bool = False
    supports_stream_options: bool = True
    supports_temperature: bool = True
    max_tokens_param: str = "max_tokens"
    input_price_per_million: Decimal | None = None
    output_price_per_million: Decimal | None = None
    cached_price_per_million: Decimal | None = None
    cache_creation_price_per_million: Decimal | None = None
    reasoning_price_per_million: Decimal | None = None
    currency: str = "USD"
    enabled: bool = True


class ModelUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    supports_streaming: bool | None = None
    supports_tools: bool | None = None
    supports_images: bool | None = None
    supports_prompt_caching: bool | None = None
    supports_extended_thinking: bool | None = None
    supports_stream_options: bool | None = None
    supports_temperature: bool | None = None
    max_tokens_param: str | None = None
    input_price_per_million: Decimal | None = None
    output_price_per_million: Decimal | None = None
    cached_price_per_million: Decimal | None = None
    cache_creation_price_per_million: Decimal | None = None
    reasoning_price_per_million: Decimal | None = None
    enabled: bool | None = None


class ModelResponse(BaseModel):
    id: uuid.UUID
    provider_id: uuid.UUID
    model_id: str
    display_name: str
    supports_streaming: bool
    supports_tools: bool
    supports_images: bool
    supports_prompt_caching: bool
    supports_extended_thinking: bool
    supports_stream_options: bool
    supports_temperature: bool
    max_tokens_param: str
    context_window: int
    max_output_tokens: int
    input_price_per_million: float | None
    output_price_per_million: float | None
    cached_price_per_million: float | None
    cache_creation_price_per_million: float | None
    reasoning_price_per_million: float | None
    currency: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


class AssignmentRequest(BaseModel):
    model_ids: list[uuid.UUID] = Field(min_length=1, max_length=5)


class AssignmentResponse(BaseModel):
    scope: str
    project_id: uuid.UUID | None
    model_ids: list[uuid.UUID]
    effective_model_ids: list[uuid.UUID]


class ConnectionCheckResponse(BaseModel):
    ok: bool
    error: str | None = None


def _provider_response(provider: ModelProvider) -> ProviderResponse:
    return ProviderResponse(
        id=provider.id,
        workspace_id=provider.workspace_id,
        name=provider.name,
        type=provider.type,
        base_url=provider.base_url,
        key_mask=provider.key_mask,
        proxy_url_mask=provider.proxy_url_mask,
        extra_headers=dict(provider.extra_headers or {}),
        enabled=provider.enabled,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


def _price(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _model_response(model: ProviderModel) -> ModelResponse:
    return ModelResponse(
        id=model.id,
        provider_id=model.provider_id,
        model_id=model.model_id,
        display_name=model.display_name,
        supports_streaming=model.supports_streaming,
        supports_tools=model.supports_tools,
        supports_images=model.supports_images,
        supports_prompt_caching=model.supports_prompt_caching,
        supports_extended_thinking=model.supports_extended_thinking,
        supports_stream_options=model.supports_stream_options,
        supports_temperature=model.supports_temperature,
        max_tokens_param=model.max_tokens_param,
        context_window=model.context_window,
        max_output_tokens=model.max_output_tokens,
        input_price_per_million=_price(model.input_price_per_million),
        output_price_per_million=_price(model.output_price_per_million),
        cached_price_per_million=_price(model.cached_price_per_million),
        cache_creation_price_per_million=_price(model.cache_creation_price_per_million),
        reasoning_price_per_million=_price(model.reasoning_price_per_million),
        currency=model.currency,
        enabled=model.enabled,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


async def _assignment_response(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> AssignmentResponse:
    own = await find_assignment(session, workspace_id=workspace_id, project_id=project_id)
    effective = await get_assignment(session, workspace_id=workspace_id, project_id=project_id)
    own_ids = [model.id for model in await list_chain(session, assignment=own)] if own else []
    effective_ids = (
        [model.id for model in await list_chain(session, assignment=effective)] if effective else []
    )
    return AssignmentResponse(
        scope="project" if project_id is not None else "workspace",
        project_id=project_id,
        model_ids=own_ids,
        effective_model_ids=effective_ids,
    )


async def _provider_used_in_role_assignment(
    session: AsyncSession, *, provider_id: uuid.UUID
) -> bool:
    """Стоит ли модель провайдера в назначении роли проекта.

    Назначение роли — отдельная область: провайдер, занятый в ней, удалить нельзя (D8).
    """

    result = await session.execute(
        select(ModelAssignmentTarget.assignment_id)
        .join(ModelAssignment, ModelAssignment.id == ModelAssignmentTarget.assignment_id)
        .join(ProviderModel, ProviderModel.id == ModelAssignmentTarget.model_id)
        .where(ModelAssignment.scope == SCOPE_ROLE, ProviderModel.provider_id == provider_id)
        .limit(1)
    )
    return result.first() is not None


async def _publish_assignment_change(
    session: AsyncSession,
    *,
    actor: ActorContext,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    assignment_id: uuid.UUID,
    previous_model_ids: list[uuid.UUID],
    new_model_ids: list[uuid.UUID],
) -> None:
    await publish(
        session,
        event_type=MODEL_ASSIGNMENT_UPDATED,
        payload={
            "entity_id": str(assignment_id),
            "scope": "project" if project_id is not None else "workspace",
            "project_id": str(project_id) if project_id is not None else None,
            "previous_model_ids": [str(model_id) for model_id in previous_model_ids],
            "new_model_ids": [str(model_id) for model_id in new_model_ids],
        },
        idempotency_key=f"model_assignment:{assignment_id}:updated:{uuid.uuid4()}",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )


@router.get("", response_model=list[ProviderResponse])
async def list_providers_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProviderResponse]:
    await authorize(session, actor, Action.PROVIDER_READ, workspace_id=workspace_id)
    providers = await list_providers(session, workspace_id=workspace_id)
    return [_provider_response(provider) for provider in providers]


@router.post("", status_code=201, response_model=ProviderResponse)
async def create_provider_endpoint(
    workspace_id: uuid.UUID,
    payload: ProviderRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProviderResponse:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await create_provider(
        session,
        workspace_id=workspace_id,
        name=payload.name,
        provider_type=payload.type,
        base_url=payload.base_url,
        api_key=payload.api_key,
        proxy_url=payload.proxy_url,
        enabled=payload.enabled,
        extra_headers=payload.extra_headers,
    )
    await publish(
        session,
        event_type=PROVIDER_CREATED,
        payload={
            "entity_id": str(provider.id),
            "name": provider.name,
            "type": provider.type,
            "base_url": provider.base_url,
            "enabled": provider.enabled,
            "has_proxy": provider.encrypted_proxy_url is not None,
        },
        idempotency_key=f"provider:{provider.id}:created",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return _provider_response(provider)


@router.get("/{provider_id}", response_model=ProviderResponse)
async def get_provider_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ProviderResponse:
    await authorize(session, actor, Action.PROVIDER_READ, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    return _provider_response(provider)


@router.patch("/{provider_id}", response_model=ProviderResponse)
async def update_provider_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    payload: ProviderUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ProviderResponse:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    changed = await update_provider(
        session,
        provider=provider,
        name=payload.name,
        provider_type=payload.type,
        base_url=payload.base_url,
        api_key=payload.api_key,
        proxy_url=payload.proxy_url if "proxy_url" in payload.model_fields_set else UNSET,
        enabled=payload.enabled,
        extra_headers=payload.extra_headers,
    )
    if changed:
        await publish(
            session,
            event_type=PROVIDER_UPDATED,
            payload={
                "entity_id": str(provider.id),
                "name": provider.name,
                "type": provider.type,
                "base_url": provider.base_url,
                "enabled": provider.enabled,
                "has_proxy": provider.encrypted_proxy_url is not None,
                "changed_fields": changed,
            },
            idempotency_key=f"provider:{provider.id}:updated:{uuid.uuid4()}",
            workspace_id=workspace_id,
            actor=actor.as_actor(),
        )
    return _provider_response(provider)


@router.delete("/{provider_id}", status_code=204)
async def delete_provider_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    # Провайдер из назначения роли не удаляется: проверка до публикации события удаления.
    if await _provider_used_in_role_assignment(session, provider_id=provider.id):
        raise ConflictError("Провайдер используется в назначении модели роли")
    await publish(
        session,
        event_type=PROVIDER_DELETED,
        payload={"entity_id": str(provider.id), "name": provider.name},
        idempotency_key=f"provider:{provider.id}:deleted",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    await delete_provider(session, provider=provider)


@router.get("/{provider_id}/models", response_model=list[ModelResponse])
async def list_models_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ModelResponse]:
    await authorize(session, actor, Action.PROVIDER_READ, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    models = await list_models(session, provider_id=provider.id)
    return [_model_response(model) for model in models]


@router.post("/{provider_id}/models", status_code=201, response_model=ModelResponse)
async def create_model_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    payload: ModelRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ModelResponse:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    model = await create_model(
        session,
        provider=provider,
        model_id=payload.model_id,
        display_name=payload.display_name,
        context_window=payload.context_window,
        max_output_tokens=payload.max_output_tokens,
        supports_streaming=payload.supports_streaming,
        supports_tools=payload.supports_tools,
        supports_images=payload.supports_images,
        supports_prompt_caching=payload.supports_prompt_caching,
        supports_extended_thinking=payload.supports_extended_thinking,
        supports_stream_options=payload.supports_stream_options,
        supports_temperature=payload.supports_temperature,
        max_tokens_param=payload.max_tokens_param,
        input_price_per_million=payload.input_price_per_million,
        output_price_per_million=payload.output_price_per_million,
        cached_price_per_million=payload.cached_price_per_million,
        cache_creation_price_per_million=payload.cache_creation_price_per_million,
        reasoning_price_per_million=payload.reasoning_price_per_million,
        currency=payload.currency,
        enabled=payload.enabled,
    )
    await publish(
        session,
        event_type=PROVIDER_MODEL_CREATED,
        payload={
            "entity_id": str(model.id),
            "provider_id": str(provider.id),
            "model_id": model.model_id,
            "display_name": model.display_name,
            "supports_streaming": model.supports_streaming,
            "supports_tools": model.supports_tools,
            "supports_images": model.supports_images,
            "supports_prompt_caching": model.supports_prompt_caching,
            "context_window": model.context_window,
            "max_output_tokens": model.max_output_tokens,
            "currency": model.currency,
            "enabled": model.enabled,
        },
        idempotency_key=f"provider_model:{model.id}:created",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return _model_response(model)


@router.patch("/{provider_id}/models/{model_pk}", response_model=ModelResponse)
async def update_model_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    model_pk: uuid.UUID,
    payload: ModelUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ModelResponse:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    model = await get_model(session, provider=provider, model_pk=model_pk)
    changed = await update_model(
        session,
        model=model,
        display_name=payload.display_name,
        context_window=payload.context_window,
        max_output_tokens=payload.max_output_tokens,
        supports_streaming=payload.supports_streaming,
        supports_tools=payload.supports_tools,
        supports_images=payload.supports_images,
        supports_prompt_caching=payload.supports_prompt_caching,
        supports_extended_thinking=payload.supports_extended_thinking,
        supports_stream_options=payload.supports_stream_options,
        supports_temperature=payload.supports_temperature,
        max_tokens_param=payload.max_tokens_param,
        input_price_per_million=payload.input_price_per_million,
        output_price_per_million=payload.output_price_per_million,
        cached_price_per_million=payload.cached_price_per_million,
        cache_creation_price_per_million=payload.cache_creation_price_per_million,
        reasoning_price_per_million=payload.reasoning_price_per_million,
        enabled=payload.enabled,
    )
    if changed:
        await publish(
            session,
            event_type=PROVIDER_MODEL_UPDATED,
            payload={
                "entity_id": str(model.id),
                "provider_id": str(provider.id),
                "model_id": model.model_id,
                "enabled": model.enabled,
                "changed_fields": changed,
            },
            idempotency_key=f"provider_model:{model.id}:updated:{uuid.uuid4()}",
            workspace_id=workspace_id,
            actor=actor.as_actor(),
        )
    return _model_response(model)


@router.delete("/{provider_id}/models/{model_pk}", status_code=204)
async def delete_model_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    model_pk: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
    model = await get_model(session, provider=provider, model_pk=model_pk)
    await publish(
        session,
        event_type=PROVIDER_MODEL_DELETED,
        payload={
            "entity_id": str(model.id),
            "provider_id": str(provider.id),
            "model_id": model.model_id,
        },
        idempotency_key=f"provider_model:{model.id}:deleted",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    await delete_model(session, model=model)


@router.post("/{provider_id}/check", response_model=ConnectionCheckResponse)
async def check_connection_endpoint(
    workspace_id: uuid.UUID,
    provider_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_short_lived),
    _: None = Depends(require_csrf_short_lived),
) -> ConnectionCheckResponse:
    """Проверка подключения вне транзакции БД: внешний HTTP-запрос не держит слот пула (D11)."""

    async with session_scope() as session:
        await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
        provider = await get_provider(session, workspace_id=workspace_id, provider_id=provider_id)
        provider_type = provider.type
        base_url = provider.base_url
        api_key = provider_api_key(provider)
        proxy_url = provider_proxy_url(provider)
        extra_headers = dict(provider.extra_headers or {})
    result = await check_connection(
        provider_type=provider_type,
        base_url=base_url,
        api_key=api_key,
        proxy_url=proxy_url,
        extra_headers=extra_headers,
    )
    return ConnectionCheckResponse(ok=result.ok, error=result.error)


@assignments_router.get("", response_model=AssignmentResponse)
async def get_workspace_assignment_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> AssignmentResponse:
    await authorize(session, actor, Action.PROVIDER_READ, workspace_id=workspace_id)
    return await _assignment_response(session, workspace_id=workspace_id, project_id=None)


@assignments_router.put("", response_model=AssignmentResponse)
async def set_workspace_assignment_endpoint(
    workspace_id: uuid.UUID,
    payload: AssignmentRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> AssignmentResponse:
    await authorize(session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id)
    change = await replace_chain(
        session,
        workspace_id=workspace_id,
        project_id=None,
        model_ids=payload.model_ids,
    )
    await _publish_assignment_change(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=None,
        assignment_id=change.assignment.id,
        previous_model_ids=change.previous_model_ids,
        new_model_ids=change.new_model_ids,
    )
    return await _assignment_response(session, workspace_id=workspace_id, project_id=None)


@project_assignments_router.get("", response_model=AssignmentResponse)
async def get_project_assignment_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> AssignmentResponse:
    await authorize(
        session, actor, Action.PROVIDER_READ, workspace_id=workspace_id, project_id=project_id
    )
    return await _assignment_response(session, workspace_id=workspace_id, project_id=project_id)


@project_assignments_router.put("", response_model=AssignmentResponse)
async def set_project_assignment_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: AssignmentRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> AssignmentResponse:
    await authorize(
        session, actor, Action.PROVIDER_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    change = await replace_chain(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=payload.model_ids,
    )
    await _publish_assignment_change(
        session,
        actor=actor,
        workspace_id=workspace_id,
        project_id=project_id,
        assignment_id=change.assignment.id,
        previous_model_ids=change.previous_model_ids,
        new_model_ids=change.new_model_ids,
    )
    return await _assignment_response(session, workspace_id=workspace_id, project_id=project_id)
