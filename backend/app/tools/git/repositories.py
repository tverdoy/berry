"""Настройки репозитория проекта: адрес, ветка и зашифрованный токен (D7).

Токен хранится только в зашифрованном виде (конверт D8) и расшифровывается на
время операции. В ответах API, логах и событиях — только маска: открытое значение
токена не покидает модуль (D8, D10).

Изменение настроек — доменная операция: событие аудита публикуется в той же
транзакции, что и запись (D3, D10).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import encrypt_secret, mask_secret
from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.tools.events import REPOSITORY_CONFIGURED, REPOSITORY_REMOVED, REPOSITORY_UPDATED
from app.tools.models import GIT_PROVIDER_GITHUB, ProjectRepository
from app.tools.sandbox.git import has_embedded_credentials, is_local_url, repository_aad

log = get_logger(__name__)

# Поля настроек, изменение которых попадает в событие аудита.
CHANGED_FIELDS = ("url", "default_branch", "token")


@dataclass(frozen=True, slots=True)
class RepositorySettings:
    """Настройки репозитория без секрета: токен представлен маской."""

    id: uuid.UUID
    project_id: uuid.UUID
    provider: str
    url: str
    default_branch: str
    token_mask: str | None
    updated_at: datetime | None


def validate_repository_url(url: str, *, allow_local_repos: bool) -> None:
    """Проверяет адрес репозитория перед настройкой (D6).

    Адрес со встроенными креденшелами отклоняется всегда: токен хранится
    отдельно и передаётся только заголовком. Локальный адрес допускается только
    при включённой настройке BERRY_GIT_ALLOW_LOCAL_REPOS.
    """

    if has_embedded_credentials(url):
        raise ValidationError("Адрес репозитория не должен содержать встроенные креденшелы")
    if is_local_url(url) and not allow_local_repos:
        raise ValidationError(
            "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS"
        )


async def get_repository_row(
    session: AsyncSession, *, project_id: uuid.UUID
) -> ProjectRepository | None:
    """Запись настроек репозитория проекта, если она есть."""

    return (
        await session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one_or_none()


async def repository_settings(
    session: AsyncSession, *, project_id: uuid.UUID
) -> RepositorySettings | None:
    """Настройки репозитория проекта для ответа API: только маска токена."""

    row = await get_repository_row(session, project_id=project_id)
    if row is None:
        return None
    return _settings(row)


def _settings(row: ProjectRepository) -> RepositorySettings:
    """Представление настроек без секрета."""

    return RepositorySettings(
        id=row.id,
        project_id=row.project_id,
        provider=row.provider,
        url=row.url,
        default_branch=row.default_branch,
        token_mask=row.token_mask,
        updated_at=row.updated_at,
    )


async def save_repository(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    url: str,
    default_branch: str,
    token: str | None = None,
    provider: str = GIT_PROVIDER_GITHUB,
    allow_local_repos: bool = False,
) -> RepositorySettings:
    """Создаёт или изменяет настройки репозитория проекта.

    Первая запись публикует событие repository.configured, последующие —
    repository.updated с ключом идемпотентности, уникальным для каждого
    изменения: повторное изменение не теряется в журнале (D10).

    Пустой токен при изменении оставляет прежний: значение секрета читается
    только при настройке.
    """

    validate_repository_url(url, allow_local_repos=allow_local_repos)
    row = await get_repository_row(session, project_id=project_id)
    if row is None:
        row = ProjectRepository(
            project_id=project_id,
            provider=provider,
            url=url,
            default_branch=default_branch,
            token_mask=None,
        )
        session.add(row)
        await session.flush()
        if token:
            _store_token(row, token)
        await session.flush()
        await session.refresh(row)
        await publish(
            session,
            event_type=REPOSITORY_CONFIGURED,
            payload={
                "entity_id": str(row.id),
                "project_id": str(project_id),
                "provider": row.provider,
                "url": row.url,
                "default_branch": row.default_branch,
            },
            idempotency_key=f"repository:{row.id}:configured",
            workspace_id=workspace_id,
        )
        log.info("repository.configured", project_id=str(project_id), provider=row.provider)
        return _settings(row)

    changed: list[str] = []
    if row.url != url:
        row.url = url
        changed.append("url")
    if row.default_branch != default_branch:
        row.default_branch = default_branch
        changed.append("default_branch")
    if token:
        _store_token(row, token)
        changed.append("token")
    await session.flush()
    await session.refresh(row)
    change_id = uuid.uuid4()
    await publish(
        session,
        event_type=REPOSITORY_UPDATED,
        payload={
            "entity_id": str(row.id),
            "project_id": str(project_id),
            "provider": row.provider,
            "url": row.url,
            "default_branch": row.default_branch,
            "changed_fields": changed,
        },
        idempotency_key=f"repository:{row.id}:updated:{change_id}",
        workspace_id=workspace_id,
    )
    log.info("repository.updated", project_id=str(project_id), changed_fields=changed)
    return _settings(row)


def _store_token(row: ProjectRepository, token: str) -> None:
    """Шифрует токен и сохраняет маску: открытое значение не хранится."""

    row.encrypted_token = encrypt_secret(token, aad=repository_aad(row.id))
    row.token_mask = mask_secret(token)


async def remove_repository(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> bool:
    """Удаляет настройки репозитория проекта.

    Возвращает False, если настроек не было: удаление отсутствующих настроек
    не ошибка, но и событие аудита не публикуется.
    """

    row = await get_repository_row(session, project_id=project_id)
    if row is None:
        return False
    repository_id = row.id
    await session.delete(row)
    await session.flush()
    await publish(
        session,
        event_type=REPOSITORY_REMOVED,
        payload={
            "entity_id": str(repository_id),
            "project_id": str(project_id),
        },
        idempotency_key=f"repository:{repository_id}:removed",
        workspace_id=workspace_id,
    )
    log.info("repository.removed", project_id=str(project_id))
    return True
