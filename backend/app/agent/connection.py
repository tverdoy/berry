"""Проверка подключения к провайдеру без вызова модели.

Результат — успех или код причины отказа: значение ключа не попадает ни в ответ, ни в логи.
Адрес проверяется перед запросом: пользовательский base URL не должен уводить сервер
во внутреннюю сеть (D9).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.agent.errors import ProviderErrorCode, error_code_for_status
from app.agent.urls import validate_provider_base_url
from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

ANTHROPIC_VERSION = "2023-06-01"


@dataclass(frozen=True, slots=True)
class ConnectionCheck:
    """Итог проверки подключения: успех или код причины отказа."""

    ok: bool
    error: str | None = None


def _models_endpoint(provider_type: str, base_url: str) -> str:
    """Адрес списка моделей: без вызова модели и без расхода токенов."""

    if provider_type == "anthropic":
        return f"{base_url}/v1/models"
    return f"{base_url}/models"


def _headers(provider_type: str, api_key: str) -> dict[str, str]:
    if provider_type == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": f"Bearer {api_key}"}


async def check_connection(
    *,
    provider_type: str,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionCheck:
    """Проверяет доступность провайдера и ключ вызовом списка моделей."""

    url = await validate_provider_base_url(base_url)
    endpoint = _models_endpoint(provider_type, url)
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            timeout=settings.agent_provider_timeout_seconds, transport=transport
        ) as client:
            response = await client.get(endpoint, headers=_headers(provider_type, api_key))
    except httpx.TimeoutException:
        return _failure(provider_type, ProviderErrorCode.TIMEOUT)
    except httpx.HTTPError:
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
