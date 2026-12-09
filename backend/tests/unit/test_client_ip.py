"""Определение источника запроса: X-Forwarded-For справа по trusted_proxy_hops."""

from __future__ import annotations

import pytest
from app.api import deps
from app.api.deps import client_ip
from app.core.config import Settings
from starlette.requests import Request

CLIENT = ("203.0.113.10", 54321)


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/auth/login",
            "headers": raw,
            "client": CLIENT,
        }
    )


def _use_settings(monkeypatch: pytest.MonkeyPatch, *, trust: bool, hops: int = 1) -> None:
    monkeypatch.setattr(
        deps,
        "get_settings",
        lambda: Settings(trust_proxy_headers=trust, trusted_proxy_hops=hops),
    )


def test_forwarded_header_is_ignored_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust=False)

    assert client_ip(_request({"X-Forwarded-For": "198.51.100.7"})) == CLIENT[0]


def test_forwarded_header_extracts_rightmost_hop_against_spoofing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_settings(monkeypatch, trust=True, hops=1)

    # Атакующий подставил 1.2.3.4 слева, прокси дописал реальный IP 198.51.100.7 справа.
    request = _request({"X-Forwarded-For": "1.2.3.4, 198.51.100.7"})

    assert client_ip(request) == "198.51.100.7"


def test_forwarded_header_respects_trusted_proxy_hops(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust=True, hops=2)

    # Два доверенных прокси (CDN + Nginx): реальный клиент — второй элемент с правого края.
    request = _request({"X-Forwarded-For": "9.9.9.9, 198.51.100.7, 10.0.0.1"})

    assert client_ip(request) == "198.51.100.7"


def test_client_address_is_used_without_forwarded_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_settings(monkeypatch, trust=True)

    assert client_ip(_request()) == CLIENT[0]
