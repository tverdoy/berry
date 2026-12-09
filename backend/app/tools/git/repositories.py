"""Настройки репозитория проекта v2: мульти-провайдер, SSRF/CLI-валидация и вебхуки (D5)."""

from __future__ import annotations

import ipaddress
import uuid
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import encrypt_secret, mask_secret
from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.tools.contracts import GIT_PROVIDER_GITHUB, GIT_PROVIDERS
from app.tools.events import REPOSITORY_CONFIGURED, REPOSITORY_REMOVED, REPOSITORY_UPDATED
from app.tools.git.providers import (
    RepositoryCheckResult,
    build_git_provider,
    repository_slug,
)
from app.tools.models import ProjectRepository
from app.tools.sandbox.git import (
    RepositoryConfig,
    has_dangerous_git_url_syntax,
    has_embedded_credentials,
    is_local_url,
    repository_aad,
    validate_branch_name,
    webhook_secret_aad,
)

log = get_logger(__name__)

CHANGED_FIELDS = ("provider", "url", "api_base_url", "default_branch", "token", "webhook_secret")


@dataclass(frozen=True, slots=True)
class RepositorySettings:
    """Настройки репозитория без секретов: токен и секрет вебхука представлены маской."""

    id: uuid.UUID
    project_id: uuid.UUID
    provider: str
    url: str
    api_base_url: str | None
    default_branch: str
    token_mask: str | None
    webhook_secret_mask: str | None
    updated_at: datetime | None


def _check_http_host_ssrf(url: str, *, allow_private: bool, is_production: bool) -> None:
    """Синхронная проверка схемы и литеральных IP на SSRF при сохранении настроек."""

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return
    if is_production and scheme != "https":
        raise ValidationError("В production разрешены только HTTPS-адреса репозиториев")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValidationError("Адрес репозитория должен содержать хост")
    if allow_private:
        return
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValidationError("Адрес репозитория указывает на локальный хост (SSRF)")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    check_ip = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
    if (
        not check_ip.is_global
        or check_ip.is_private
        or check_ip.is_loopback
        or check_ip.is_link_local
    ):
        raise ValidationError("Адрес репозитория указывает на непубличный IP (SSRF)")


def validate_repository_url(
    url: str,
    *,
    allow_local_repos: bool,
    is_production: bool | None = None,
    allow_private: bool | None = None,
) -> None:
    """Проверяет адрес репозитория против CLI-инъекций, кредов, локальных путей и SSRF (D5)."""

    settings = get_settings()
    prod = settings.is_production if is_production is None else is_production
    private_ok = (
        (settings.agent_allow_private_provider_urls or allow_local_repos)
        if allow_private is None
        else allow_private
    )
    if has_dangerous_git_url_syntax(url):
        raise ValidationError("Адрес репозитория содержит недопустимый синтаксис git")
    if has_embedded_credentials(url):
        raise ValidationError("Адрес репозитория не должен содержать встроенные креденшелы")
    if is_local_url(url) and (not allow_local_repos or prod):
        raise ValidationError(
            "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS"
        )
    _check_http_host_ssrf(url, allow_private=private_ok, is_production=prod)


def validate_api_base_url(
    api_base_url: str | None,
    *,
    allow_private: bool | None = None,
    is_production: bool | None = None,
) -> str | None:
    """Проверяет per-repo URL API провайдера git."""

    if api_base_url is None:
        return None
    cleaned = api_base_url.strip().rstrip("/")
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValidationError("api_base_url должен начинаться с http:// или https://")
    if has_embedded_credentials(cleaned):
        raise ValidationError("api_base_url не должен содержать встроенные креденшелы")
    settings = get_settings()
    prod = settings.is_production if is_production is None else is_production
    private_ok = (
        (settings.agent_allow_private_provider_urls or settings.git_allow_local_repos)
        if allow_private is None
        else allow_private
    )
    _check_http_host_ssrf(cleaned, allow_private=private_ok, is_production=prod)
    return cleaned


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
    """Настройки репозитория проекта для ответа API: только маски секретов."""

    row = await get_repository_row(session, project_id=project_id)
    if row is None:
        return None
    return _settings(row)


def _settings(row: ProjectRepository) -> RepositorySettings:
    return RepositorySettings(
        id=row.id,
        project_id=row.project_id,
        provider=row.provider,
        url=row.url,
        api_base_url=row.api_base_url,
        default_branch=row.default_branch,
        token_mask=row.token_mask,
        webhook_secret_mask=row.webhook_secret_mask,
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
    clear_token: bool = False,
    provider: str = GIT_PROVIDER_GITHUB,
    api_base_url: str | None = None,
    webhook_secret: str | None = None,
    allow_local_repos: bool = False,
) -> RepositorySettings:
    """Создаёт или изменяет настройки репозитория проекта с полной валидацией (D5)."""

    if provider not in GIT_PROVIDERS:
        raise ValidationError(
            f"Неподдерживаемый провайдер git {provider!r}: допустимы {', '.join(GIT_PROVIDERS)}"
        )
    validate_repository_url(url, allow_local_repos=allow_local_repos)
    checked_api_url = validate_api_base_url(api_base_url)
    try:
        checked_branch = validate_branch_name(default_branch)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    row = await get_repository_row(session, project_id=project_id)
    if row is None:
        row = ProjectRepository(
            project_id=project_id,
            provider=provider,
            api_base_url=checked_api_url,
            url=url,
            default_branch=checked_branch,
            token_mask=None,
            webhook_secret_mask=None,
        )
        session.add(row)
        await session.flush()
        if token:
            _store_token(row, token)
        if webhook_secret:
            _store_webhook_secret(row, webhook_secret)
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
    if row.provider != provider:
        row.provider = provider
        changed.append("provider")
    if row.url != url:
        row.url = url
        changed.append("url")
    if api_base_url is not None and row.api_base_url != checked_api_url:
        row.api_base_url = checked_api_url
        changed.append("api_base_url")
    if row.default_branch != checked_branch:
        row.default_branch = checked_branch
        changed.append("default_branch")
    if clear_token and row.encrypted_token is not None:
        row.encrypted_token = None
        row.token_mask = None
        changed.append("token")
    elif token:
        _store_token(row, token)
        changed.append("token")
    if webhook_secret:
        _store_webhook_secret(row, webhook_secret)
        changed.append("webhook_secret")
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
    row.encrypted_token = encrypt_secret(token, aad=repository_aad(row.id))
    row.token_mask = mask_secret(token)


def _store_webhook_secret(row: ProjectRepository, secret: str) -> None:
    row.webhook_secret_encrypted = encrypt_secret(secret, aad=webhook_secret_aad(row.id))
    row.webhook_secret_mask = mask_secret(secret)


async def remove_repository(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> bool:
    """Удаляет настройки репозитория проекта."""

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


async def check_repository_connection(
    config: RepositoryConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> RepositoryCheckResult:
    """Проверяет доступность репозитория и прав токена вне транзакции БД (D5)."""

    try:
        slug = repository_slug(config.url)
    except Exception as exc:
        return RepositoryCheckResult(
            ok=False,
            provider=config.provider,
            error_code="invalid_repository_url",
            message=str(exc),
        )
    provider = build_git_provider(
        config.provider, api_base_url=config.api_base_url, transport=transport
    )
    return await provider.check_access(repository=slug, token=config.token)
