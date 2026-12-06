"""Настройки репозитория и провайдер git: шифрование, маска и отказы (D6, D7, D8).

Проверяются: токен шифруется at rest и не появляется в ответах, событиях и логах,
адрес со встроенными креденшелами отклоняется, ошибка провайдера не раскрывает токен.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from app.core.crypto import mask_secret
from app.core.errors import ValidationError
from app.core.logging import clear_log_buffer, log_records
from app.events.models import Event
from app.tools.events import REPOSITORY_CONFIGURED, REPOSITORY_REMOVED, REPOSITORY_UPDATED
from app.tools.git.providers import GitHubProvider, ProviderError, repository_slug
from app.tools.git.repositories import (
    remove_repository,
    repository_settings,
    save_repository,
)
from app.tools.models import ProjectRepository
from scripts.fake_git_host import create_app as create_fake_git_host
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# Короткий токен: маскирование по образцу длинных токенов его не скрывает,
# поэтому проверка логов остаётся содержательной.
TOKEN = "ghp-short-token"
FAKE_TOKEN = "fake-git-token"


async def _events(session: AsyncSession, event_type: str) -> list[Event]:
    """События журнала заданного типа."""

    return list(
        (await session.execute(select(Event).where(Event.type == event_type).order_by(Event.seq)))
        .scalars()
        .all()
    )


async def test_token_is_encrypted_and_masked(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Токен хранится только в зашифрованном виде, наружу отдаётся маска."""

    settings = await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="https://github.com/berry/tools.git",
        default_branch="main",
        token=TOKEN,
    )
    await db_session.commit()

    row = (
        await db_session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one()
    assert row.encrypted_token is not None
    assert row.encrypted_token != TOKEN
    assert TOKEN not in row.encrypted_token
    assert row.token_mask == mask_secret(TOKEN)
    assert settings.token_mask == mask_secret(TOKEN)
    assert not hasattr(settings, "token")


async def test_token_is_absent_from_events_and_logs(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Токен не попадает в журнал событий и в логи (D8, D10)."""

    clear_log_buffer()
    await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="https://github.com/berry/tools.git",
        default_branch="main",
        token=TOKEN,
    )
    await db_session.commit()

    events = await _events(db_session, REPOSITORY_CONFIGURED)
    assert len(events) == 1
    assert TOKEN not in str(events[0].payload)
    records = log_records("test-correlation-id")
    assert records
    assert all(TOKEN not in str(record) for record in records)


async def test_embedded_credentials_are_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Адрес со встроенными креденшелами отклоняется: токен хранится отдельно (D6)."""

    with pytest.raises(ValidationError):
        await save_repository(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            url="https://user:token@github.com/berry/tools.git",
            default_branch="main",
            token=TOKEN,
        )
    assert (
        await db_session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one_or_none() is None


async def test_local_repository_requires_setting(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Локальный репозиторий допускается только при включённой настройке (D6)."""

    with pytest.raises(ValidationError):
        await save_repository(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            url="/srv/git/remote.git",
            default_branch="main",
        )

    settings = await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="/srv/git/remote.git",
        default_branch="main",
        allow_local_repos=True,
    )
    await db_session.commit()

    assert settings.url == "/srv/git/remote.git"


async def test_update_publishes_event_with_unique_key(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторное изменение не теряется: у каждого изменения свой ключ идемпотентности."""

    await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="https://github.com/berry/tools.git",
        default_branch="main",
        token=TOKEN,
    )
    await db_session.commit()
    await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="https://github.com/berry/other.git",
        default_branch="develop",
    )
    await db_session.commit()

    configured = await _events(db_session, REPOSITORY_CONFIGURED)
    updated = await _events(db_session, REPOSITORY_UPDATED)
    assert len(configured) == 1
    assert len(updated) == 1
    assert updated[0].payload["changed_fields"] == ["url", "default_branch"]
    assert configured[0].idempotency_key != updated[0].idempotency_key


async def test_remove_repository_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Удаление настроек публикует событие аудита и убирает запись."""

    await save_repository(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        url="https://github.com/berry/tools.git",
        default_branch="main",
        token=TOKEN,
    )
    await db_session.commit()

    removed = await remove_repository(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    assert removed is True
    events = await _events(db_session, REPOSITORY_REMOVED)
    assert len(events) == 1
    assert await repository_settings(db_session, project_id=project_id) is None


async def test_provider_opens_pull_request_with_bearer_token() -> None:
    """Провайдер обращается к фиктивному хосту и получает номер PR (D7)."""

    transport = httpx.ASGITransport(app=create_fake_git_host(api_token=FAKE_TOKEN))
    provider = GitHubProvider(base_url="http://fake-git", transport=transport)

    ref = await provider.create_pull_request(
        repository="berry/tools",
        head="agent/00000001/00000002",
        base="main",
        title="Правка",
        body="Описание",
        token=FAKE_TOKEN,
    )

    assert ref.number == 1
    assert ref.url is not None
    assert ref.head_branch == "agent/00000001/00000002"
    assert ref.base_branch == "main"


async def test_provider_error_does_not_leak_token() -> None:
    """Отказ провайдера: код ошибки provider_error, значение токена не раскрывается."""

    transport = httpx.ASGITransport(app=create_fake_git_host(api_token=FAKE_TOKEN))
    provider = GitHubProvider(base_url="http://fake-git", transport=transport)

    with pytest.raises(ProviderError) as failure:
        await provider.create_pull_request(
            repository="berry/tools",
            head="agent/00000001/00000002",
            base="main",
            title="Правка",
            body="",
            token="wrong-token-value",
        )

    assert failure.value.code == "provider_error"
    assert "wrong-token-value" not in failure.value.message


def test_repository_slug_is_derived_from_url() -> None:
    """Имя репозитория для REST-пути извлекается из адреса git."""

    assert repository_slug("https://github.com/berry/tools.git") == "berry/tools"
    assert repository_slug("https://github.com/berry/tools") == "berry/tools"
    assert repository_slug("git@github.com:berry/tools.git") == "berry/tools"
    assert repository_slug("/srv/git/remote.git") == "git/remote"
