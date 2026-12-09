"""Асинхронный HTTP/HTTPS (`CONNECT`) egress-прокси с DNS-pinning и проверкой `ip.is_global`.

Единая граница исходящего трафика для:
- выделенных контейнеров stdio MCP с `network_mode="egress_proxy"`;
- Phase 1 сборок проектных сред `EnvironmentConfig`;
- хостовых `git`-операций по HTTP(S).

Защита от SSRF и DNS rebinding:
- Допустимы только глобально маршрутизируемые публичные IP (`is_public_ip`), при этом
  IPv4-mapped IPv6 разворачивается в IPv4; блокируются loopback, RFC1918/ULA, link-local,
  CGNAT (`100.64.0.0/10`), cloud metadata (`169.254.169.254`, `100.100.100.200`,
  `fd00:ec2::254`), site-local (`fec0::/10`), NAT64, multicast, unspecified и reserved.
- Все A/AAAA записи домена проверяются разом: наличие хотя бы одного непубличного IP
  немедленно отклоняет запрос (`403 Forbidden`).
- TCP-соединение с апстримом открывается напрямую к провалидированному IP (DNS-pinning),
  без повторного разрешения имени хоста.
- Секреты (`Proxy-Authorization`, `Authorization`, query-параметры, тело запроса) никогда
  не попадают в логи и не пересылаются через hop-by-hop заголовки.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from urllib.parse import urlsplit

from app.core.logging import get_logger

log = get_logger(__name__)

# Сети и адреса, которые должны блокироваться независимо от эвристик stdlib.
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_IPV4_METADATA_IPS = frozenset(
    {
        ipaddress.IPv4Address("169.254.169.254"),
        ipaddress.IPv4Address("100.100.100.200"),
    }
)
_IPV6_METADATA_IPS = frozenset(
    {
        ipaddress.IPv6Address("fd00:ec2::254"),
    }
)
_IPV6_SITE_LOCAL_NET = ipaddress.IPv6Network("fec0::/10")
_IPV6_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")

# Hop-by-hop заголовки, которые прокси обязан удалить (RFC 9110 §7.6.1).
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "upgrade",
    }
)

# Заголовки фрейминга тела нельзя удалять через клиентский `Connection: ...`.
_PROTECTED_FRAMING_HEADERS = frozenset({"content-length", "transfer-encoding"})

_ALLOWED_HTTP_METHODS = frozenset({"GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS", "PATCH"})
_SUPPORTED_HTTP_VERSIONS = frozenset({"HTTP/1.1", "HTTP/1.0"})
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_CHUNK_SIZE = 65536
_MAX_CHUNK_LINE_BYTES = 4096
_MAX_INFO_RESPONSES = 5

_BODY_FORBIDDEN = b"Blocked by Berry Egress Proxy\n"
_BODY_BAD_REQUEST = b"Bad Request\n"
_BODY_BAD_GATEWAY = b"Bad Gateway\n"
_BODY_GATEWAY_TIMEOUT = b"Gateway Timeout\n"

type HostResolver = Callable[[str, int], Awaitable[Sequence[str]]]
type UpstreamDialer = Callable[
    [str, int],
    Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]],
]
type PolicyResolver = Callable[[str | None], EgressPolicy | Awaitable[EgressPolicy | None] | None]


@dataclass(frozen=True, slots=True)
class EgressPolicy:
    """Политика исходящего трафика для `BerryEgressProxy`.

    Пустой `allowed_domains` разрешает любой публичный домен (с публичными IP).
    Непустой `allowed_domains` ограничивает доступ точным совпадением (`example.com`)
    либо суффиксом (`*.example.com` для поддоменов, `.example.com` для домена и поддоменов).
    """

    allowed_domains: tuple[str, ...] = ()
    allow_ports: tuple[int, ...] = (80, 443)
    connect_timeout_seconds: float = 10.0
    idle_timeout_seconds: float = 120.0
    max_header_bytes: int = 32768
    allow_private_for_tests: bool = False


class EgressProxyError(Exception):
    """Базовое исключение egress-прокси."""


class EgressBlockedError(EgressProxyError):
    """Запрос отклонён политикой безопасности egress-прокси (403 Forbidden)."""

    def __init__(self, reason: str, *, host: str = "", port: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host
        self.port = port


class EgressResolutionError(EgressProxyError):
    """Не удалось разрешить доменное имя апстрима (502 Bad Gateway)."""

    def __init__(self, reason: str, *, host: str = "", port: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host
        self.port = port


class _BadRequestError(EgressProxyError):
    """Некорректный HTTP-запрос клиента (400 Bad Request)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _BodyFramingError(EgressProxyError):
    """Ошибка фрейминга или преждевременный EOF при чтении HTTP-тела."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _UpstreamProtocolError(EgressProxyError):
    """Некорректный или оборванный ответ апстрима (502 Bad Gateway)."""


@dataclass(frozen=True, slots=True)
class _ParsedRequest:
    method: str
    target: str
    version: str
    headers: tuple[tuple[str, str], ...]
    proxy_authorization: str | None
    content_length: int | None
    is_chunked: bool


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Возвращает True только для глобально маршрутизируемого публичного IP.

    При IPv4-mapped IPv6 (`::ffff:...`) проверяется извлечённый IPv4.
    Блокируются loopback, RFC1918/ULA, link-local, CGNAT (`100.64.0.0/10`),
    cloud metadata (`169.254.169.254`, `100.100.100.200`, `fd00:ec2::254`),
    site-local (`fec0::/10`), NAT64, 6to4/Teredo, multicast, unspecified,
    reserved и IPv6 со `scope_id`.
    """

    target: ipaddress.IPv4Address | ipaddress.IPv6Address = ip
    if isinstance(target, ipaddress.IPv6Address):
        if target.scope_id is not None:
            return False
        if target.ipv4_mapped is not None:
            target = target.ipv4_mapped
        elif (
            target in _IPV6_METADATA_IPS
            or target in _IPV6_SITE_LOCAL_NET
            or target in _IPV6_NAT64_WELL_KNOWN_NET
            or target in _IPV6_NAT64_LOCAL_NET
            or target.sixtofour is not None
            or target.teredo is not None
        ):
            return False

    if isinstance(target, ipaddress.IPv4Address):
        if target in _CGNAT_NET or target in _IPV4_METADATA_IPS:
            return False

    if not target.is_global:
        return False
    return not (
        target.is_private
        or target.is_loopback
        or target.is_link_local
        or target.is_reserved
        or target.is_multicast
        or target.is_unspecified
    )


