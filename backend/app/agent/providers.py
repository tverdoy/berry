"""Сервис реестра провайдеров моделей: CRUD, шифрование ключа и маска.

Ключ провайдера шифруется отдельным ключом данных, привязанным к провайдеру через AAD,
и никогда не возвращается наружу: API отдаёт только маску (D8). Открытое значение
появляется лишь на время вызова модели — см. `provider_api_key`.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    CURRENCY_USD,
    PROVIDER_TYPES,
    ModelAssignmentTarget,
    ModelProvider,
    ProviderModel,
)
from app.agent.urls import (
    mask_proxy_url,
    validate_provider_base_url,
    validate_provider_proxy_url,
)
from app.core.crypto import build_secret_aad, decrypt_secret, encrypt_secret, mask_secret
from app.core.errors import ConflictError, NotFoundError, ValidationError


def provider_aad(provider_id: uuid.UUID) -> str:
    """Legacy v1 AAD ключа провайдера."""

    return f"model_provider:{provider_id}"


def provider_v2_aad(*, workspace_id: uuid.UUID, provider_id: uuid.UUID) -> str:
    """Структурированный v2 AAD ключа провайдера с привязкой к workspace."""

    return build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider",
        entity_id=provider_id,
    )


class _UnsetType:
    """Сентинел неуказанного поля при частичном обновлении провайдера."""


UNSET = _UnsetType()


def provider_proxy_v2_aad(*, workspace_id: uuid.UUID, provider_id: uuid.UUID) -> str:
    """Структурированный v2 AAD для URL прокси провайдера (отдельный от AAD ключа)."""

    return build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider_proxy",
        entity_id=provider_id,
    )


def provider_api_key(provider: ModelProvider) -> str:
    """Расшифровывает ключ провайдера на время вызова модели (v2 и обратная совместимость v1)."""

    return decrypt_secret(
        provider.encrypted_key,
        aad=provider_v2_aad(workspace_id=provider.workspace_id, provider_id=provider.id),
        legacy_v1_aad=provider_aad(provider.id),
    )


def provider_proxy_url(provider: ModelProvider) -> str | None:
    """Расшифровывает опциональный URL прокси провайдера на время сетевого вызова."""

    if not provider.encrypted_proxy_url:
        return None
    return decrypt_secret(
        provider.encrypted_proxy_url,
        aad=provider_proxy_v2_aad(workspace_id=provider.workspace_id, provider_id=provider.id),
    )


_MAX_TOKENS_PARAMS = ("max_tokens", "max_completion_tokens")
_FORBIDDEN_EXTRA_HEADERS = frozenset(
    {"authorization", "x-api-key", "host", "content-length", "transfer-encoding"}
)


def _validate_provider_type(provider_type: str) -> str:
    if provider_type not in PROVIDER_TYPES:
        raise ValidationError(
            f"Неподдерживаемый тип провайдера: {provider_type}. "
            f"Доступны: {', '.join(PROVIDER_TYPES)}"
        )
    return provider_type


def _validate_extra_headers(extra_headers: dict[str, str] | None) -> dict[str, str]:
    if not extra_headers:
        return {}
    cleaned: dict[str, str] = {}
    for raw_key, raw_value in extra_headers.items():
        key = str(raw_key).strip()
        value = str(raw_value).strip()
        if not key or any(ch in key for ch in ("\r", "\n", ":", " ", "\t")):
            raise ValidationError(f"Недопустимое имя HTTP-заголовка: {key!r}")
        if any(ch in value for ch in ("\r", "\n")):
            raise ValidationError(f"Недопустимое значение HTTP-заголовка {key!r}")
        if key.lower() in _FORBIDDEN_EXTRA_HEADERS:
            raise ValidationError(f"Заголовок {key!r} нельзя переопределять в extra_headers")
        cleaned[key] = value
    return cleaned


def _validate_max_tokens_param(param: str) -> str:
    if param not in _MAX_TOKENS_PARAMS:
        raise ValidationError(
            f"Недопустимый параметр max_tokens_param: {param}. "
            f"Доступны: {', '.join(_MAX_TOKENS_PARAMS)}"
        )
    return param


async def create_provider(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    name: str,
    provider_type: str,
    base_url: str,
    api_key: str,
    proxy_url: str | None = None,
    enabled: bool = True,
    extra_headers: dict[str, str] | None = None,
) -> ModelProvider:
    """Создаёт провайдера: ключ и опциональный прокси сохраняются только в зашифрованном виде."""

    _validate_provider_type(provider_type)
    if not api_key:
        raise ValidationError("API-ключ провайдера обязателен")
    headers = _validate_extra_headers(extra_headers)
    url = await validate_provider_base_url(base_url)
    provider_id = uuid.uuid4()
    encrypted_proxy_url: str | None = None
    proxy_url_mask: str | None = None
    if proxy_url is not None and proxy_url.strip():
        normalized_proxy = await validate_provider_proxy_url(proxy_url)
        encrypted_proxy_url = encrypt_secret(
            normalized_proxy,
            aad=provider_proxy_v2_aad(workspace_id=workspace_id, provider_id=provider_id),
        )
        proxy_url_mask = mask_proxy_url(normalized_proxy)
    provider = ModelProvider(
        id=provider_id,
        workspace_id=workspace_id,
        name=name,
        type=provider_type,
        base_url=url,
        encrypted_key=encrypt_secret(
            api_key,
            aad=provider_v2_aad(workspace_id=workspace_id, provider_id=provider_id),
        ),
        key_mask=mask_secret(api_key),
        encrypted_proxy_url=encrypted_proxy_url,
        proxy_url_mask=proxy_url_mask,
        extra_headers=headers,
        enabled=enabled,
    )
    try:
        # Savepoint: конфликт уникальности откатывает только эту вставку.
        async with session.begin_nested():
            session.add(provider)
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Провайдер с таким названием уже есть в workspace") from exc
    return provider


async def update_provider(
    session: AsyncSession,
    *,
    provider: ModelProvider,
    name: str | None = None,
    provider_type: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    proxy_url: str | _UnsetType | None = UNSET,
    enabled: bool | None = None,
    extra_headers: dict[str, str] | None = None,
) -> list[str]:
    """Меняет провайдера и возвращает перечень изменённых полей (без значений)."""

    changed: list[str] = []
    if name is not None and name != provider.name:
        provider.name = name
        changed.append("name")
    if provider_type is not None and provider_type != provider.type:
        provider.type = _validate_provider_type(provider_type)
        changed.append("type")
    if base_url is not None and base_url != provider.base_url:
        provider.base_url = await validate_provider_base_url(base_url)
        changed.append("base_url")
    if api_key is not None:
        if not api_key:
            raise ValidationError("API-ключ провайдера не может быть пустым")
        provider.encrypted_key = encrypt_secret(
            api_key,
            aad=provider_v2_aad(workspace_id=provider.workspace_id, provider_id=provider.id),
        )
        provider.key_mask = mask_secret(api_key)
        # В событие попадает только имя поля: значение ключа не публикуется.
        changed.append("api_key")
    if not isinstance(proxy_url, _UnsetType):
        if proxy_url is None or not proxy_url.strip():
            if provider.encrypted_proxy_url is not None or provider.proxy_url_mask is not None:
                provider.encrypted_proxy_url = None
                provider.proxy_url_mask = None
                changed.append("proxy_url")
        else:
            normalized_proxy = await validate_provider_proxy_url(proxy_url)
            current_proxy = provider_proxy_url(provider)
            if normalized_proxy != current_proxy:
                provider.encrypted_proxy_url = encrypt_secret(
                    normalized_proxy,
                    aad=provider_proxy_v2_aad(
                        workspace_id=provider.workspace_id, provider_id=provider.id
                    ),
                )
                provider.proxy_url_mask = mask_proxy_url(normalized_proxy)
                changed.append("proxy_url")
    if enabled is not None and enabled != provider.enabled:
        provider.enabled = enabled
        changed.append("enabled")
    if extra_headers is not None:
        validated_headers = _validate_extra_headers(extra_headers)
        if validated_headers != dict(provider.extra_headers or {}):
            provider.extra_headers = validated_headers
            changed.append("extra_headers")
    if changed:
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            raise ConflictError("Провайдер с таким названием уже есть в workspace") from exc
        # updated_at считается на стороне БД: без refresh чтение атрибута делает ленивый запрос.
        await session.refresh(provider)
    return changed


async def delete_provider(session: AsyncSession, *, provider: ModelProvider) -> None:
    """Удаляет провайдера и его модели, если ни одна модель не используется в назначении."""

    used = await session.execute(
        select(ModelAssignmentTarget.assignment_id)
        .join(ProviderModel, ProviderModel.id == ModelAssignmentTarget.model_id)
        .where(ProviderModel.provider_id == provider.id)
        .limit(1)
    )
    if used.first() is not None:
        raise ConflictError("Провайдер используется в назначении моделей")
    await session.delete(provider)
    await session.flush()


async def get_provider(
    session: AsyncSession, *, workspace_id: uuid.UUID, provider_id: uuid.UUID
) -> ModelProvider:
    """Провайдер workspace; чужой workspace не раскрывается."""

    provider = await session.get(ModelProvider, provider_id)
    if provider is None or provider.workspace_id != workspace_id:
        raise NotFoundError("Провайдер не найден")
    return provider


async def list_providers(session: AsyncSession, *, workspace_id: uuid.UUID) -> list[ModelProvider]:
    result = await session.execute(
        select(ModelProvider)
        .where(ModelProvider.workspace_id == workspace_id)
        .order_by(ModelProvider.name)
    )
    return list(result.scalars().all())


def _validate_model_limits(*, context_window: int, max_output_tokens: int) -> None:
    if context_window <= 0:
        raise ValidationError("Окно контекста модели должно быть больше нуля")
    if max_output_tokens <= 0:
        raise ValidationError("Лимит выходных токенов должен быть больше нуля")


def _validate_prices(
    *,
    input_price: Decimal | None,
    output_price: Decimal | None,
    cached_price: Decimal | None,
    cache_creation_price: Decimal | None = None,
    reasoning_price: Decimal | None = None,
    currency: str,
) -> None:
    if currency != CURRENCY_USD:
        raise ValidationError(f"Поддерживается только валюта {CURRENCY_USD}")
    for price in (input_price, output_price, cached_price, cache_creation_price, reasoning_price):
        if price is not None and price < 0:
            raise ValidationError("Цена токенов не может быть отрицательной")


async def create_model(
    session: AsyncSession,
    *,
    provider: ModelProvider,
    model_id: str,
    display_name: str,
    context_window: int,
    max_output_tokens: int,
    supports_streaming: bool = True,
    supports_tools: bool = False,
    supports_images: bool = False,
    supports_prompt_caching: bool = False,
    supports_extended_thinking: bool = False,
    supports_stream_options: bool = True,
    supports_temperature: bool = True,
    max_tokens_param: str = "max_tokens",
    input_price_per_million: Decimal | None = None,
    output_price_per_million: Decimal | None = None,
    cached_price_per_million: Decimal | None = None,
    cache_creation_price_per_million: Decimal | None = None,
    reasoning_price_per_million: Decimal | None = None,
    currency: str = CURRENCY_USD,
    enabled: bool = True,
) -> ProviderModel:
    """Добавляет модель к провайдеру."""

    _validate_model_limits(context_window=context_window, max_output_tokens=max_output_tokens)
    validated_max_tokens_param = _validate_max_tokens_param(max_tokens_param)
    _validate_prices(
        input_price=input_price_per_million,
        output_price=output_price_per_million,
        cached_price=cached_price_per_million,
        cache_creation_price=cache_creation_price_per_million,
        reasoning_price=reasoning_price_per_million,
        currency=currency,
    )
    model = ProviderModel(
        provider_id=provider.id,
        model_id=model_id,
        display_name=display_name,
        supports_streaming=supports_streaming,
        supports_tools=supports_tools,
        supports_images=supports_images,
        supports_prompt_caching=supports_prompt_caching,
        supports_extended_thinking=supports_extended_thinking,
        supports_stream_options=supports_stream_options,
        supports_temperature=supports_temperature,
        max_tokens_param=validated_max_tokens_param,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_price_per_million=input_price_per_million,
        output_price_per_million=output_price_per_million,
        cached_price_per_million=cached_price_per_million,
        cache_creation_price_per_million=cache_creation_price_per_million,
        reasoning_price_per_million=reasoning_price_per_million,
        currency=currency,
        enabled=enabled,
    )
    try:
        async with session.begin_nested():
            session.add(model)
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Модель с таким идентификатором уже есть у провайдера") from exc
    return model


async def update_model(
    session: AsyncSession,
    *,
    model: ProviderModel,
    display_name: str | None = None,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
    supports_streaming: bool | None = None,
    supports_tools: bool | None = None,
    supports_images: bool | None = None,
    supports_prompt_caching: bool | None = None,
    supports_extended_thinking: bool | None = None,
    supports_stream_options: bool | None = None,
    supports_temperature: bool | None = None,
    max_tokens_param: str | None = None,
    input_price_per_million: Decimal | None = None,
    output_price_per_million: Decimal | None = None,
    cached_price_per_million: Decimal | None = None,
    cache_creation_price_per_million: Decimal | None = None,
    reasoning_price_per_million: Decimal | None = None,
    enabled: bool | None = None,
) -> list[str]:
    """Меняет параметры модели и возвращает перечень изменённых полей."""

    changed: list[str] = []
    _validate_model_limits(
        context_window=context_window if context_window is not None else model.context_window,
        max_output_tokens=(
            max_output_tokens if max_output_tokens is not None else model.max_output_tokens
        ),
    )
    if max_tokens_param is not None:
        max_tokens_param = _validate_max_tokens_param(max_tokens_param)
    _validate_prices(
        input_price=(
            input_price_per_million
            if input_price_per_million is not None
            else model.input_price_per_million
        ),
        output_price=(
            output_price_per_million
            if output_price_per_million is not None
            else model.output_price_per_million
        ),
        cached_price=(
            cached_price_per_million
            if cached_price_per_million is not None
            else model.cached_price_per_million
        ),
        cache_creation_price=(
            cache_creation_price_per_million
            if cache_creation_price_per_million is not None
            else model.cache_creation_price_per_million
        ),
        reasoning_price=(
            reasoning_price_per_million
            if reasoning_price_per_million is not None
            else model.reasoning_price_per_million
        ),
        currency=model.currency,
    )

    scalars: list[tuple[str, object, object]] = [
        ("display_name", display_name, model.display_name),
        ("context_window", context_window, model.context_window),
        ("max_output_tokens", max_output_tokens, model.max_output_tokens),
        ("supports_streaming", supports_streaming, model.supports_streaming),
        ("supports_tools", supports_tools, model.supports_tools),
        ("supports_images", supports_images, model.supports_images),
        ("supports_prompt_caching", supports_prompt_caching, model.supports_prompt_caching),
        (
            "supports_extended_thinking",
            supports_extended_thinking,
            model.supports_extended_thinking,
        ),
        ("supports_stream_options", supports_stream_options, model.supports_stream_options),
        ("supports_temperature", supports_temperature, model.supports_temperature),
        ("max_tokens_param", max_tokens_param, model.max_tokens_param),
        ("input_price_per_million", input_price_per_million, model.input_price_per_million),
        ("output_price_per_million", output_price_per_million, model.output_price_per_million),
        ("cached_price_per_million", cached_price_per_million, model.cached_price_per_million),
        (
            "cache_creation_price_per_million",
            cache_creation_price_per_million,
            model.cache_creation_price_per_million,
        ),
        (
            "reasoning_price_per_million",
            reasoning_price_per_million,
            model.reasoning_price_per_million,
        ),
        ("enabled", enabled, model.enabled),
    ]
    for field, new_value, current_value in scalars:
        if new_value is not None and new_value != current_value:
            setattr(model, field, new_value)
            changed.append(field)
    if changed:
        await session.flush()
        # updated_at считается на стороне БД: без refresh чтение атрибута делает ленивый запрос.
        await session.refresh(model)
    return changed


async def delete_model(session: AsyncSession, *, model: ProviderModel) -> None:
    """Удаляет модель, если она не используется в назначении."""

    used = await session.execute(
        select(ModelAssignmentTarget.assignment_id)
        .where(ModelAssignmentTarget.model_id == model.id)
        .limit(1)
    )
    if used.first() is not None:
        raise ConflictError("Модель используется в назначении моделей")
    await session.delete(model)
    await session.flush()


async def get_model(
    session: AsyncSession, *, provider: ModelProvider, model_pk: uuid.UUID
) -> ProviderModel:
    model = await session.get(ProviderModel, model_pk)
    if model is None or model.provider_id != provider.id:
        raise NotFoundError("Модель не найдена")
    return model


async def list_models(session: AsyncSession, *, provider_id: uuid.UUID) -> list[ProviderModel]:
    result = await session.execute(
        select(ProviderModel)
        .where(ProviderModel.provider_id == provider_id)
        .order_by(ProviderModel.model_id)
    )
    return list(result.scalars().all())
