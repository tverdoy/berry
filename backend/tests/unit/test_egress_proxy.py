"""Unit-тесты Berry Egress Proxy (без PostgreSQL и без выхода во внешнюю сеть)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import pytest
from app.core.context import Actor, context_scope
from app.core.logging import clear_log_buffer, log_records
from app.tools.egress_proxy import (
    BerryEgressProxy,
    EgressBlockedError,
    EgressPolicy,
    UpstreamDialer,
    is_domain_allowed,
    is_public_ip,
    proxy_env,
    resolve_and_validate,
)
from app.tools.egress_proxy_main import load_config_from_env, run_proxy

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_ALT = "1.1.1.1"
PUBLIC_IPV6 = "2606:2800:220:1:248:1893:25c8:1946"


@dataclass
class CapturedUpstreamRequest:
    request_line: str
    headers: dict[str, str]
    raw_headers: list[tuple[str, str]]
    body: bytes


@asynccontextmanager
async def _http_echo_server(
    captured: list[CapturedUpstreamRequest],
) -> AsyncIterator[tuple[str, int]]:
    """Локальный HTTP-сервер, записывающий входящие запросы и возвращающий ответ."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head[:-4].split(b"\r\n")
            request_line = lines[0].decode("latin-1")
            raw_headers: list[tuple[str, str]] = []
            headers_map: dict[str, str] = {}
            for line in lines[1:]:
                name, value = line.decode("latin-1").split(":", 1)
                cleaned = value.strip()
                raw_headers.append((name, cleaned))
                headers_map[name.lower()] = cleaned

            body = b""
            if headers_map.get("transfer-encoding", "").lower() == "chunked":
                chunks: list[bytes] = []
                while True:
                    size_line = await reader.readuntil(b"\r\n")
                    size = int(size_line[:-2].split(b";", 1)[0].strip(), 16)
                    if size == 0:
                        await reader.readuntil(b"\r\n")
                        break
                    chunks.append(await reader.readexactly(size))
                    await reader.readexactly(2)
                body = b"".join(chunks)
            elif "content-length" in headers_map:
                length = int(headers_map["content-length"])
                if length > 0:
                    body = await reader.readexactly(length)

            captured.append(
                CapturedUpstreamRequest(
                    request_line=request_line,
                    headers=headers_map,
                    raw_headers=raw_headers,
                    body=body,
                )
            )
            body_text = body.decode("utf-8", "replace")
            host_header = headers_map.get("host", "")
            payload = f"echo:{request_line}|host={host_header}|body={body_text}".encode()
            response = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "X-Upstream-Ok: 1\r\n"
                "Keep-Alive: timeout=5\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii") + payload
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    sockname = server.sockets[0].getsockname()
    try:
        yield str(sockname[0]), int(sockname[1])
    finally:
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def _tcp_echo_server() -> AsyncIterator[tuple[str, int]]:
    """Локальный TCP-эхо сервер для проверки двунаправленного туннеля `CONNECT`."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(b"ECHO:" + data)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    sockname = server.sockets[0].getsockname()
    try:
        yield str(sockname[0]), int(sockname[1])
    finally:
        server.close()
        await server.wait_closed()


def _make_redirecting_dialer(
    target_addr: tuple[str, int],
    recorded_dials: list[tuple[str, int]],
) -> UpstreamDialer:
    """Подменяет TCP-соединение к проверенному публичному IP на локальный тестовый сервер."""

    async def dial(pinned_ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        recorded_dials.append((pinned_ip, port))
        return await asyncio.open_connection(target_addr[0], target_addr[1])

    return dial


async def _send_proxy_request(
    proxy_addr: tuple[str, int],
    raw_request: bytes,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection(proxy_addr[0], proxy_addr[1])
    try:
        writer.write(raw_request)
        await writer.drain()
        raw_response = await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()

    head_bytes, _, body = raw_response.partition(b"\r\n\r\n")
    lines = head_bytes.split(b"\r\n")
    status_code = int(lines[0].decode("latin-1").split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, value = line.decode("latin-1").split(":", 1)
        headers[name.lower()] = value.strip()
    return status_code, headers, body


@pytest.mark.parametrize(
    ("address", "expected_public"),
    [
        (PUBLIC_IP, True),
        ("8.8.8.8", True),
        (PUBLIC_IPV6, True),
        (f"::ffff:{PUBLIC_IP}", True),
        # Cloud metadata и CGNAT.
        ("169.254.169.254", False),
        ("100.100.100.200", False),
        ("100.64.0.1", False),
        ("fd00:ec2::254", False),
        # Loopback и IPv4-mapped IPv6.
        ("127.0.0.1", False),
        ("127.255.255.254", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("::ffff:100.64.0.1", False),
        # LAN / RFC1918 / ULA / link-local / site-local.
        ("10.0.0.1", False),
        ("172.16.0.5", False),
        ("192.168.1.1", False),
        ("fc00::1", False),
        ("fd00::1", False),
        ("fe80::1", False),
        ("fe80::1%eth0", False),
        ("fec0::1", False),
        # Multicast, unspecified, reserved, NAT64.
        ("0.0.0.0", False),
        ("::", False),
        ("224.0.0.1", False),
        ("ff02::1", False),
        ("240.0.0.1", False),
        ("255.255.255.255", False),
        ("64:ff9b::169.254.169.254", False),
    ],
)
def test_is_public_ip(address: str, expected_public: bool) -> None:
    ip = ipaddress.ip_address(address)
    assert is_public_ip(ip) is expected_public


@pytest.mark.parametrize(
    ("host", "allowed", "expected"),
    [
        ("anything.example.com", (), True),
        ("allowed.example.com", ("allowed.example.com", "*.trusted.org"), True),
        ("ALLOWED.EXAMPLE.COM.", ("allowed.example.com", "*.trusted.org"), True),
        ("sub.allowed.example.com", ("allowed.example.com",), False),
        ("api.trusted.org", ("*.trusted.org",), True),
        ("deep.api.trusted.org", ("*.trusted.org",), True),
        ("trusted.org", ("*.trusted.org",), False),
        ("eviltrusted.org", ("*.trusted.org",), False),
        ("trusted.org", (".trusted.org",), True),
        ("api.trusted.org", (".trusted.org",), True),
        ("eviltrusted.org", (".trusted.org",), False),
        ("evil.example.net", ("allowed.example.com", "*.trusted.org"), False),
        ("any.com", ("*.", "."), False),
    ],
)
def test_is_domain_allowed(host: str, allowed: tuple[str, ...], expected: bool) -> None:
    assert is_domain_allowed(host, allowed) is expected


@pytest.mark.parametrize(
    ("http_target", "connect_target"),
    [
        # AWS/GCP metadata.
        ("http://169.254.169.254/latest/meta-data/", "169.254.169.254:80"),
        # Alibaba metadata и CGNAT.
        ("http://100.100.100.200/latest/meta-data/", "100.100.100.200:80"),
        ("http://100.64.0.1/internal", "100.64.0.1:443"),
        # Loopback, localhost, IPv6 loopback и IPv4-mapped IPv6.
        ("http://127.0.0.1/secret", "127.0.0.1:443"),
        ("http://localhost/secret", "localhost:443"),
        ("http://[::1]/secret", "[::1]:443"),
        ("http://[::ffff:127.0.0.1]/secret", "[::ffff:127.0.0.1]:443"),
        ("http://[::ffff:169.254.169.254]/meta", "[::ffff:169.254.169.254]:80"),
        # LAN / ULA / link-local / site-local / AWS IPv6 metadata.
        ("http://10.0.0.1/admin", "10.0.0.1:443"),
        ("http://172.16.0.5/admin", "172.16.0.5:443"),
        ("http://192.168.1.1/admin", "192.168.1.1:443"),
        ("http://[fd00::1]/admin", "[fd00::1]:443"),
        ("http://[fd00:ec2::254]/latest/meta-data/", "[fd00:ec2::254]:80"),
        ("http://[fe80::1]/admin", "[fe80::1]:443"),
        ("http://[fec0::1]/admin", "[fec0::1]:443"),
    ],
)
async def test_proxy_blocks_non_public_targets_http_and_connect(
    http_target: str,
    connect_target: str,
) -> None:
    dial_called = False

    async def forbidden_dialer(
        ip: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        nonlocal dial_called
        dial_called = True
        raise AssertionError(f"Dialer не должен вызываться для {ip}:{port}")

    async with BerryEgressProxy(dialer=forbidden_dialer) as proxy:
        assert proxy.address is not None
        status_http, headers_http, body_http = await _send_proxy_request(
            proxy.address,
            f"GET {http_target} HTTP/1.1\r\nHost: blocked.test\r\n\r\n".encode("ascii"),
        )
        assert status_http == 403
        assert headers_http["content-type"] == "text/plain"
        assert headers_http["connection"] == "close"
        assert body_http == b"Blocked by Berry Egress Proxy\n"

        status_connect, headers_connect, body_connect = await _send_proxy_request(
            proxy.address,
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode("ascii"),
        )
        assert status_connect == 403
        assert headers_connect["content-type"] == "text/plain"
        assert body_connect == b"Blocked by Berry Egress Proxy\n"

    assert not dial_called


async def test_dns_rebinding_dual_record_is_blocked() -> None:
    """Если домен резолвится одновременно в публичный и metadata IP — немедленный 403."""

    async def dual_record_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP, "169.254.169.254"]

    dial_attempts: list[tuple[str, int]] = []

    async def forbidden_dialer(
        ip: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        dial_attempts.append((ip, port))
        raise AssertionError("Нельзя подключаться при наличии непубличного IP в ответе DNS")

    async with BerryEgressProxy(resolver=dual_record_resolver, dialer=forbidden_dialer) as proxy:
        assert proxy.address is not None
        status_http, _, body_http = await _send_proxy_request(
            proxy.address,
            b"GET http://rebind.example.com/ HTTP/1.1\r\nHost: rebind.example.com\r\n\r\n",
        )
        assert status_http == 403
        assert body_http == b"Blocked by Berry Egress Proxy\n"

        status_connect, _, body_connect = await _send_proxy_request(
            proxy.address,
            b"CONNECT rebind.example.com:443 HTTP/1.1\r\nHost: rebind.example.com:443\r\n\r\n",
        )
        assert status_connect == 403
        assert body_connect == b"Blocked by Berry Egress Proxy\n"

    assert dial_attempts == []


async def test_allowed_domains_policy_allows_matching_and_blocks_others() -> None:
    captured: list[CapturedUpstreamRequest] = []
    recorded_dials: list[tuple[str, int]] = []
    resolved_hosts: list[str] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        resolved_hosts.append(host)
        return [PUBLIC_IP]

    policy = EgressPolicy(allowed_domains=("allowed.example.com", "*.trusted.org"))
    async with (
        _http_echo_server(captured) as upstream_addr,
        BerryEgressProxy(
            policy=policy,
            resolver=fake_resolver,
            dialer=_make_redirecting_dialer(upstream_addr, recorded_dials),
        ) as proxy,
    ):
        assert proxy.address is not None

        # Точное совпадение домена проходит.
        status_exact, _, body_exact = await _send_proxy_request(
            proxy.address,
            b"GET http://allowed.example.com/ok HTTP/1.1\r\nHost: allowed.example.com\r\n\r\n",
        )
        assert status_exact == 200
        assert b"echo:GET /ok HTTP/1.1" in body_exact

        # Wildcard поддомен проходит (регистронезависимо).
        status_wild, _, body_wild = await _send_proxy_request(
            proxy.address,
            b"GET http://API.TRUSTED.ORG/v1 HTTP/1.1\r\nHost: API.TRUSTED.ORG\r\n\r\n",
        )
        assert status_wild == 200
        assert b"echo:GET /v1 HTTP/1.1" in body_wild

        # Неразрешённый публичный домен блокируется ещё до DNS-запроса.
        status_evil, _, body_evil = await _send_proxy_request(
            proxy.address,
            b"GET http://evil.example.net/steal HTTP/1.1\r\nHost: evil.example.net\r\n\r\n",
        )
        assert status_evil == 403
        assert body_evil == b"Blocked by Berry Egress Proxy\n"
        assert "evil.example.net" not in resolved_hosts

        # Публичный IP-литерал также отклонён, если не входит в allowed_domains.
        status_ip, _, _ = await _send_proxy_request(
            proxy.address,
            f"GET http://{PUBLIC_IP}/ HTTP/1.1\r\nHost: {PUBLIC_IP}\r\n\r\n".encode("ascii"),
        )
        assert status_ip == 403

    assert recorded_dials == [(PUBLIC_IP, 80), (PUBLIC_IP, 80)]


@pytest.mark.parametrize("blocked_port", [22, 5432, 6379, 8080])
async def test_disallowed_ports_are_blocked(blocked_port: int) -> None:
    async def fake_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    async with BerryEgressProxy(resolver=fake_resolver) as proxy:
        assert proxy.address is not None
        connect_req = (
            f"CONNECT db.example.com:{blocked_port} HTTP/1.1\r\n"
            f"Host: db.example.com:{blocked_port}\r\n\r\n"
        ).encode("ascii")
        status_connect, _, body_connect = await _send_proxy_request(proxy.address, connect_req)
        assert status_connect == 403
        assert body_connect == b"Blocked by Berry Egress Proxy\n"

        http_req = (
            f"GET http://db.example.com:{blocked_port}/ HTTP/1.1\r\n"
            f"Host: db.example.com:{blocked_port}\r\n\r\n"
        ).encode("ascii")
        status_http, _, _ = await _send_proxy_request(proxy.address, http_req)
        assert status_http == 403


async def test_http_get_post_and_hop_by_hop_header_stripping() -> None:
    """Проверяет HTTP GET/POST, DNS-pinning и очистку hop-by-hop заголовков."""

    captured: list[CapturedUpstreamRequest] = []
    recorded_dials: list[tuple[str, int]] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    async with (
        _http_echo_server(captured) as upstream_addr,
        BerryEgressProxy(
            resolver=fake_resolver,
            dialer=_make_redirecting_dialer(upstream_addr, recorded_dials),
        ) as proxy,
    ):
        assert proxy.address is not None

        # 1. GET без Host, но с hop-by-hop заголовками и Proxy-Authorization.
        get_req = (
            b"GET http://service.example.com/items?page=2 HTTP/1.1\r\n"
            b"Proxy-Authorization: Basic c2VjcmV0OnRva2Vu\r\n"
            b"Proxy-Connection: keep-alive\r\n"
            b"Proxy-Authenticate: Basic\r\n"
            b"Keep-Alive: timeout=15\r\n"
            b"TE: trailers\r\n"
            b"Trailers: X-Checksum\r\n"
            b"Upgrade: h2c\r\n"
            b"Connection: keep-alive, X-Custom-Hop\r\n"
            b"X-Custom-Hop: secret-hop-value\r\n"
            b"X-End-To-End: kept\r\n"
            b"\r\n"
        )
        status, resp_headers, body = await _send_proxy_request(proxy.address, get_req)
        assert status == 200
        assert resp_headers["x-upstream-ok"] == "1"
        assert "keep-alive" not in resp_headers
        assert b"echo:GET /items?page=2 HTTP/1.1|host=service.example.com|body=" == body

        # 2. POST с Content-Length.
        post_body = b'{"hello":"world"}'
        post_req = (
            b"POST http://service.example.com/submit HTTP/1.1\r\n"
            b"Host: service.example.com\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(post_body)}\r\n".encode("ascii")
            + b"\r\n"
            + post_body
        )
        status_post, _, body_post = await _send_proxy_request(proxy.address, post_req)
        assert status_post == 200
        assert b'body={"hello":"world"}' in body_post

        # 3. POST с Transfer-Encoding: chunked.
        chunked_req = (
            b"POST http://service.example.com/stream HTTP/1.1\r\n"
            b"Host: service.example.com\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"\r\n"
            b"5\r\nhello\r\n"
            b"6\r\n world\r\n"
            b"0\r\n\r\n"
        )
        status_chunked, _, body_chunked = await _send_proxy_request(proxy.address, chunked_req)
        assert status_chunked == 200
        assert b"body=hello world" in body_chunked

    # Все подключения шли строго по pinned IP, без hostname.
    assert recorded_dials == [(PUBLIC_IP, 80), (PUBLIC_IP, 80), (PUBLIC_IP, 80)]

    first = captured[0]
    assert first.request_line == "GET /items?page=2 HTTP/1.1"
    assert first.headers["host"] == "service.example.com"
    assert first.headers["x-end-to-end"] == "kept"
    for stripped in (
        "proxy-authorization",
        "proxy-connection",
        "proxy-authenticate",
        "keep-alive",
        "te",
        "trailers",
        "upgrade",
        "x-custom-hop",
    ):
        assert stripped not in first.headers


async def test_connect_tunnel_bidirectional_data_via_pinned_ip() -> None:
    """Проверяет HTTPS `CONNECT` туннель с двунаправленным обменом строго по pinned IP."""

    recorded_dials: list[tuple[str, int]] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        assert host == "tunnel.example.com"
        assert port == 443
        return [PUBLIC_IP_ALT]

    async with (
        _tcp_echo_server() as echo_addr,
        BerryEgressProxy(
            resolver=fake_resolver,
            dialer=_make_redirecting_dialer(echo_addr, recorded_dials),
        ) as proxy,
    ):
        assert proxy.address is not None
        reader, writer = await asyncio.open_connection(proxy.address[0], proxy.address[1])
        try:
            writer.write(
                b"CONNECT tunnel.example.com:443 HTTP/1.1\r\n"
                b"Host: tunnel.example.com:443\r\n"
                b"Proxy-Authorization: Basic dXNlcjpwYXNz\r\n"
                b"\r\n"
            )
            await writer.drain()

            status_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            assert status_head == b"HTTP/1.1 200 Connection Established\r\n\r\n"

            # Пробрасываем два сообщения в обе стороны внутри туннеля.
            writer.write(b"ping-1")
            await writer.drain()
            reply1 = await asyncio.wait_for(reader.readexactly(len(b"ECHO:ping-1")), timeout=5.0)
            assert reply1 == b"ECHO:ping-1"

            writer.write(b"ping-2")
            await writer.drain()
            reply2 = await asyncio.wait_for(reader.readexactly(len(b"ECHO:ping-2")), timeout=5.0)
            assert reply2 == b"ECHO:ping-2"
        finally:
            writer.close()
            await writer.wait_closed()

    assert recorded_dials == [(PUBLIC_IP_ALT, 443)]


async def test_per_request_policy_resolver_and_no_secret_in_logs() -> None:
    """Проверяет фабрику политик по `Proxy-Authorization` и отсутствие секретов в логах."""

    captured: list[CapturedUpstreamRequest] = []
    recorded_dials: list[tuple[str, int]] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    def policy_for_auth(proxy_auth: str | None) -> EgressPolicy:
        if proxy_auth == "Basic dG9rZW4tZ2l0aHVi":
            return EgressPolicy(allowed_domains=("api.github.com",))
        raise EgressBlockedError("proxy_auth_required")

    clear_log_buffer()
    with context_scope(
        correlation_id="egress-secret-check",
        actor=Actor(type="system", id="test"),
    ):
        async with (
            _http_echo_server(captured) as upstream_addr,
            BerryEgressProxy(
                policy_resolver=policy_for_auth,
                resolver=fake_resolver,
                dialer=_make_redirecting_dialer(upstream_addr, recorded_dials),
            ) as proxy,
        ):
            assert proxy.address is not None

            # Разрешённый домен по токену проходит; токен не попадает на апстрим.
            ok_status, _, _ = await _send_proxy_request(
                proxy.address,
                (
                    b"GET http://api.github.com/repos?access_token=ghp_supersecret123 HTTP/1.1\r\n"
                    b"Host: api.github.com\r\n"
                    b"Proxy-Authorization: Basic dG9rZW4tZ2l0aHVi\r\n"
                    b"Authorization: Bearer top-secret-bearer-token\r\n"
                    b"\r\n"
                ),
            )
            assert ok_status == 200
            assert "proxy-authorization" not in captured[0].headers

            # Запрещённый домен блокируется и логируется без секретов и query.
            blocked_status, _, _ = await _send_proxy_request(
                proxy.address,
                (
                    b"GET http://blocked.example.net/hook?api_key=my_secret_query_val HTTP/1.1\r\n"
                    b"Host: blocked.example.net\r\n"
                    b"Proxy-Authorization: Basic dG9rZW4tZ2l0aHVi\r\n"
                    b"Authorization: Bearer top-secret-bearer-token\r\n"
                    b"\r\n"
                ),
            )
            assert blocked_status == 403

            # Запрос без валидной Proxy-Authorization блокируется фабрикой.
            no_auth_status, _, _ = await _send_proxy_request(
                proxy.address,
                b"GET http://api.github.com/ HTTP/1.1\r\nHost: api.github.com\r\n\r\n",
            )
            assert no_auth_status == 403

    records = log_records("egress-secret-check")
    blocked_events = [rec for rec in records if rec.get("event") == "egress.blocked"]
    assert len(blocked_events) == 2
    domain_block = blocked_events[0]
    assert domain_block["host"] == "blocked.example.net"
    assert domain_block["port"] == 80
    assert domain_block["reason"] == "domain_not_allowed"

    serialized = str(records)
    assert "dG9rZW4tZ2l0aHVi" not in serialized
    assert "top-secret-bearer-token" not in serialized
    assert "my_secret_query_val" not in serialized
    assert "ghp_supersecret123" not in serialized


async def test_error_status_codes_400_502_504() -> None:
    async def failing_dns_resolver(host: str, port: int) -> list[str]:
        if host == "nxdomain.example.com":
            raise socket.gaierror("name or service not known")
        return [PUBLIC_IP]

    async def flaky_dialer(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if port == 443:
            await asyncio.sleep(1.0)
        raise ConnectionRefusedError("upstream refused")

    policy = EgressPolicy(connect_timeout_seconds=0.05)
    async with BerryEgressProxy(
        policy=policy,
        resolver=failing_dns_resolver,
        dialer=flaky_dialer,
    ) as proxy:
        assert proxy.address is not None

        # 400: некорректный запрос (относительный путь вместо absolute-URI).
        status_rel, _, _ = await _send_proxy_request(
            proxy.address,
            b"GET /relative HTTP/1.1\r\nHost: example.com\r\n\r\n",
        )
        assert status_rel == 400

        # 400: конфликт Content-Length и Transfer-Encoding (защита от smuggling).
        status_smuggle, _, _ = await _send_proxy_request(
            proxy.address,
            (
                b"POST http://example.com/ HTTP/1.1\r\n"
                b"Host: example.com\r\n"
                b"Content-Length: 5\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"\r\n"
            ),
        )
        assert status_smuggle == 400

        # 502: ошибка DNS.
        status_dns, _, _ = await _send_proxy_request(
            proxy.address,
            b"GET http://nxdomain.example.com/ HTTP/1.1\r\nHost: nxdomain.example.com\r\n\r\n",
        )
        assert status_dns == 502

        # 502: апстрим отказал в соединении.
        status_refused, _, _ = await _send_proxy_request(
            proxy.address,
            b"GET http://refused.example.com/ HTTP/1.1\r\nHost: refused.example.com\r\n\r\n",
        )
        assert status_refused == 502

        # 504: таймаут подключения к апстриму.
        status_timeout, _, _ = await _send_proxy_request(
            proxy.address,
            b"CONNECT slow.example.com:443 HTTP/1.1\r\nHost: slow.example.com:443\r\n\r\n",
        )
        assert status_timeout == 504


async def test_allow_private_for_tests_is_false_by_default_and_enables_local_upstream() -> None:
    assert EgressPolicy().allow_private_for_tests is False

    captured: list[CapturedUpstreamRequest] = []
    async with _http_echo_server(captured) as upstream_addr:
        local_policy = EgressPolicy(
            allow_ports=(upstream_addr[1],),
            allow_private_for_tests=True,
        )
        async with BerryEgressProxy(policy=local_policy) as proxy:
            assert proxy.address is not None
            status, _, body = await _send_proxy_request(
                proxy.address,
                f"GET http://127.0.0.1:{upstream_addr[1]}/local HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{upstream_addr[1]}\r\n\r\n".encode("ascii"),
            )
            assert status == 200
            assert b"echo:GET /local HTTP/1.1" in body


async def test_resolve_and_validate_unwraps_public_ipv4_mapped_ipv6() -> None:
    targets = await resolve_and_validate(
        f"[::ffff:{PUBLIC_IP}]",
        443,
        policy=EgressPolicy(),
    )
    assert targets == [(PUBLIC_IP, 443)]

    with pytest.raises(EgressBlockedError) as exc_info:
        await resolve_and_validate("::ffff:127.0.0.1", 443, policy=EgressPolicy())
    assert exc_info.value.reason == "non_public_ip"


def test_proxy_env_helper() -> None:
    env = proxy_env("http://egress-proxy:3128", no_proxy="internal.local")
    assert env == {
        "HTTP_PROXY": "http://egress-proxy:3128",
        "HTTPS_PROXY": "http://egress-proxy:3128",
        "http_proxy": "http://egress-proxy:3128",
        "https_proxy": "http://egress-proxy:3128",
        "NO_PROXY": "internal.local",
        "no_proxy": "internal.local",
    }
    with pytest.raises(ValueError, match="proxy_url"):
        proxy_env("   ")


async def test_cli_config_loading_and_run_proxy_shutdown() -> None:
    bind_host, port, policy = load_config_from_env({})
    assert bind_host == "0.0.0.0"
    assert port == 3128
    assert policy.allowed_domains == ()
    assert policy.allow_ports == (80, 443)
    assert policy.allow_private_for_tests is False

    custom_host, custom_port, custom_policy = load_config_from_env(
        {
            "BERRY_EGRESS_PROXY_BIND_HOST": "127.0.0.1",
            "BERRY_EGRESS_PROXY_PORT": "0",
            "BERRY_EGRESS_PROXY_ALLOWED_DOMAINS": "api.github.com, *.pypi.org, ",
            "BERRY_EGRESS_PROXY_ALLOW_PORTS": "80, 443, 8443",
        }
    )
    assert custom_host == "127.0.0.1"
    assert custom_port == 0
    assert custom_policy.allowed_domains == ("api.github.com", "*.pypi.org")
    assert custom_policy.allow_ports == (80, 443, 8443)

    stop = asyncio.Event()
    task = asyncio.create_task(
        run_proxy(
            stop=stop,
            environ={
                "BERRY_EGRESS_PROXY_BIND_HOST": "127.0.0.1",
                "BERRY_EGRESS_PROXY_PORT": "0",
            },
        )
    )
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5.0)


async def test_connect_tunnel_closes_on_idle_timeout() -> None:
    recorded_dials: list[tuple[str, int]] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    policy = EgressPolicy(idle_timeout_seconds=0.05)
    async with (
        _tcp_echo_server() as echo_addr,
        BerryEgressProxy(
            policy=policy,
            resolver=fake_resolver,
            dialer=_make_redirecting_dialer(echo_addr, recorded_dials),
        ) as proxy,
    ):
        assert proxy.address is not None
        reader, writer = await asyncio.open_connection(proxy.address[0], proxy.address[1])
        try:
            writer.write(
                b"CONNECT idle.example.com:443 HTTP/1.1\r\nHost: idle.example.com:443\r\n\r\n"
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
            assert head == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            eof = await asyncio.wait_for(reader.read(16), timeout=2.0)
            assert eof == b""
        finally:
            writer.close()
            await writer.wait_closed()


async def test_httpx_client_interop_via_proxy_url() -> None:
    """Проверяет совместимость реального клиента `httpx.AsyncClient(proxy=...)`."""

    captured: list[CapturedUpstreamRequest] = []
    recorded_dials: list[tuple[str, int]] = []

    async def fake_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    async with (
        _http_echo_server(captured) as upstream_addr,
        BerryEgressProxy(
            resolver=fake_resolver,
            dialer=_make_redirecting_dialer(upstream_addr, recorded_dials),
        ) as proxy,
    ):
        async with httpx.AsyncClient(proxy=proxy.proxy_url, trust_env=False) as client:
            ok_resp = await client.get("http://interop.example.com/ping?x=1")
            assert ok_resp.status_code == 200
            assert "echo:GET /ping?x=1 HTTP/1.1" in ok_resp.text

            blocked_resp = await client.get("http://169.254.169.254/latest/meta-data/")
            assert blocked_resp.status_code == 403
            assert blocked_resp.text == "Blocked by Berry Egress Proxy\n"

    assert recorded_dials == [(PUBLIC_IP, 80)]
