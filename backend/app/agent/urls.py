"""Проверка base URL и proxy URL провайдера и DNS-pinned SSRF-транспорт.

Защита от SSRF и DNS rebinding:
- Для целевого `base_url` разрешается только `ip.is_global` (с развёртыванием IPv4-mapped
  IPv6 `::ffff:...`), если не включён dev-флаг `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS`.
- Для хоста прокси разрешаются публичные, приватные (RFC1918, IPv6 ULA, CGNAT/Tailscale)
  и loopback-адреса, но строго блокируются link-local (`169.254.0.0/16`, `fe80::/10`),
  облачные metadata-адреса (`100.100.100.200`, `fd00:ec2::254`), site-local (`fec0::/10`),
  multicast, unspecified, broadcast и зарезервированные диапазоны (`240.0.0.0/4`).
- `PinnedSSRFTransport` разрешает DNS целевого `base_url` один раз, валидирует все
  возвращённые адреса и передаёт прокси проверенный IP, сохраняя оригинальный `Host` и
  разделяя TLS SNI между соединением к `https://`-прокси и туннелем к провайдеру.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import certifi
import httpcore
import httpx

from app.core.config import get_settings
from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.core.redaction import is_sensitive_value

log = get_logger(__name__)

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_ALIBABA_META_IP = ipaddress.ip_address("100.100.100.200")
_AWS_IPV6_IMDS_IP = ipaddress.ip_address("fd00:ec2::254")
_IPV6_SITE_LOCAL_NET = ipaddress.ip_network("fec0::/10")
_IPV4_THIS_NET = ipaddress.ip_network("0.0.0.0/8")
_IPV4_RESERVED_NET = ipaddress.ip_network("240.0.0.0/4")
_IPV4_BROADCAST_IP = ipaddress.ip_address("255.255.255.255")

_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
_DEFAULT_PROXY_PORTS: dict[str, int] = {"http": 80, "https": 443, "socks5": 1080}

# Контекст активного запроса: `(pinned_ip, target_hostname)` для подмены SNI туннеля.
_TARGET_PIN_CONTEXT: ContextVar[tuple[str, str] | None] = ContextVar(
    "pinned_proxy_target", default=None
)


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


def is_blocked_proxy_address(address: str) -> bool:
    """True для link-local, cloud metadata и неюникастовых адресов прокси.

    Публичные глобальные адреса, RFC1918, IPv6 ULA (`fc00::/7`, кроме AWS IMDS),
    loopback и CGNAT/Tailscale (`100.64.0.0/10`, кроме `100.100.100.200`) разрешены.
    """

    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # Loopback (127.0.0.0/8 и ::1) разрешён явно: в Python 3.12 `::1` имеет `is_reserved=True`.
    if ip.is_loopback:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        if (
            ip == _ALIBABA_META_IP
            or ip == _IPV4_BROADCAST_IP
            or ip in _IPV4_THIS_NET
            or ip in _IPV4_RESERVED_NET
        ):
            return True
    elif ip == _AWS_IPV6_IMDS_IP or ip in _IPV6_SITE_LOCAL_NET:
        return True
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved


async def resolve_and_validate_proxy_host(hostname: str) -> list[str]:
    """Разрешает хост прокси и проверяет, что ни один адрес не попадает в запрещённые сети."""

    clean_host = hostname.strip("[]")
    try:
        literal_ip = ipaddress.ip_address(clean_host)
    except ValueError:
        addresses = await _resolve_proxy_or_fail(clean_host)
    else:
        addresses = [str(literal_ip)]

    if not addresses:
        raise ValidationError("Не удалось разрешить имя хоста прокси")

    blocked = [address for address in addresses if is_blocked_proxy_address(address)]
    if blocked:
        log.info(
            "provider.proxy_url_rejected",
            host=clean_host,
            reason="blocked_proxy_address",
            addresses=len(blocked),
        )
        raise ValidationError(
            "Адрес прокси разрешается в запрещённый link-local, metadata или служебный диапазон"
        )
    return addresses


def _parse_proxy_url(url: str) -> tuple[str, str, int | None, str]:
    """Синтаксическая проверка и нормализация URL прокси без обращения к DNS."""

    raw = url.strip()
    if not raw:
        raise ValidationError("URL прокси не может быть пустым")
    if any(ch in raw for ch in ("\r", "\n", "\t", " ")):
        raise ValidationError("URL прокси содержит недопустимые символы")

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in _PROXY_SCHEMES:
        raise ValidationError("URL прокси должен использовать схему http, https или socks5")
    if not parts.hostname:
        raise ValidationError("URL прокси должен содержать имя хоста")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValidationError("URL прокси содержит некорректный порт") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError("Порт прокси должен находиться в диапазоне 1..65535")
    if parts.path not in ("", "/"):
        raise ValidationError("URL прокси не должен содержать путь")
    if parts.query or parts.fragment:
        raise ValidationError("URL прокси не должен содержать параметры запроса или фрагмент")

    hostname = parts.hostname.lower()
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    hostport = f"{formatted_host}:{port}" if port is not None else formatted_host
    userinfo, sep, _ = parts.netloc.rpartition("@")
    netloc = f"{userinfo}@{hostport}" if (sep and userinfo) else hostport
    normalized = urlunsplit((scheme, netloc, "", "", ""))
    return scheme, hostname, port, normalized


async def validate_provider_proxy_url(url: str) -> str:
    """Проверяет URL прокси провайдера и возвращает нормализованное значение."""

    _scheme, hostname, _port, normalized = _parse_proxy_url(url)
    await resolve_and_validate_proxy_host(hostname)
    return normalized


def mask_proxy_url(url: str) -> str:
    """Возвращает безопасную маску URL прокси без пароля и токена-логина."""

    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    port = parts.port
    hostport = f"{formatted_host}:{port}" if port is not None else formatted_host

    userinfo, sep, _ = parts.netloc.rpartition("@")
    if not sep or not userinfo:
        return f"{scheme}://{hostport}"

    username = parts.username or ""
    password = parts.password
    if (
        username
        and password is not None
        and password != ""
        and not is_sensitive_value(username)
        and not is_sensitive_value(unquote(username))
    ):
        return f"{scheme}://{username}:********@{hostport}"
    return f"{scheme}://********@{hostport}"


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


def _build_ssl_context(verify: ssl.SSLContext | bool) -> ssl.SSLContext:
    if isinstance(verify, ssl.SSLContext):
        return verify
    if verify is False:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context(cafile=certifi.where())


class _PinnedTLSStream(httpcore.AsyncNetworkStream):
    """Поток поверх прокси, разделяющий TLS SNI прокси (`https://`) и целевого провайдера."""

    def __init__(
        self,
        stream: httpcore.AsyncNetworkStream,
        *,
        proxy_hostname: str,
        proxy_is_https: bool,
        tls_depth: int = 0,
    ) -> None:
        self._stream = stream
        self._proxy_hostname = proxy_hostname.strip("[]")
        self._proxy_is_https = proxy_is_https
        self._tls_depth = tls_depth

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bytes:
        return await self._stream.read(max_bytes, timeout=timeout)

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        await self._stream.write(buffer, timeout=timeout)

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        effective_hostname = server_hostname
        if self._proxy_is_https and self._tls_depth == 0:
            # Внешний TLS-хэндшейк к самому https://-прокси.
            effective_hostname = self._proxy_hostname
        else:
            # Туннельный TLS-хэндшейк к целевому провайдеру: подменяем pinned IP на hostname.
            pin = _TARGET_PIN_CONTEXT.get()
            if pin is not None:
                pinned_ip, target_hostname = pin
                if server_hostname is None or server_hostname.strip("[]") == pinned_ip.strip("[]"):
                    effective_hostname = target_hostname.strip("[]")
        upgraded = await self._stream.start_tls(
            ssl_context=ssl_context,
            server_hostname=effective_hostname,
            timeout=timeout,
        )
        return _PinnedTLSStream(
            upgraded,
            proxy_hostname=self._proxy_hostname,
            proxy_is_https=self._proxy_is_https,
            tls_depth=self._tls_depth + 1,
        )

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _PinnedProxyNetworkBackend(httpcore.AsyncNetworkBackend):
    """Сетевой бэкенд httpcore с DNS-pinning и защитой от DNS rebinding хоста прокси."""

    def __init__(
        self,
        *,
        proxy_is_https: bool,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._proxy_is_https = proxy_is_https
        self._backend = backend if backend is not None else httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await resolve_and_validate_proxy_host(host)
        proxy_ip = addresses[0]
        stream = await self._backend.connect_tcp(
            host=proxy_ip,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _PinnedTLSStream(
            stream,
            proxy_hostname=host,
            proxy_is_https=self._proxy_is_https,
            tls_depth=0,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._backend.connect_unix_socket(
            path=path,
            timeout=timeout,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _PinnedProxyHTTPTransport(httpx.AsyncHTTPTransport):
    """`httpx.AsyncHTTPTransport` поверх `AsyncHTTPProxy` / `AsyncSOCKSProxy` с pinned-бэкендом."""

    def __init__(
        self,
        *,
        proxy_url: str,
        verify: ssl.SSLContext | bool = True,
        proxy_ssl_context: ssl.SSLContext | None = None,
        limits: httpx.Limits | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        effective_limits = limits if limits is not None else httpx.Limits()
        super().__init__(verify=verify, trust_env=False, limits=effective_limits, retries=0)
        proxy = httpx.Proxy(url=proxy_url)
        ssl_context = _build_ssl_context(verify)
        backend = _PinnedProxyNetworkBackend(
            proxy_is_https=(proxy.url.scheme == "https"),
            backend=network_backend,
        )
        core_proxy_url = httpcore.URL(
            scheme=proxy.url.raw_scheme,
            host=proxy.url.raw_host,
            port=proxy.url.port or _DEFAULT_PROXY_PORTS[proxy.url.scheme],
            target=proxy.url.raw_path,
        )
        if proxy.url.scheme in ("http", "https"):
            self._pool = httpcore.AsyncHTTPProxy(
                proxy_url=core_proxy_url,
                proxy_auth=proxy.raw_auth,
                proxy_headers=proxy.headers.raw,
                proxy_ssl_context=(
                    (proxy_ssl_context if proxy_ssl_context is not None else ssl_context)
                    if proxy.url.scheme == "https"
                    else None
                ),
                ssl_context=ssl_context,
                max_connections=effective_limits.max_connections,
                max_keepalive_connections=effective_limits.max_keepalive_connections,
                keepalive_expiry=effective_limits.keepalive_expiry,
                http1=True,
                http2=False,
                retries=0,
                network_backend=backend,
            )
        else:
            self._pool = httpcore.AsyncSOCKSProxy(
                proxy_url=core_proxy_url,
                proxy_auth=proxy.raw_auth,
                ssl_context=ssl_context,
                max_connections=effective_limits.max_connections,
                max_keepalive_connections=effective_limits.max_keepalive_connections,
                keepalive_expiry=effective_limits.keepalive_expiry,
                http1=True,
                http2=False,
                retries=0,
                network_backend=backend,
            )


class PinnedSSRFTransport(httpx.AsyncBaseTransport):
    """HTTP-транспорт с DNS-pinning и опциональным прокси (`http`, `https`, `socks5`).

    Разрешает hostname целевого провайдера один раз, проверяет все IP через
    `is_blocked_address` и открывает соединение (прямое или через прокси) к проверенному IP,
    сохраняя оригинальный `Host` и корректный TLS SNI.
    """

    def __init__(
        self,
        *,
        allow_private: bool | None = None,
        proxy_url: str | None = None,
        inner: httpx.AsyncBaseTransport | None = None,
        verify: ssl.SSLContext | bool = True,
        proxy_ssl_context: ssl.SSLContext | None = None,
        limits: httpx.Limits | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._uses_http_proxy = False
        normalized_proxy_url: str | None = None
        if proxy_url is not None:
            proxy_scheme, _proxy_host, _proxy_port, normalized_proxy_url = _parse_proxy_url(
                proxy_url
            )
            self._uses_http_proxy = proxy_scheme in ("http", "https")

        if inner is not None:
            self._inner: httpx.AsyncBaseTransport = inner
            self._owns_inner = False
        elif normalized_proxy_url is not None:
            self._inner = _PinnedProxyHTTPTransport(
                proxy_url=normalized_proxy_url,
                verify=verify,
                proxy_ssl_context=proxy_ssl_context,
                limits=limits,
                network_backend=network_backend,
            )
            self._owns_inner = True
        else:
            self._inner = httpx.AsyncHTTPTransport(
                verify=verify,
                trust_env=False,
                limits=limits if limits is not None else httpx.Limits(),
                retries=0,
            )
            self._owns_inner = True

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
        # Сохраняем оригинальный Host и TLS SNI при подключении к проверенному IP.
        formatted_host = f"[{hostname}]" if ":" in hostname else hostname
        original_host = request.headers.get("host") or (
            f"{formatted_host}:{request.url.port}"
            if request.url.port is not None
            else formatted_host
        )
        pinned_url = request.url.copy_with(host=pinned_ip)
        headers = request.headers.copy()
        headers["host"] = original_host
        extensions = dict(request.extensions)
        if self._uses_http_proxy:
            # Для HTTP/HTTPS CONNECT-прокси `extensions` пробрасывается в запрос к самому прокси:
            # целевой SNI подставляется в `_PinnedTLSStream.start_tls` через `_TARGET_PIN_CONTEXT`.
            extensions.pop("sni_hostname", None)
        elif scheme == "https":
            extensions["sni_hostname"] = hostname
        pinned_request = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        token = _TARGET_PIN_CONTEXT.set((pinned_ip, hostname))
        try:
            return await self._inner.handle_async_request(pinned_request)
        finally:
            _TARGET_PIN_CONTEXT.reset(token)

    async def aclose(self) -> None:
        if self._owns_inner:
            await self._inner.aclose()


async def _resolve_or_fail(hostname: str) -> list[str]:
    try:
        return await resolve_host(hostname)
    except socket.gaierror as exc:
        raise ValidationError("Не удалось разрешить имя хоста провайдера") from exc


async def _resolve_proxy_or_fail(hostname: str) -> list[str]:
    try:
        return await resolve_host(hostname)
    except socket.gaierror as exc:
        raise ValidationError("Не удалось разрешить имя хоста прокси") from exc
