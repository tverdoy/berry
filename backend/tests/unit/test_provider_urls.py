"""Проверка base URL провайдера: HTTPS и защита от SSRF."""

from __future__ import annotations

import socket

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
    assert captured[0].extensions.get("sni_hostname") == b"api.example.com"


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
