"""Проверка подключения к провайдеру без вызова модели (v2, D8, D9)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import httpcore
import httpx

from app.agent.adapters.anthropic import anthropic_endpoint
from app.agent.adapters.base import FORBIDDEN_PROVIDER_HEADERS
from app.agent.errors import ProviderErrorCode, error_code_for_status
from app.agent.urls import PinnedSSRFTransport, validate_provider_base_url
from app.core.config import get_settings
from app.core.errors import ValidationError
from app.core.logging import get_logger

log = get_logger(__name__)

ANTHROPIC_VERSION = "2023-06-01"


@dataclass(frozen=True, slots=True)
class ConnectionCheck:
    """Итог проверки подключения: успех или код причины отказа."""

    ok: bool
    error: str | None = None


def _models_endpoint(provider_type: str, base_url: str) -> str:
    """Адрес списка моделей с нормализацией `/v1` для Anthropic."""

    if provider_type == "anthropic":
        return anthropic_endpoint(base_url, "models")
    return f"{base_url.rstrip('/')}/models"


def _headers(
    provider_type: str,
    api_key: str,
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    headers = (
        {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
        if provider_type == "anthropic"
        else {"Authorization": f"Bearer {api_key}"}
    )
    for k, v in (extra_headers or {}).items():
        key = str(k).strip()
        val = str(v)
        if not key or key.lower() in FORBIDDEN_PROVIDER_HEADERS:
            continue
        if "\r" in key or "\n" in key or "\r" in val or "\n" in val:
            continue
        headers[key] = val
    return headers


async def check_connection(
    *,
    provider_type: str,
    base_url: str,
    api_key: str,
    proxy_url: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionCheck:
    """Проверяет доступность провайдера и ключ через `PinnedSSRFTransport`."""

    url = await validate_provider_base_url(base_url)
    endpoint = _models_endpoint(provider_type, url)
    settings = get_settings()
    try:
        effective_transport = (
            transport
            if transport is not None
            else PinnedSSRFTransport(
                allow_private=settings.agent_allow_private_provider_urls,
                proxy_url=proxy_url,
            )
        )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.agent_provider_connect_timeout_seconds,
                read=settings.agent_provider_timeout_seconds,
                write=settings.agent_provider_write_timeout_seconds,
                pool=settings.agent_provider_connect_timeout_seconds,
            ),
            transport=effective_transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.get(
                endpoint,
                headers=_headers(provider_type, api_key, extra_headers=extra_headers),
            )
    except httpx.TimeoutException:
        return _failure(provider_type, ProviderErrorCode.TIMEOUT)
    except (httpx.HTTPError, httpcore.ProxyError, ValidationError):
        return _failure(provider_type, ProviderErrorCode.UNAVAILABLE)

    if response.status_code != 200:
        return _failure(provider_type, error_code_for_status(response.status_code))
    try:
        body = response.json()
    except ValueError:
        return _failure(provider_type, ProviderErrorCode.PROTOCOL)
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return _failure(provider_type, ProviderErrorCode.PROTOCOL)
    log.info("provider.connection_ok", provider_type=provider_type)
    return ConnectionCheck(ok=True)


def _failure(provider_type: str, code: ProviderErrorCode) -> ConnectionCheck:
    log.info("provider.connection_failed", provider_type=provider_type, error=code.value)
    return ConnectionCheck(ok=False, error=code.value)