def is_domain_allowed(host: str, allowed_domains: Sequence[str]) -> bool:
    """Проверяет домен по списку разрешённых доменов (регистронезависимо).

    Пустой список разрешает любой домен. Для непустого списка поддерживаются:
    - точное совпадение: `example.com`;
    - поддомены по маске: `*.example.com`;
    - домен и поддомены по суффиксу: `.example.com`.
    """

    if not allowed_domains:
        return True
    normalized_host = host.strip().rstrip(".").lower()
    if not normalized_host:
        return False
    for raw_pattern in allowed_domains:
        pattern = raw_pattern.strip().rstrip(".").lower()
        if not pattern:
            continue
        if pattern.startswith("*."):
            suffix = pattern[2:]
            if suffix and normalized_host.endswith("." + suffix):
                return True
        elif pattern.startswith("."):
            suffix = pattern[1:]
            if suffix and (normalized_host == suffix or normalized_host.endswith("." + suffix)):
                return True
        elif normalized_host == pattern:
            return True
    return False


def _is_ip_explicitly_allowed(
    candidates: tuple[str, ...],
    allowed_domains: Sequence[str],
) -> bool:
    """Для IP-литерала при заданном `allowed_domains` допускается только точное совпадение."""

    normalized_candidates = {candidate.strip().lower() for candidate in candidates if candidate}
    for raw_pattern in allowed_domains:
        pattern = raw_pattern.strip().lower()
        if pattern.startswith("[") and pattern.endswith("]"):
            pattern = pattern[1:-1]
        if pattern and not pattern.startswith(("*", ".")) and pattern in normalized_candidates:
            return True
    return False


