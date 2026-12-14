"""Сервис провайдеров и моделей: шифрование ключа, уникальность, запрет удаления."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from app.agent import providers
from app.agent.models import (
    ModelAssignment,
    ModelAssignmentTarget,
    ModelProvider,
)
from app.core.errors import ConflictError, NotFoundError, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

API_KEY = "sk-live-0123456789abcdefghij"
OTHER_KEY = "sk-live-9876543210zyxwvutsrq"
PUBLIC_URL = "https://api.example.com/v1"


async def _create_provider(
    db_session: AsyncSession, workspace_id: uuid.UUID, name: str = "OpenAI"
) -> ModelProvider:
    return await providers.create_provider(
        db_session,
        workspace_id=workspace_id,
        name=name,
        provider_type="openai_compatible",
        base_url=PUBLIC_URL,
        api_key=API_KEY,
    )


async def _assign(db_session: AsyncSession, workspace_id: uuid.UUID, model_id: uuid.UUID) -> None:
    assignment = ModelAssignment(workspace_id=workspace_id, project_id=None, scope="workspace")
    db_session.add(assignment)
    await db_session.flush()
    db_session.add(
        ModelAssignmentTarget(assignment_id=assignment.id, position=1, model_id=model_id)
    )
    await db_session.flush()


async def test_created_provider_stores_only_the_encrypted_key(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    assert API_KEY not in provider.encrypted_key
    assert provider.key_mask.endswith(API_KEY[-4:])
    assert API_KEY[:-4] not in provider.key_mask

    row = (
        await db_session.execute(
            text("SELECT encrypted_key, key_mask FROM model_providers WHERE id = :id"),
            {"id": provider.id},
        )
    ).one()
    assert API_KEY not in row[0]
    assert API_KEY not in row[1]
    assert providers.provider_api_key(provider) == API_KEY


async def test_duplicate_provider_name_conflicts(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    await _create_provider(db_session, workspace_id)

    with pytest.raises(ConflictError, match="названием"):
        await _create_provider(db_session, workspace_id)


async def test_unknown_provider_type_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    with pytest.raises(ValidationError, match="Неподдерживаемый тип"):
        await providers.create_provider(
            db_session,
            workspace_id=workspace_id,
            name="Custom",
            provider_type="custom_llm",
            base_url=PUBLIC_URL,
            api_key=API_KEY,
        )


async def test_duplicate_model_id_conflicts(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)
    await providers.create_model(
        db_session,
        provider=provider,
        model_id="gpt-4o",
        display_name="GPT-4o",
        context_window=128000,
        max_output_tokens=4096,
    )

    with pytest.raises(ConflictError, match="идентификатором"):
        await providers.create_model(
            db_session,
            provider=provider,
            model_id="gpt-4o",
            display_name="GPT-4o ещё раз",
            context_window=128000,
            max_output_tokens=4096,
        )


async def test_currency_other_than_usd_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    with pytest.raises(ValidationError, match="USD"):
        await providers.create_model(
            db_session,
            provider=provider,
            model_id="gpt-4o",
            display_name="GPT-4o",
            context_window=128000,
            max_output_tokens=4096,
            input_price_per_million=Decimal("2.50"),
            currency="EUR",
        )


async def test_model_limits_must_be_positive(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    with pytest.raises(ValidationError, match="Окно контекста"):
        await providers.create_model(
            db_session,
            provider=provider,
            model_id="gpt-4o",
            display_name="GPT-4o",
            context_window=0,
            max_output_tokens=4096,
        )


async def test_update_provider_key_reports_field_name_only(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    changed = await providers.update_provider(db_session, provider=provider, api_key=OTHER_KEY)

    assert changed == ["api_key"]
    assert providers.provider_api_key(provider) == OTHER_KEY
    assert provider.key_mask.endswith(OTHER_KEY[-4:])


async def test_update_provider_without_changes_reports_nothing(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    assert await providers.update_provider(db_session, provider=provider, name="OpenAI") == []


async def test_provider_of_another_workspace_is_not_found(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)

    with pytest.raises(NotFoundError):
        await providers.get_provider(db_session, workspace_id=uuid.uuid4(), provider_id=provider.id)


async def test_delete_provider_in_use_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)
    model = await providers.create_model(
        db_session,
        provider=provider,
        model_id="gpt-4o",
        display_name="GPT-4o",
        context_window=128000,
        max_output_tokens=4096,
    )
    await _assign(db_session, workspace_id, model.id)

    with pytest.raises(ConflictError, match="назначении"):
        await providers.delete_provider(db_session, provider=provider)


async def test_delete_unused_provider_removes_its_models(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)
    await providers.create_model(
        db_session,
        provider=provider,
        model_id="gpt-4o",
        display_name="GPT-4o",
        context_window=128000,
        max_output_tokens=4096,
    )

    await providers.delete_provider(db_session, provider=provider)
    await db_session.flush()

    assert await providers.list_models(db_session, provider_id=provider.id) == []


async def test_delete_model_in_use_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _create_provider(db_session, workspace_id)
    model = await providers.create_model(
        db_session,
        provider=provider,
        model_id="gpt-4o",
        display_name="GPT-4o",
        context_window=128000,
        max_output_tokens=4096,
    )
    await _assign(db_session, workspace_id, model.id)

    with pytest.raises(ConflictError, match="назначении"):
        await providers.delete_model(db_session, model=model)


async def test_provider_proxy_is_encrypted_masked_preserved_and_cleared(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    proxy_secret = "proxy-secret-pass-42"
    initial_proxy = f"socks5://alice:{proxy_secret}@127.0.0.1:1080"
    replaced_proxy = "http://bob:new-secret-99@127.0.0.1:8080"

    provider = await providers.create_provider(
        db_session,
        workspace_id=workspace_id,
        name="Proxied",
        provider_type="openai_compatible",
        base_url=PUBLIC_URL,
        api_key=API_KEY,
        proxy_url=initial_proxy,
    )

    encrypted_initial = provider.encrypted_proxy_url
    assert encrypted_initial is not None
    assert proxy_secret not in encrypted_initial
    initial_mask: str | None = provider.proxy_url_mask
    assert initial_mask == "socks5://alice:********@127.0.0.1:1080"
    assert providers.provider_proxy_url(provider) == initial_proxy

    row = (
        await db_session.execute(
            text("SELECT encrypted_proxy_url, proxy_url_mask FROM model_providers WHERE id = :id"),
            {"id": provider.id},
        )
    ).one()
    assert proxy_secret not in row[0]
    assert proxy_secret not in row[1]

    # Частичное обновление без передачи proxy_url сохраняет текущий прокси.
    changed_name = await providers.update_provider(db_session, provider=provider, name="Renamed")
    assert changed_name == ["name"]
    assert providers.provider_proxy_url(provider) == initial_proxy
    kept_mask: str | None = provider.proxy_url_mask
    assert kept_mask == "socks5://alice:********@127.0.0.1:1080"

    # Замена proxy_url новой строкой обновляет шифротекст и маску.
    changed_proxy = await providers.update_provider(
        db_session, provider=provider, proxy_url=replaced_proxy
    )
    assert changed_proxy == ["proxy_url"]
    assert providers.provider_proxy_url(provider) == replaced_proxy
    replaced_mask: str | None = provider.proxy_url_mask
    assert replaced_mask == "http://bob:********@127.0.0.1:8080"

    # Очистка через None удаляет прокси.
    cleared_none = await providers.update_provider(db_session, provider=provider, proxy_url=None)
    assert cleared_none == ["proxy_url"]
    assert provider.encrypted_proxy_url is None
    assert provider.proxy_url_mask is None
    assert providers.provider_proxy_url(provider) is None

    # Повторная очистка пустой строкой ничего не меняет; после повторного задания "" очищает.
    assert await providers.update_provider(db_session, provider=provider, proxy_url="") == []
    await providers.update_provider(db_session, provider=provider, proxy_url=initial_proxy)
    cleared_empty = await providers.update_provider(db_session, provider=provider, proxy_url="")
    assert cleared_empty == ["proxy_url"]
    assert provider.encrypted_proxy_url is None
    assert provider.proxy_url_mask is None
