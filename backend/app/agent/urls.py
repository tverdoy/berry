"""Проверка base URL провайдера: схема HTTPS и защита от SSRF (D9).

Адрес провайдера задаёт пользователь, а запрос делает сервер, поэтому адрес проверяется
дважды: при сохранении и перед каждым вызовом модели. Приватные, loopback и link-local
адреса запрещены, пока оператор явно не разрешил их настройкой: локальные Ollama и vLLM —
штатный сценарий, но по умолчанию он закрыт.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

from app.core.config import get_settings
from app.core.errors import ValidationError
from app.core.logging import get_logger

log = get_logger(__name__)


async def resolve_host(host: str) -> list[str]:
    """Возвращает все адреса, в которые разрешается имя хоста."""

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    addresses: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        addresses.add(str(sockaddr[0]))
    return sorted(addresses)


def is_blocked_address(address: str) -> bool:
    """Адрес внутренней сети: приватный, loopback, link-local, reserved, multicast."""

    ip = ipaddress.ip_address(address)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


async def validate_provider_base_url(url: str, *, allow_private: bool | None = None) -> str:
    """Проверяет base URL провайдера и возвращает нормализованное значение.

    Схема HTTPS обязательна. Приватные адреса отклоняются, пока
    `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS` не разрешает их явно.
    """

    parts = urlsplit(url.strip())
    if parts.scheme != "https":
        raise ValidationError("Base URL провайдера должен использовать схему HTTPS")
    if not parts.hostname:
        raise ValidationError("Base URL провайдера должен содержать имя хоста")
    if parts.username or parts.password:
        raise ValidationError("Base URL провайдера не должен содержать учётные данные")

    allow = (
        get_settings().agent_allow_private_provider_urls if allow_private is None else allow_private
    )
    if not allow:
        try:
            addresses = await resolve_host(parts.hostname)
        except socket.gaierror as exc:
            raise ValidationError("Не удалось разрешить имя хоста провайдера") from exc
        blocked = [address for address in addresses if is_blocked_address(address)]
        if blocked:
            log.info(
                "provider.url_rejected",
                host=parts.hostname,
                reason="private_address",
                addresses=len(blocked),
            )
            raise ValidationError(
                "Адрес провайдера разрешается в приватную, loopback или link-local сеть"
            )

    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
