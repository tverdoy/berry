"""Проверка base URL провайдера и DNS-pinned SSRF-транспорт (`ip.is_global`).

Защита от SSRF и DNS rebinding:
- Разрешается только `ip.is_global` (с развёртыванием IPv4-mapped IPv6 `::ffff:...`),
  что автоматически блокирует RFC1918, loopback, link-local (`169.254.0.0/16`),
  CGNAT (`100.64.0.0/10`, включая Alibaba metadata `100.100.100.200`),
  site-local (`fec0::/10`), multicast, reserved и unspecified.
- `PinnedSSRFTransport` разрешает DNS один раз, валидирует все возвращённые адреса и
  открывает TCP/TLS-соединение напрямую к проверенному IP, сохраняя `Host` и TLS SNI,
  полностью исключая TOCTOU DNS rebinding.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.config import get_settings
from app.core.errors import ValidationError
from app.core.logging import get_logger

log = get_logger(__name__)

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_ALIBABA_META_IP = ipaddress.ip_address("100.100.100.200")
_IPV6_SITE_LOCAL_NET = ipaddress.ip_network("fec0::/10")


async def resolve_host(host: str) -> list[str]:
    """Возвращает все IP-адреса, в которые разрешается имя хоста."""

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    addresses: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        addresses.add(str(sockaddr[0]))
    return sorted(addresses)


def is_blocked_address(address: str) -> bool:
    """True для любого неглобального адреса (включая CGNAT, metadata, IPv4-mapped IPv6)."""

    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _CGNAT_NET or ip == _ALIBABA_META_IP:
            return True
    elif ip in _IPV6_SITE_LOCAL_NET:
        return True
    if not ip.is_global:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


async def resolve_and_validate_host(
    hostname: str,
    *,
    scheme: str = "https",
    allow_private: bool | None = None,
) -> list[str]:
    """Разрешает хост и проверяет, что все адреса допустимы политикой SSRF."""

    allow = (
        get_settings().agent_allow_private_provider_urls if allow_private is None else allow_private
    )
    addresses = await _resolve_or_fail(hostname)
    if not addresses:
        raise ValidationError("Не удалось разрешить имя хоста провайдера")

    if scheme == "http":
        if not allow:
            raise ValidationError("Base URL провайдера должен использовать схему HTTPS")
        if any(not is_blocked_address(address) for address in addresses):
            log.info(
                "provider.url_rejected",
                host=hostname,
                reason="http_public_address",
                addresses=len(addresses),
            )
            raise ValidationError(
                "HTTP допускается только для приватных, loopback и link-local адресов"
            )
    elif not allow:
        blocked = [address for address in addresses if is_blocked_address(address)]
        if blocked:
            log.info(
                "provider.url_rejected",
                host=hostname,
                reason="private_address",
                addresses=len(blocked),
            )
            raise ValidationError(
                "Адрес провайдера разрешается в приватную, loopback или link-local сеть"
            )
    return addresses


async def validate_provider_base_url(url: str, *, allow_private: bool | None = None) -> str:
    """Проверяет base URL провайдера и возвращает нормализованное значение."""

    parts = urlsplit(url.strip())
    if parts.scheme not in ("https", "http"):
        raise ValidationError("Base URL провайдера должен использовать схему HTTPS")
    if not parts.hostname:
        raise ValidationError("Base URL провайдера должен содержать имя хоста")
    if parts.username or parts.password:
        raise ValidationError("Base URL провайдера не должен содержать учётные данные")

    await resolve_and_validate_host(
        parts.hostname,
        scheme=parts.scheme,
        allow_private=allow_private,
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


class PinnedSSRFTransport(httpx.AsyncBaseTransport):
    """HTTP-транспорт с DNS-pinning: защита от DNS rebinding TOCTOU.

    Разрешает hostname один раз, проверяет все IP через `is_blocked_address` и
    открывает соединение к проверенному IP, сохраняя оригинальные `Host` и `sni_hostname`.
    """

    def __init__(
        self,
        *,
        allow_private: bool | None = None,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._inner = inner or httpx.AsyncHTTPTransport(retries=0)
        self._owns_inner = inner is None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        hostname = request.url.host
        scheme = request.url.scheme
        if not hostname:
            raise ValidationError("URL запроса должен содержать имя хоста")
        addresses = await resolve_and_validate_host(
            hostname,
            scheme=scheme,
            allow_private=self._allow_private,
        )
        pinned_ip = addresses[0]
        # Сохраняем оригинальный Host и TLS SNI при подключении напрямую к IP.
        original_host = request.headers.get("host") or (
            f"{hostname}:{request.url.port}" if request.url.port is not None else hostname
        )
        pinned_url = request.url.copy_with(host=pinned_ip)
        headers = request.headers.copy()
        headers["host"] = original_host
        extensions = dict(request.extensions)
        if scheme == "https":
            extensions["sni_hostname"] = hostname.encode("ascii")
        pinned_request = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        if self._owns_inner:
            await self._inner.aclose()


async def _resolve_or_fail(hostname: str) -> list[str]:
    try:
        return await resolve_host(hostname)
    except socket.gaierror as exc:
        raise ValidationError("Не удалось разрешить имя хоста провайдера") from exc