def _canonical_ip_str(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """Возвращает каноническую строку IP, разворачивая IPv4-mapped IPv6 в IPv4."""

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def _try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _normalize_hostname(raw_host: str) -> str:
    """Нормализует имя хоста (IDNA/ASCII, нижний регистр, без завершающей точки)."""

    stripped = raw_host.strip()
    if not stripped or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise EgressBlockedError("invalid_host", host=raw_host)
    if any(ch in stripped for ch in ("/", "?", "#", "@", "%")):
        raise EgressBlockedError("invalid_host", host=raw_host)
    without_dot = stripped.rstrip(".")
    if not without_dot or without_dot.startswith(".") or ".." in without_dot:
        raise EgressBlockedError("invalid_host", host=raw_host)
    try:
        ascii_host = without_dot.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise EgressBlockedError("invalid_host", host=raw_host) from exc
    if not ascii_host or ascii_host.startswith("-"):
        raise EgressBlockedError("invalid_host", host=raw_host)
    return ascii_host


async def default_resolve_host(host: str, port: int) -> list[str]:
    """Разрешает все A/AAAA записи хоста через `loop.getaddrinfo`."""

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host,
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if ip_str not in seen:
            seen.add(ip_str)
            addresses.append(ip_str)
    return addresses


async def default_dial_upstream(
    pinned_ip: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Открывает TCP-соединение напрямую к проверенному IP без повторного DNS-резолва."""

    return await asyncio.open_connection(pinned_ip, port)


async def resolve_and_validate(
    host: str,
    port: int,
    *,
    policy: EgressPolicy,
    resolver: HostResolver | None = None,
) -> list[tuple[str, int]]:
    """Валидирует порт, домен и все разрешённые IP-адреса; возвращает pinned `(ip, port)`.

    Если хотя бы одна A/AAAA запись непубличная (при `allow_private_for_tests=False`),
    немедленно выбрасывает `EgressBlockedError` (защита от DNS rebinding и dual-homed записей).
    """

    clean_host = host.strip()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    if not clean_host:
        raise EgressBlockedError("invalid_host", host=host, port=port)

    if port < 1 or port > 65535 or port not in policy.allow_ports:
        raise EgressBlockedError("port_not_allowed", host=clean_host, port=port)

    # Ветка 1: IP-литерал (IPv4, IPv6 или IPv4-mapped IPv6).
    ip_literal = _try_parse_ip(clean_host)
    if ip_literal is not None:
        if not policy.allow_private_for_tests and not is_public_ip(ip_literal):
            raise EgressBlockedError("non_public_ip", host=clean_host, port=port)
        canonical = _canonical_ip_str(ip_literal)
        if policy.allowed_domains and not _is_ip_explicitly_allowed(
            (clean_host, str(ip_literal), canonical),
            policy.allowed_domains,
        ):
            raise EgressBlockedError("domain_not_allowed", host=clean_host, port=port)
        return [(canonical, port)]

    # Ветка 2: доменное имя.
    try:
        normalized_host = _normalize_hostname(clean_host)
    except EgressBlockedError as exc:
        raise EgressBlockedError(exc.reason, host=clean_host, port=port) from exc

    # Проверка списка разрешённых доменов ДО DNS-запроса предотвращает DNS-эксфильтрацию.
    if policy.allowed_domains and not is_domain_allowed(normalized_host, policy.allowed_domains):
        raise EgressBlockedError("domain_not_allowed", host=normalized_host, port=port)

    # RFC 6761: localhost и *.localhost всегда зарезервированы под loopback.
    if not policy.allow_private_for_tests and (
        normalized_host == "localhost" or normalized_host.endswith(".localhost")
    ):
        raise EgressBlockedError("non_public_ip", host=normalized_host, port=port)

    active_resolver = resolver or default_resolve_host
    try:
        raw_addresses = await active_resolver(normalized_host, port)
    except OSError as exc:
        raise EgressResolutionError(
            "dns_resolution_failed", host=normalized_host, port=port
        ) from exc

    if not raw_addresses:
        raise EgressResolutionError("dns_empty_result", host=normalized_host, port=port)

    validated: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw_ip in raw_addresses:
        ip_obj = _try_parse_ip(raw_ip)
        if ip_obj is None:
            raise EgressBlockedError("invalid_resolved_ip", host=normalized_host, port=port)
        if not policy.allow_private_for_tests and not is_public_ip(ip_obj):
            raise EgressBlockedError("non_public_ip", host=normalized_host, port=port)
        canonical = _canonical_ip_str(ip_obj)
        if canonical not in seen:
            seen.add(canonical)
            validated.append((canonical, port))

    return validated


def proxy_env(proxy_url: str, *, no_proxy: str = "") -> dict[str, str]:
    """Возвращает стандартные переменные окружения прокси в верхнем и нижнем регистре.

    Используется для stdio MCP (`network_mode="egress_proxy"`), Phase 1 сборок
    `EnvironmentConfig` и хостовых `git`-операций.
    """

    cleaned = proxy_url.strip()
    if not cleaned:
        raise ValueError("proxy_url не должен быть пустым")
    return {
        "HTTP_PROXY": cleaned,
        "HTTPS_PROXY": cleaned,
        "http_proxy": cleaned,
        "https_proxy": cleaned,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def _has_control_chars(value: str, *, allow_htab: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if allow_htab and code == 0x09:
            continue
        if code < 0x20 or code == 0x7F:
            return True
    return False


def _parse_headers(
    header_lines: Sequence[bytes],
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    headers: list[tuple[str, str]] = []
    proxy_auth: str | None = None
    for raw_line in header_lines:
        if b"\r" in raw_line or b"\n" in raw_line:
            raise _BadRequestError("invalid_header_line")
        line = raw_line.decode("latin-1")
        if not line or line[0] in (" ", "\t"):
            raise _BadRequestError("obs_fold_not_allowed")
        colon = line.find(":")
        if colon <= 0:
            raise _BadRequestError("malformed_header")
        name = line[:colon]
        if not _TOKEN_RE.match(name):
            raise _BadRequestError("invalid_header_name")
        value = line[colon + 1 :].strip(" \t")
        if _has_control_chars(value, allow_htab=True):
            raise _BadRequestError("invalid_header_value")
        headers.append((name, value))
        if name.lower() == "proxy-authorization" and proxy_auth is None:
            proxy_auth = value
    return tuple(headers), proxy_auth


def _extract_body_framing(headers: Sequence[tuple[str, str]]) -> tuple[int | None, bool]:
    """Проверяет `Content-Length` и `Transfer-Encoding`, защищая от request smuggling."""

    content_lengths: list[int] = []
    transfer_codings: list[str] = []
    for name, value in headers:
        lower = name.lower()
        if lower == "content-length":
            parts = [part.strip() for part in value.split(",")]
            for part in parts:
                if not part or not part.isascii() or not part.isdigit():
                    raise _BadRequestError("invalid_content_length")
                content_lengths.append(int(part))
        elif lower == "transfer-encoding":
            for coding in value.split(","):
                cleaned = coding.strip().lower()
                if cleaned:
                    transfer_codings.append(cleaned)

    if content_lengths and transfer_codings:
        raise _BadRequestError("conflicting_body_framing")
    if transfer_codings:
        if transfer_codings != ["chunked"]:
            raise _BadRequestError("unsupported_transfer_encoding")
        return None, True
    if content_lengths:
        if len(set(content_lengths)) != 1:
            raise _BadRequestError("conflicting_content_length")
        return content_lengths[0], False
    return None, False


def _parse_request_head(raw_head: bytes) -> _ParsedRequest:
    if not raw_head.endswith(b"\r\n\r\n"):
        raise _BadRequestError("incomplete_headers")
    lines = raw_head[:-4].split(b"\r\n")
    if not lines or not lines[0]:
        raise _BadRequestError("empty_request_line")
    if b"\r" in lines[0] or b"\n" in lines[0]:
        raise _BadRequestError("invalid_request_line")
    request_line = lines[0].decode("latin-1")
    parts = request_line.split(" ")
    if len(parts) != 3:
        raise _BadRequestError("malformed_request_line")
    method, target, version = parts
    if version not in _SUPPORTED_HTTP_VERSIONS:
        raise _BadRequestError("unsupported_http_version")
    if method != "CONNECT" and method not in _ALLOWED_HTTP_METHODS:
        raise _BadRequestError("unsupported_method")
    if not target or _has_control_chars(target):
        raise _BadRequestError("invalid_request_target")

    headers, proxy_auth = _parse_headers(lines[1:])
    content_length, is_chunked = _extract_body_framing(headers)
    return _ParsedRequest(
        method=method,
        target=target,
        version=version,
        headers=headers,
        proxy_authorization=proxy_auth,
        content_length=content_length,
        is_chunked=is_chunked,
    )


def _parse_connect_authority(target: str) -> tuple[str, int]:
    if not target or any(ch in target for ch in ("/", "?", "#", "@", " ", "\t", "\r", "\n")):
        raise _BadRequestError("invalid_connect_target")
    if target.startswith("["):
        closing = target.find("]")
        if closing <= 1 or closing + 2 > len(target) or target[closing + 1] != ":":
            raise _BadRequestError("invalid_ipv6_connect_target")
        host = target[1:closing]
        port_str = target[closing + 2 :]
    else:
        if target.count(":") != 1:
            raise _BadRequestError("invalid_connect_authority")
        host, port_str = target.rsplit(":", 1)
    if not host or not port_str.isascii() or not port_str.isdigit():
        raise _BadRequestError("invalid_connect_port")
    port = int(port_str)
    if port < 1 or port > 65535:
        raise _BadRequestError("port_out_of_range")
    return host, port


def _parse_http_target(target: str) -> tuple[str, int, str]:
    if not target or _has_control_chars(target) or " " in target or "\t" in target:
        raise _BadRequestError("invalid_http_target")
    parts = urlsplit(target)
    if parts.scheme.lower() != "http":
        raise _BadRequestError("unsupported_scheme")
    if parts.username is not None or parts.password is not None:
        raise _BadRequestError("userinfo_not_allowed")
    try:
        parsed_port = parts.port
    except ValueError as exc:
        raise _BadRequestError("invalid_port") from exc
    host = parts.hostname
    if not host:
        raise _BadRequestError("missing_host")
    port = 80 if parsed_port is None else parsed_port
    if port < 1 or port > 65535:
        raise _BadRequestError("port_out_of_range")
    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    origin_target = f"{path}?{parts.query}" if parts.query else path
    return host, port, origin_target


def _filter_hop_by_hop(
    headers: Sequence[tuple[str, str]],
    *,
    drop_host: bool = False,
) -> list[tuple[str, str]]:
    """Удаляет стандартные hop-by-hop заголовки и заголовки, указанные в `Connection`."""

    dynamic_hop: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            for token in value.split(","):
                cleaned = token.strip().lower()
                if cleaned and cleaned not in _PROTECTED_FRAMING_HEADERS:
                    dynamic_hop.add(cleaned)
    drop = _HOP_BY_HOP_HEADERS | dynamic_hop
    if drop_host:
        drop = drop | {"host"}
    return [(name, value) for name, value in headers if name.lower() not in drop]


def _format_host_header(host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    if port == 80:
        return formatted_host
    return f"{formatted_host}:{port}"


def _build_error_response(status: str, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body


async def _send_error(writer: asyncio.StreamWriter, status: str, body: bytes) -> None:
    try:
        writer.write(_build_error_response(status, body))
        await writer.drain()
    except (ConnectionError, OSError):
        return


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):
        return


async def _read_header_block(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int,
    timeout_seconds: float,
) -> bytes | None:
    """Читает HTTP-блок заголовков до `\\r\\n\\r\\n` с контролем размера и таймаута."""

    try:
        async with asyncio.timeout(timeout_seconds):
            raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise _BadRequestError("incomplete_headers") from exc
    except asyncio.LimitOverrunError as exc:
        raise _BadRequestError("headers_too_large") from exc
    if len(raw) > max_bytes:
        raise _BadRequestError("headers_too_large")
    return raw


async def _pipe_fixed_length(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    length: int,
    idle_timeout_seconds: float,
) -> None:
    remaining = length
    while remaining > 0:
        async with asyncio.timeout(idle_timeout_seconds):
            chunk = await reader.read(min(remaining, _CHUNK_SIZE))
        if not chunk:
            raise _BodyFramingError("unexpected_eof")
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


async def _pipe_chunked_body(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    idle_timeout_seconds: float,
) -> None:
    while True:
        try:
            async with asyncio.timeout(idle_timeout_seconds):
                size_line = await reader.readuntil(b"\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise _BodyFramingError("invalid_chunk_header") from exc
        if len(size_line) > _MAX_CHUNK_LINE_BYTES:
            raise _BodyFramingError("chunk_header_too_large")
        size_token = size_line[:-2].split(b";", 1)[0].strip()
        if not size_token:
            raise _BodyFramingError("empty_chunk_size")
        try:
            chunk_size = int(size_token, 16)
        except ValueError as exc:
            raise _BodyFramingError("invalid_chunk_size") from exc
        if chunk_size < 0:
            raise _BodyFramingError("negative_chunk_size")

        writer.write(size_line)
        if chunk_size == 0:
            # Читаем опциональные трейлеры до пустой строки CRLF.
            while True:
                try:
                    async with asyncio.timeout(idle_timeout_seconds):
                        trailer_line = await reader.readuntil(b"\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
                    raise _BodyFramingError("invalid_chunk_trailer") from exc
                if len(trailer_line) > _MAX_CHUNK_LINE_BYTES:
                    raise _BodyFramingError("chunk_trailer_too_large")
                writer.write(trailer_line)
                if trailer_line == b"\r\n":
                    await writer.drain()
                    return

        await _pipe_fixed_length(
            reader,
            writer,
            length=chunk_size,
            idle_timeout_seconds=idle_timeout_seconds,
        )
        try:
            async with asyncio.timeout(idle_timeout_seconds):
                crlf = await reader.readexactly(2)
        except asyncio.IncompleteReadError as exc:
            raise _BodyFramingError("missing_chunk_crlf") from exc
        if crlf != b"\r\n":
            raise _BodyFramingError("malformed_chunk_crlf")
        writer.write(crlf)
        await writer.drain()


async def _pipe_until_eof(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    idle_timeout_seconds: float,
) -> None:
    while True:
        async with asyncio.timeout(idle_timeout_seconds):
            chunk = await reader.read(_CHUNK_SIZE)
        if not chunk:
            return
        writer.write(chunk)
        await writer.drain()


def _parse_response_head(
    raw_head: bytes,
) -> tuple[str, int, tuple[tuple[str, str], ...]]:
    if not raw_head.endswith(b"\r\n\r\n"):
        raise _UpstreamProtocolError("incomplete_response_headers")
    lines = raw_head[:-4].split(b"\r\n")
    if not lines or not lines[0]:
        raise _UpstreamProtocolError("empty_status_line")
    status_line = lines[0].decode("latin-1")
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/1."):
        raise _UpstreamProtocolError("malformed_status_line")
    if not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) != 3:
        raise _UpstreamProtocolError("invalid_status_code")
    status_code = int(parts[1])
    try:
        headers, _ = _parse_headers(lines[1:])
    except _BadRequestError as exc:
        raise _UpstreamProtocolError(exc.reason) from exc
    return status_line, status_code, headers


class BerryEgressProxy:
    """Асинхронный HTTP/HTTPS (`CONNECT`) forward-прокси с DNS-pinning и защитой от SSRF."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        policy: EgressPolicy | None = None,
        policy_resolver: PolicyResolver | None = None,
        resolver: HostResolver | None = None,
        dialer: UpstreamDialer | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._default_policy = policy or EgressPolicy()
        self._policy_resolver = policy_resolver
        self._resolver = resolver or default_resolve_host
        self._dialer = dialer or default_dial_upstream
        self._server: asyncio.Server | None = None
        self._bound_address: tuple[str, int] | None = None
        self._client_tasks: set[asyncio.Task[None]] = set()

    @property
    def address(self) -> tuple[str, int] | None:
        """Возвращает `(host, port)`, на котором слушает прокси, либо `None` до старта."""

        return self._bound_address

    @property
    def proxy_url(self) -> str:
        """Возвращает URL прокси вида `http://host:port` после вызова `start()`."""

        if self._bound_address is None:
            raise RuntimeError("BerryEgressProxy не запущен")
        bound_host, bound_port = self._bound_address
        if ":" in bound_host:
            return f"http://[{bound_host}]:{bound_port}"
        return f"http://{bound_host}:{bound_port}"

    async def start(self) -> tuple[str, int]:
        """Запускает TCP-сервер прокси и возвращает фактический `(host, port)`."""

        if self._server is not None and self._bound_address is not None:
            return self._bound_address
        reader_limit = max(self._default_policy.max_header_bytes, 1024)
        server = await asyncio.start_server(
            self._handle_connection,
            self._host,
            self._port,
            limit=reader_limit,
        )
        sockets = server.sockets
        if not sockets:
            server.close()
            await server.wait_closed()
            raise RuntimeError("Не удалось открыть слушающий сокет egress-прокси")
        sockname = sockets[0].getsockname()
        bound_host = str(sockname[0])
        bound_port = int(sockname[1])
        self._server = server
        self._bound_address = (bound_host, bound_port)
        log.info("egress.proxy_started", host=bound_host, port=bound_port)
        return self._bound_address

    async def aclose(self) -> None:
        """Останавливает прокси и корректно закрывает все активные клиентские соединения."""

        server = self._server
        self._server = None
        self._bound_address = None
        if server is None:
            return
        server.close()
        active_tasks = list(self._client_tasks)
        for task in active_tasks:
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        await server.wait_closed()
        log.info("egress.proxy_stopped")

    async def __aenter__(self) -> BerryEgressProxy:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _resolve_policy(self, proxy_authorization: str | None) -> EgressPolicy:
        if self._policy_resolver is None:
            return self._default_policy
        result = self._policy_resolver(proxy_authorization)
        if inspect.isawaitable(result):
            resolved = await result
        else:
            resolved = result
        return self._default_policy if resolved is None else resolved

    async def _dial_pinned(
        self,
        targets: Sequence[tuple[str, int]],
        *,
        timeout_seconds: float,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last_error: OSError | None = None
        async with asyncio.timeout(timeout_seconds):
            for pinned_ip, port in targets:
                try:
                    return await self._dialer(pinned_ip, port)
                except OSError as exc:
                    last_error = exc
        if last_error is not None:
            raise last_error
        raise OSError("Нет провалидированных IP-адресов для подключения")

    async def _handle_connection(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._client_tasks.add(current)
        try:
            await self._serve_single_request(client_reader, client_writer)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("egress.connection_error")
        finally:
            if current is not None:
                self._client_tasks.discard(current)
            await _close_writer(client_writer)

    async def _serve_single_request(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await _read_header_block(
                client_reader,
                max_bytes=self._default_policy.max_header_bytes,
                timeout_seconds=self._default_policy.idle_timeout_seconds,
            )
        except TimeoutError:
            return
        except _BadRequestError as exc:
            log.debug("egress.bad_request", reason=exc.reason)
            await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
            return

        if raw_head is None:
            return

        try:
            request = _parse_request_head(raw_head)
        except _BadRequestError as exc:
            log.debug("egress.bad_request", reason=exc.reason)
            await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
            return

        try:
            policy = await self._resolve_policy(request.proxy_authorization)
        except EgressBlockedError as exc:
            log.warning("egress.blocked", host=exc.host, port=exc.port, reason=exc.reason)
            await _send_error(client_writer, "403 Forbidden", _BODY_FORBIDDEN)
            return

        if len(raw_head) > policy.max_header_bytes:
            log.debug("egress.bad_request", reason="headers_too_large")
            await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
            return

        if request.method == "CONNECT":
            await self._handle_connect(request, policy, client_reader, client_writer)
        else:
            await self._handle_http(request, policy, client_reader, client_writer)

    async def _handle_connect(
        self,
        request: _ParsedRequest,
        policy: EgressPolicy,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            host, port = _parse_connect_authority(request.target)
        except _BadRequestError as exc:
            log.debug("egress.bad_request", reason=exc.reason)
            await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
            return

        try:
            targets = await resolve_and_validate(
                host,
                port,
                policy=policy,
                resolver=self._resolver,
            )
        except EgressBlockedError as exc:
            log.warning("egress.blocked", host=exc.host, port=exc.port, reason=exc.reason)
            await _send_error(client_writer, "403 Forbidden", _BODY_FORBIDDEN)
            return
        except EgressResolutionError as exc:
            log.warning(
                "egress.resolution_failed",
                host=exc.host,
                port=exc.port,
                reason=exc.reason,
            )
            await _send_error(client_writer, "502 Bad Gateway", _BODY_BAD_GATEWAY)
            return

        try:
            upstream_reader, upstream_writer = await self._dial_pinned(
                targets,
                timeout_seconds=policy.connect_timeout_seconds,
            )
        except TimeoutError:
            log.warning("egress.upstream_timeout", host=host, port=port)
            await _send_error(client_writer, "504 Gateway Timeout", _BODY_GATEWAY_TIMEOUT)
            return
        except OSError as exc:
            log.warning(
                "egress.upstream_error",
                host=host,
                port=port,
                error_type=type(exc).__name__,
            )
            await _send_error(client_writer, "502 Bad Gateway", _BODY_BAD_GATEWAY)
            return

        try:
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
            await self._relay_tunnel(
                client_reader,
                client_writer,
                upstream_reader,
                upstream_writer,
                idle_timeout_seconds=policy.idle_timeout_seconds,
            )
        finally:
            await _close_writer(upstream_writer)

    async def _relay_tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
        *,
        idle_timeout_seconds: float,
    ) -> None:
        """Двунаправленная прокачка байтов туннеля с общим `idle_timeout`."""

        loop = asyncio.get_running_loop()
        last_activity = loop.time()

        async def pump(
            src: asyncio.StreamReader,
            dst: asyncio.StreamWriter,
        ) -> None:
            nonlocal last_activity
            while True:
                elapsed = loop.time() - last_activity
                remaining = idle_timeout_seconds - elapsed
                if remaining <= 0:
                    raise TimeoutError
                try:
                    async with asyncio.timeout(remaining):
                        data = await src.read(_CHUNK_SIZE)
                except TimeoutError:
                    if loop.time() - last_activity >= idle_timeout_seconds:
                        raise
                    continue
                if not data:
                    if dst.can_write_eof():
                        try:
                            dst.write_eof()
                        except (ConnectionError, OSError):
                            return
                    return
                last_activity = loop.time()
                dst.write(data)
                await dst.drain()

        c2u = asyncio.create_task(pump(client_reader, upstream_writer))
        u2c = asyncio.create_task(pump(upstream_reader, client_writer))
        tasks = (c2u, u2c)
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            if any(not task.cancelled() and task.exception() is not None for task in done):
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            elif pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle_http(
        self,
        request: _ParsedRequest,
        policy: EgressPolicy,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            host, port, origin_target = _parse_http_target(request.target)
        except _BadRequestError as exc:
            log.debug("egress.bad_request", reason=exc.reason)
            await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
            return

        try:
            targets = await resolve_and_validate(
                host,
                port,
                policy=policy,
                resolver=self._resolver,
            )
        except EgressBlockedError as exc:
            log.warning("egress.blocked", host=exc.host, port=exc.port, reason=exc.reason)
            await _send_error(client_writer, "403 Forbidden", _BODY_FORBIDDEN)
            return
        except EgressResolutionError as exc:
            log.warning(
                "egress.resolution_failed",
                host=exc.host,
                port=exc.port,
                reason=exc.reason,
            )
            await _send_error(client_writer, "502 Bad Gateway", _BODY_BAD_GATEWAY)
            return

        try:
            upstream_reader, upstream_writer = await self._dial_pinned(
                targets,
                timeout_seconds=policy.connect_timeout_seconds,
            )
        except TimeoutError:
            log.warning("egress.upstream_timeout", host=host, port=port)
            await _send_error(client_writer, "504 Gateway Timeout", _BODY_GATEWAY_TIMEOUT)
            return
        except OSError as exc:
            log.warning(
                "egress.upstream_error",
                host=host,
                port=port,
                error_type=type(exc).__name__,
            )
            await _send_error(client_writer, "502 Bad Gateway", _BODY_BAD_GATEWAY)
            return

        headers_sent_to_client = False
        try:
            outbound_headers = _filter_hop_by_hop(request.headers, drop_host=True)
            head_lines = [
                f"{request.method} {origin_target} HTTP/1.1",
                f"Host: {_format_host_header(host, port)}",
                *(f"{name}: {value}" for name, value in outbound_headers),
                "Connection: close",
            ]
            upstream_writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1"))
            await upstream_writer.drain()

            try:
                if request.is_chunked:
                    await _pipe_chunked_body(
                        client_reader,
                        upstream_writer,
                        idle_timeout_seconds=policy.idle_timeout_seconds,
                    )
                elif request.content_length:
                    await _pipe_fixed_length(
                        client_reader,
                        upstream_writer,
                        length=request.content_length,
                        idle_timeout_seconds=policy.idle_timeout_seconds,
                    )
            except _BodyFramingError as exc:
                log.debug("egress.bad_request", reason=exc.reason)
                await _send_error(client_writer, "400 Bad Request", _BODY_BAD_REQUEST)
                return

            # Читаем заголовки ответа апстрима (пропуская промежуточные 1xx).
            info_count = 0
            while True:
                try:
                    raw_resp_head = await _read_header_block(
                        upstream_reader,
                        max_bytes=policy.max_header_bytes,
                        timeout_seconds=policy.idle_timeout_seconds,
                    )
                except _BadRequestError as exc:
                    raise _UpstreamProtocolError(exc.reason) from exc
                if raw_resp_head is None:
                    raise _UpstreamProtocolError("empty_upstream_response")

                status_line, status_code, resp_headers = _parse_response_head(raw_resp_head)
                if 100 <= status_code < 200 and status_code != 101:
                    info_count += 1
                    if info_count > _MAX_INFO_RESPONSES:
                        raise _UpstreamProtocolError("too_many_info_responses")
                    client_writer.write(raw_resp_head)
                    await client_writer.drain()
                    continue
                break

            filtered_resp_headers = _filter_hop_by_hop(resp_headers)
            resp_lines = [
                status_line,
                *(f"{name}: {value}" for name, value in filtered_resp_headers),
                "Connection: close",
            ]
            client_writer.write(("\r\n".join(resp_lines) + "\r\n\r\n").encode("latin-1"))
            await client_writer.drain()
            headers_sent_to_client = True

            if request.method == "HEAD" or status_code in (204, 304):
                return

            try:
                resp_length, resp_chunked = _extract_body_framing(resp_headers)
            except _BadRequestError as exc:
                raise _UpstreamProtocolError(exc.reason) from exc

            if resp_chunked:
                await _pipe_chunked_body(
                    upstream_reader,
                    client_writer,
                    idle_timeout_seconds=policy.idle_timeout_seconds,
                )
            elif resp_length is not None:
                if resp_length > 0:
                    await _pipe_fixed_length(
                        upstream_reader,
                        client_writer,
                        length=resp_length,
                        idle_timeout_seconds=policy.idle_timeout_seconds,
                    )
            else:
                await _pipe_until_eof(
                    upstream_reader,
                    client_writer,
                    idle_timeout_seconds=policy.idle_timeout_seconds,
                )
        except TimeoutError:
            log.warning("egress.upstream_timeout", host=host, port=port)
            if not headers_sent_to_client:
                await _send_error(client_writer, "504 Gateway Timeout", _BODY_GATEWAY_TIMEOUT)
        except (_BodyFramingError, _UpstreamProtocolError, ConnectionError, OSError) as exc:
            log.warning(
                "egress.upstream_error",
                host=host,
                port=port,
                error_type=type(exc).__name__,
            )
            if not headers_sent_to_client:
                await _send_error(client_writer, "502 Bad Gateway", _BODY_BAD_GATEWAY)
        finally:
            await _close_writer(upstream_writer)
