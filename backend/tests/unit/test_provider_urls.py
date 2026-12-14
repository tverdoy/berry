"""Проверка base URL провайдера: HTTPS и защита от SSRF."""

from __future__ import annotations

import socket
import ssl

import pytest
from app.agent.urls import is_blocked_address, validate_provider_base_url
from app.core.errors import ValidationError

PUBLIC_ADDRESS = "93.184.216.34"


def _resolve_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    async def fake_resolve(host: str) -> list[str]:
        return list(addresses)

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)


async def test_public_https_url_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolve_to(monkeypatch, PUBLIC_ADDRESS)

    assert (
        await validate_provider_base_url("https://api.example.com/v1/")
        == "https://api.example.com/v1"
    )


async def test_http_url_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolve_to(monkeypatch, PUBLIC_ADDRESS)

    with pytest.raises(ValidationError, match="HTTPS"):
        await validate_provider_base_url("http://api.example.com/v1")


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254", "::1", "fd00::1"],
)
async def test_private_addresses_are_rejected(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    _resolve_to(monkeypatch, address)

    with pytest.raises(ValidationError, match="приватную"):
        await validate_provider_base_url("https://provider.internal/v1")


async def test_private_addresses_are_allowed_by_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_to(monkeypatch, "127.0.0.1")

    assert (
        await validate_provider_base_url("https://localhost:11434/v1", allow_private=True)
        == "https://localhost:11434/v1"
    )


async def test_http_url_is_allowed_for_private_address_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_to(monkeypatch, "127.0.0.1")

    assert (
        await validate_provider_base_url("http://localhost:8000/v1/", allow_private=True)
        == "http://localhost:8000/v1"
    )


async def test_http_url_is_rejected_for_public_address_even_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_to(monkeypatch, PUBLIC_ADDRESS)

    with pytest.raises(ValidationError, match="приватных"):
        await validate_provider_base_url("http://api.example.com/v1", allow_private=True)


async def test_http_url_is_rejected_when_host_mixes_private_and_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_to(monkeypatch, "127.0.0.1", PUBLIC_ADDRESS)

    with pytest.raises(ValidationError, match="приватных"):
        await validate_provider_base_url("http://provider.example.com/v1", allow_private=True)


async def test_http_url_with_unresolvable_host_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_resolve(host: str) -> list[str]:
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr("app.agent.urls.resolve_host", failing_resolve)

    with pytest.raises(ValidationError, match="разрешить"):
        await validate_provider_base_url("http://unknown.example/v1", allow_private=True)


async def test_url_with_credentials_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolve_to(monkeypatch, PUBLIC_ADDRESS)

    with pytest.raises(ValidationError, match="учётные данные"):
        await validate_provider_base_url("https://user:pass@api.example.com/v1")


async def test_url_without_host_is_rejected() -> None:
    with pytest.raises(ValidationError, match="имя хоста"):
        await validate_provider_base_url("https:///v1")


async def test_unresolvable_host_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_resolve(host: str) -> list[str]:
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr("app.agent.urls.resolve_host", failing_resolve)

    with pytest.raises(ValidationError, match="разрешить"):
        await validate_provider_base_url("https://unknown.example/v1")


@pytest.mark.parametrize(
    ("address", "blocked"),
    [
        ("127.0.0.1", True),
        ("10.0.0.1", True),
        ("172.16.0.1", True),
        ("192.168.0.1", True),
        ("169.254.1.1", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("100.100.100.200", True),
        ("0.0.0.0", True),
        ("::1", True),
        ("fec0::1", True),
        ("::ffff:169.254.169.254", True),
        ("::ffff:100.64.0.1", True),
        ("93.184.216.34", False),
        ("2606:2800:220:1:248:1893:25c8:1946", False),
    ],
)
def test_blocked_address_detection(address: str, blocked: bool) -> None:
    assert is_blocked_address(address) is blocked


async def test_pinned_ssrf_transport_connects_to_resolved_ip_preserving_host_and_sni(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.agent.urls import PinnedSSRFTransport

    _resolve_to(monkeypatch, PUBLIC_ADDRESS)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    transport = PinnedSSRFTransport(inner=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        resp = await client.get("https://api.example.com/v1/models")

    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0].url.host == PUBLIC_ADDRESS
    assert captured[0].headers["host"] == "api.example.com"
    sni_hostname = captured[0].extensions.get("sni_hostname")
    assert sni_hostname == "api.example.com"
    # anyio ожидает server_hostname типа str: байты роняют TLS-рукопожатие.
    assert isinstance(sni_hostname, str)


async def test_pinned_ssrf_transport_blocks_dns_rebinding_to_cgnat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.agent.urls import PinnedSSRFTransport

    _resolve_to(monkeypatch, "100.100.100.200")
    transport = PinnedSSRFTransport(inner=httpx.MockTransport(lambda req: httpx.Response(200)))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValidationError, match="приватную"):
            await client.get("https://rebind.example.com/v1/models")


# --- Task 2.1: валидация, политика адресов и маскирование Proxy URL ---


@pytest.mark.parametrize(
    ("address", "blocked"),
    [
        # Разрешены: публичные, RFC1918, IPv6 ULA, loopback, CGNAT/Tailscale.
        ("93.184.216.34", False),
        ("2606:2800:220:1:248:1893:25c8:1946", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("10.0.0.5", False),
        ("172.16.10.2", False),
        ("192.168.1.50", False),
        ("100.64.0.1", False),
        ("100.100.100.199", False),
        ("fc00::1", False),
        ("fd00::1", False),
        # Заблокированы: link-local, cloud metadata, site-local, multicast, unspecified, reserved.
        ("169.254.169.254", True),
        ("169.254.1.1", True),
        ("::ffff:169.254.169.254", True),
        ("fe80::1", True),
        ("100.100.100.200", True),
        ("::ffff:100.100.100.200", True),
        ("fd00:ec2::254", True),
        ("fec0::1", True),
        ("224.0.0.1", True),
        ("ff02::1", True),
        ("0.0.0.0", True),
        ("0.1.2.3", True),
        ("::", True),
        ("240.0.0.1", True),
        ("255.255.255.255", True),
        ("::ffff:240.0.0.1", True),
    ],
)
def test_blocked_proxy_address_detection(address: str, blocked: bool) -> None:
    from app.agent.urls import is_blocked_proxy_address

    assert is_blocked_proxy_address(address) is blocked


@pytest.mark.parametrize(
    ("raw_url", "resolved_ip", "expected"),
    [
        ("http://127.0.0.1:8080/", "127.0.0.1", "http://127.0.0.1:8080"),
        ("HTTPS://Proxy.Internal:8443", "10.0.0.5", "https://proxy.internal:8443"),
        ("socks5://user:pass@127.0.0.1:1080", "127.0.0.1", "socks5://user:pass@127.0.0.1:1080"),
        ("socks5://[::1]:1080/", "::1", "socks5://[::1]:1080"),
        (
            "http://tailscale-proxy.internal:3128",
            "100.64.12.3",
            "http://tailscale-proxy.internal:3128",
        ),
        ("https://proxy.example.com", PUBLIC_ADDRESS, "https://proxy.example.com"),
    ],
)
async def test_validate_provider_proxy_url_accepts_valid_urls(
    monkeypatch: pytest.MonkeyPatch,
    raw_url: str,
    resolved_ip: str,
    expected: str,
) -> None:
    from app.agent.urls import validate_provider_proxy_url

    _resolve_to(monkeypatch, resolved_ip)
    assert await validate_provider_proxy_url(raw_url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://proxy.example.com:21",
        "socks4://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
        "http:///no-host",
        "http://proxy.example.com:0",
        "http://proxy.example.com:70000",
        "http://proxy.example.com:notaport",
        "http://proxy.example.com:8080/path",
        "http://proxy.example.com:8080?foo=bar",
        "http://proxy.example.com:8080#frag",
        "http://proxy.example.com:8080\r\nX-Injected: 1",
    ],
)
async def test_validate_provider_proxy_url_rejects_malformed_urls(bad_url: str) -> None:
    from app.agent.urls import validate_provider_proxy_url

    with pytest.raises(ValidationError):
        await validate_provider_proxy_url(bad_url)


@pytest.mark.parametrize(
    ("proxy_url", "resolved_ips"),
    [
        ("http://169.254.169.254:80", [PUBLIC_ADDRESS]),
        ("http://[fe80::1]:8080", [PUBLIC_ADDRESS]),
        ("http://100.100.100.200:8080", [PUBLIC_ADDRESS]),
        ("socks5://[fd00:ec2::254]:1080", [PUBLIC_ADDRESS]),
        ("http://meta.proxy.internal:8080", ["169.254.169.254"]),
        ("http://mixed.proxy.internal:8080", ["10.0.0.5", "169.254.169.254"]),
        ("socks5://meta6.proxy.internal:1080", ["fd00:ec2::254"]),
    ],
)
async def test_validate_provider_proxy_url_rejects_blocked_addresses(
    monkeypatch: pytest.MonkeyPatch,
    proxy_url: str,
    resolved_ips: list[str],
) -> None:
    from app.agent.urls import validate_provider_proxy_url

    _resolve_to(monkeypatch, *resolved_ips)
    with pytest.raises(ValidationError, match="запрещённый"):
        await validate_provider_proxy_url(proxy_url)


async def test_validate_provider_proxy_url_rejects_unresolvable_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agent.urls import validate_provider_proxy_url

    async def failing_resolve(host: str) -> list[str]:
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr("app.agent.urls.resolve_host", failing_resolve)
    with pytest.raises(ValidationError, match="разрешить"):
        await validate_provider_proxy_url("http://unknown-proxy.invalid:8080")


@pytest.mark.parametrize(
    ("proxy_url", "expected_mask"),
    [
        ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
        ("socks5://[::1]:1080", "socks5://[::1]:1080"),
        (
            "socks5://user:supersecret@proxy.example.com:1080",
            "socks5://user:********@proxy.example.com:1080",
        ),
        (
            "http://secret-token@proxy.example.com:8080",
            "http://********@proxy.example.com:8080",
        ),
        (
            "http://secret-token:@proxy.example.com:8080",
            "http://********@proxy.example.com:8080",
        ),
        (
            "http://:onlypass@proxy.example.com:8080",
            "http://********@proxy.example.com:8080",
        ),
        (
            "https://sk-live-0123456789abcdef:pass@proxy.example.com:8443",
            "https://********@proxy.example.com:8443",
        ),
    ],
)
def test_mask_proxy_url(proxy_url: str, expected_mask: str) -> None:
    from app.agent.urls import mask_proxy_url

    assert mask_proxy_url(proxy_url) == expected_mask


# --- Task 2.2: PinnedSSRFTransport через http, https (TLS-in-TLS) и socks5 прокси ---


def _generate_self_signed_cert(
    tmp_path: object,
    hostname: str,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Генерирует пару (server_ctx, client_ctx) с X.509-сертификатом для заданного DNS SAN."""

    import datetime
    import ssl
    from pathlib import Path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    root = Path(str(tmp_path))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = root / f"{hostname}.crt"
    key_path = root / f"{hostname}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert_path), str(key_path))

    client_ctx = ssl.create_default_context(cafile=str(cert_path))
    return server_ctx, client_ctx


async def _pipe_streams(
    reader: object,
    writer: object,
) -> None:
    import asyncio

    assert isinstance(reader, asyncio.StreamReader)
    assert isinstance(writer, asyncio.StreamWriter)
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        if not writer.is_closing():
            writer.close()


async def _start_tls_target_server(
    server_ctx: object,
) -> tuple[object, int, dict[str, object]]:
    import asyncio
    import ssl

    assert isinstance(server_ctx, ssl.SSLContext)
    observed: dict[str, object] = {}

    def _sni_cb(ssl_sock: ssl.SSLObject, server_name: str | None, _ctx: ssl.SSLContext) -> None:
        observed["sni"] = server_name

    server_ctx.sni_callback = _sni_cb

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            observed["request"] = raw.decode("ascii", errors="replace")
            body = b'{"ok": true}'
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=server_ctx)
    port = int(server.sockets[0].getsockname()[1])
    return server, port, observed


async def _start_connect_proxy(
    *,
    proxy_ssl_ctx: object | None = None,
    expected_auth: str | None = None,
) -> tuple[object, int, dict[str, object]]:
    import asyncio
    import base64
    import ssl

    observed: dict[str, object] = {}
    if proxy_ssl_ctx is not None:
        assert isinstance(proxy_ssl_ctx, ssl.SSLContext)

        def _proxy_sni_cb(
            ssl_sock: ssl.SSLObject, server_name: str | None, _ctx: ssl.SSLContext
        ) -> None:
            observed["proxy_sni"] = server_name

        proxy_ssl_ctx.sni_callback = _proxy_sni_cb

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            header_bytes = await reader.readuntil(b"\r\n\r\n")
            lines = header_bytes.decode("ascii", errors="replace").split("\r\n")
            observed["connect_line"] = lines[0]
            headers = {
                k.lower(): v.strip()
                for line in lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }
            observed["headers"] = headers
            if expected_auth is not None:
                expected_header = "Basic " + base64.b64encode(expected_auth.encode()).decode()
                if headers.get("proxy-authorization") != expected_header:
                    writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                    await writer.drain()
                    return
            _method, target, _proto = lines[0].split(" ", 2)
            host, port_s = target.rsplit(":", 1)
            upstream_reader, upstream_writer = await asyncio.open_connection(host, int(port_s))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(
                _pipe_streams(reader, upstream_writer),
                _pipe_streams(upstream_reader, writer),
            )
        finally:
            writer.close()
            if upstream_writer is not None and not upstream_writer.is_closing():
                upstream_writer.close()

    server = await asyncio.start_server(
        handle,
        "127.0.0.1",
        0,
        ssl=proxy_ssl_ctx if isinstance(proxy_ssl_ctx, ssl.SSLContext) else None,
    )
    port = int(server.sockets[0].getsockname()[1])
    return server, port, observed


async def _start_socks5_proxy(
    *, expected_user: str | None = None, expected_pass: str | None = None
) -> tuple[object, int, dict[str, object]]:
    import asyncio
    import ipaddress

    observed: dict[str, object] = {}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            ver, nmethods = await reader.readexactly(2)
            assert ver == 5
            methods = await reader.readexactly(nmethods)
            if expected_user is not None:
                assert 2 in methods
                writer.write(b"\x05\x02")
                await writer.drain()
                auth_ver, ulen = await reader.readexactly(2)
                assert auth_ver == 1
                user = (await reader.readexactly(ulen)).decode("utf-8")
                (plen,) = await reader.readexactly(1)
                password = (await reader.readexactly(plen)).decode("utf-8")
                observed["auth"] = (user, password)
                if user != expected_user or password != expected_pass:
                    writer.write(b"\x01\x01")
                    await writer.drain()
                    return
                writer.write(b"\x01\x00")
                await writer.drain()
            else:
                writer.write(b"\x05\x00")
                await writer.drain()

            ver, cmd, _rsv, atyp = await reader.readexactly(4)
            assert ver == 5
            assert cmd == 1
            observed["atyp"] = atyp
            if atyp == 1:
                host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
            elif atyp == 4:
                host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
            else:
                (dlen,) = await reader.readexactly(1)
                host = (await reader.readexactly(dlen)).decode("ascii")
            port = int.from_bytes(await reader.readexactly(2), "big")
            observed["target"] = (host, port)
            upstream_reader, upstream_writer = await asyncio.open_connection(host, port)
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            await writer.drain()
            await asyncio.gather(
                _pipe_streams(reader, upstream_writer),
                _pipe_streams(upstream_reader, writer),
            )
        finally:
            writer.close()
            if upstream_writer is not None and not upstream_writer.is_closing():
                upstream_writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port, observed


async def test_pinned_ssrf_transport_http_connect_proxy_preserves_target_sni_and_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    import asyncio

    import httpx
    from app.agent.urls import PinnedSSRFTransport

    target_srv_ctx, target_cli_ctx = _generate_self_signed_cert(tmp_path, "api.example")
    target_server, target_port, target_obs = await _start_tls_target_server(target_srv_ctx)
    proxy_server, proxy_port, proxy_obs = await _start_connect_proxy(expected_auth="alice:s3cr3t")
    assert isinstance(target_server, asyncio.AbstractServer)
    assert isinstance(proxy_server, asyncio.AbstractServer)

    async def fake_resolve(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    try:
        transport = PinnedSSRFTransport(
            allow_private=True,
            proxy_url=f"http://alice:s3cr3t@127.0.0.1:{proxy_port}",
            verify=target_cli_ctx,
        )
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            resp = await client.get(f"https://api.example:{target_port}/v1/models")

        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert proxy_obs["connect_line"] == f"CONNECT 127.0.0.1:{target_port} HTTP/1.1"
        assert target_obs["sni"] == "api.example"
        assert f"host: api.example:{target_port}" in str(target_obs["request"]).lower()
    finally:
        proxy_server.close()
        target_server.close()
        await proxy_server.wait_closed()
        await target_server.wait_closed()


async def test_pinned_ssrf_transport_https_proxy_separates_proxy_and_target_sni(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """TLS-in-TLS: разные сертификаты и SNI для proxy.example и api.example."""

    import asyncio

    import httpx
    from app.agent.urls import PinnedSSRFTransport

    proxy_srv_ctx, proxy_cli_ctx = _generate_self_signed_cert(tmp_path, "proxy.example")
    target_srv_ctx, target_cli_ctx = _generate_self_signed_cert(tmp_path, "api.example")
    target_server, target_port, target_obs = await _start_tls_target_server(target_srv_ctx)
    proxy_server, proxy_port, proxy_obs = await _start_connect_proxy(proxy_ssl_ctx=proxy_srv_ctx)
    assert isinstance(target_server, asyncio.AbstractServer)
    assert isinstance(proxy_server, asyncio.AbstractServer)

    async def fake_resolve(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    try:
        transport = PinnedSSRFTransport(
            allow_private=True,
            proxy_url=f"https://proxy.example:{proxy_port}",
            verify=target_cli_ctx,
            proxy_ssl_context=proxy_cli_ctx,
        )
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            resp = await client.get(f"https://api.example:{target_port}/v1/models")

        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert proxy_obs["proxy_sni"] == "proxy.example"
        assert proxy_obs["connect_line"] == f"CONNECT 127.0.0.1:{target_port} HTTP/1.1"
        assert target_obs["sni"] == "api.example"
        assert f"host: api.example:{target_port}" in str(target_obs["request"]).lower()
    finally:
        proxy_server.close()
        target_server.close()
        await proxy_server.wait_closed()
        await target_server.wait_closed()


async def test_pinned_ssrf_transport_socks5_proxy_pins_ip_and_verifies_target_sni(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    import asyncio

    import httpx
    from app.agent.urls import PinnedSSRFTransport

    target_srv_ctx, target_cli_ctx = _generate_self_signed_cert(tmp_path, "api.example")
    target_server, target_port, target_obs = await _start_tls_target_server(target_srv_ctx)
    proxy_server, proxy_port, proxy_obs = await _start_socks5_proxy(
        expected_user="bob", expected_pass="p@ss"
    )
    assert isinstance(target_server, asyncio.AbstractServer)
    assert isinstance(proxy_server, asyncio.AbstractServer)

    async def fake_resolve(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    try:
        transport = PinnedSSRFTransport(
            allow_private=True,
            proxy_url=f"socks5://bob:p%40ss@127.0.0.1:{proxy_port}",
            verify=target_cli_ctx,
        )
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            resp = await client.get(f"https://api.example:{target_port}/v1/models")

        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert proxy_obs["auth"] == ("bob", "p@ss")
        # ATYP=1 означает IPv4-адрес, а не доменное имя: DNS разрешён локально на сервере berry.
        assert proxy_obs["atyp"] == 1
        assert proxy_obs["target"] == ("127.0.0.1", target_port)
        assert target_obs["sni"] == "api.example"
    finally:
        proxy_server.close()
        target_server.close()
        await proxy_server.wait_closed()
        await target_server.wait_closed()


@pytest.mark.parametrize("proxy_scheme", ["http", "socks5"])
async def test_pinned_ssrf_transport_ipv6_pinning_over_http_and_socks5(
    monkeypatch: pytest.MonkeyPatch,
    proxy_scheme: str,
) -> None:
    """IPv6 целевой адрес (`2606:2800:...`) и IPv6 loopback прокси (`::1`) с корректным SNI."""

    import httpcore
    import httpx
    from app.agent.urls import PinnedSSRFTransport

    target_ipv6 = "2606:2800:220:1:248:1893:25c8:1946"
    sni_seen: list[str | None] = []
    tcp_targets: list[tuple[str, int]] = []
    written_chunks: list[bytes] = []

    class _FakeStream(httpcore.AsyncNetworkStream):
        def __init__(self, responses: list[bytes]) -> None:
            self._responses = list(responses)

        async def read(
            self,
            max_bytes: int,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> bytes:
            if not self._responses:
                return b""
            return self._responses.pop(0)

        async def write(
            self,
            buffer: bytes,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> None:
            written_chunks.append(buffer)

        async def aclose(self) -> None:
            return None

        async def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> httpcore.AsyncNetworkStream:
            sni_seen.append(server_hostname)
            return self

        def get_extra_info(self, info: str) -> object:
            return None

    class _FakeBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109
            local_address: str | None = None,
            socket_options: object = None,
        ) -> httpcore.AsyncNetworkStream:
            tcp_targets.append((host, port))
            http_resp = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
            if proxy_scheme == "http":
                return _FakeStream([b"HTTP/1.1 200 Connection Established\r\n\r\n", http_resp])
            return _FakeStream(
                [
                    b"\x05\x00",
                    b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00",
                    http_resp,
                ]
            )

    async def fake_resolve(host: str) -> list[str]:
        return [target_ipv6]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    port = 8080 if proxy_scheme == "http" else 1080
    transport = PinnedSSRFTransport(
        allow_private=False,
        proxy_url=f"{proxy_scheme}://[::1]:{port}",
        network_backend=_FakeBackend(),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        resp = await client.get("https://api.example.com/v1/models")

    assert resp.status_code == 200
    assert tcp_targets == [("::1", port)]
    assert sni_seen == ["api.example.com"]
    combined = b"".join(written_chunks)
    if proxy_scheme == "socks5":
        import ipaddress

        # SOCKS5 ATYP=4 (IPv6) + 16 байт проверенного IPv6 адреса.
        assert b"\x05\x01\x00\x04" + ipaddress.IPv6Address(target_ipv6).packed in combined
    else:
        assert target_ipv6.encode("ascii") in combined


async def test_pinned_ssrf_transport_blocks_proxy_dns_rebinding_to_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpcore
    import httpx
    from app.agent.urls import PinnedSSRFTransport

    tcp_called = False

    class _NeverConnectBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109
            local_address: str | None = None,
            socket_options: object = None,
        ) -> httpcore.AsyncNetworkStream:
            nonlocal tcp_called
            tcp_called = True
            raise AssertionError("connect_tcp не должен вызываться для запрещённого адреса прокси")

    async def fake_resolve(host: str) -> list[str]:
        if host == "rebind-proxy.example":
            return ["169.254.169.254"]
        return [PUBLIC_ADDRESS]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    transport = PinnedSSRFTransport(
        allow_private=False,
        proxy_url="http://rebind-proxy.example:8080",
        network_backend=_NeverConnectBackend(),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(ValidationError, match="запрещённый"):
            await client.get("https://api.example.com/v1/models")

    assert tcp_called is False


async def test_pinned_ssrf_transport_blocks_private_target_even_with_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpcore
    import httpx
    from app.agent.urls import PinnedSSRFTransport

    tcp_called = False

    class _NeverConnectBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109
            local_address: str | None = None,
            socket_options: object = None,
        ) -> httpcore.AsyncNetworkStream:
            nonlocal tcp_called
            tcp_called = True
            raise AssertionError("прокси не должен вызываться для заблокированного base_url")

    async def fake_resolve(host: str) -> list[str]:
        return ["10.0.0.5"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
    transport = PinnedSSRFTransport(
        allow_private=False,
        proxy_url="http://127.0.0.1:8080",
        network_backend=_NeverConnectBackend(),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(ValidationError, match="приватную"):
            await client.get("https://internal.provider/v1/models")

    assert tcp_called is False
