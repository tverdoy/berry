"""Определение источника запроса: X-Forwarded-For учитывается только при доверии прокси."""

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


def _use_settings(monkeypatch: pytest.MonkeyPatch, *, trust: bool) -> None:
    monkeypatch.setattr(deps, "get_settings", lambda: Settings(trust_proxy_headers=trust))


def test_forwarded_header_is_ignored_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust=False)

    assert client_ip(_request({"X-Forwarded-For": "198.51.100.7"})) == CLIENT[0]


def test_forwarded_header_is_used_when_proxy_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust=True)

    request = _request({"X-Forwarded-For": "198.51.100.7, 10.0.0.1"})

    assert client_ip(request) == "198.51.100.7"


def test_client_address_is_used_without_forwarded_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_settings(monkeypatch, trust=True)

    assert client_ip(_request()) == CLIENT[0]
