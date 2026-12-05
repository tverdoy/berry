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
from app.identity.models import User, Workspace
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

API_KEY = "sk-live-0123456789abcdefghij"
OTHER_KEY = "sk-live-9876543210zyxwvutsrq"
PUBLIC_URL = "https://api.example.com/v1"
PUBLIC_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Имя хоста провайдера разрешается в публичный адрес: тесты не ходят в сеть."""

    async def fake_resolve(host: str) -> list[str]:
        return [PUBLIC_ADDRESS]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)


@pytest.fixture
async def workspace_id(db_session: AsyncSession) -> uuid.UUID:
    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    return workspace.id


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
