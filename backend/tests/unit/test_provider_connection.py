"""Проверка подключения к провайдеру: успех или код причины отказа, без значения ключа."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from app.agent.connection import check_connection
from app.agent.errors import ProviderErrorCode

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)


def _transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_successful_check_returns_ok_and_sends_the_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.ok is True
    assert result.error is None
    assert seen[0].url.path == "/v1/models"
    assert seen[0].headers["authorization"] == f"Bearer {API_KEY}"


async def test_anthropic_check_uses_its_own_endpoint_and_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    result = await check_connection(
        provider_type="anthropic",
        base_url="https://api.example.com",
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.ok is True
    # Base URL адаптера anthropic не содержит /v1: путь добавляет адаптер (D5).
    assert seen[0].url.path == "/v1/models"
    assert seen[0].headers["x-api-key"] == API_KEY
    assert "anthropic-version" in seen[0].headers


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, ProviderErrorCode.AUTH),
        (403, ProviderErrorCode.AUTH),
        (429, ProviderErrorCode.RATE_LIMITED),
        (400, ProviderErrorCode.BAD_REQUEST),
        (404, ProviderErrorCode.BAD_REQUEST),
        (500, ProviderErrorCode.UNAVAILABLE),
        (503, ProviderErrorCode.UNAVAILABLE),
    ],
)
async def test_status_codes_are_normalized(status: int, code: ProviderErrorCode) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "nope"})

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.ok is False
    assert result.error == code.value
    assert API_KEY not in str(result)


async def test_non_json_success_is_a_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>proxy</html>")

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.error == ProviderErrorCode.PROTOCOL.value


async def test_json_without_models_list_is_a_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "list"})

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.error == ProviderErrorCode.PROTOCOL.value


async def test_timeout_is_reported_as_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.error == ProviderErrorCode.TIMEOUT.value


class _RecordingLog:
    """Собирает поля структурного лога: значение ключа не должно попадать ни в одно из них."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def info(self, event: str, **fields: object) -> None:
        self.calls.append((event, fields))

    def error(self, event: str, **fields: object) -> None:
        self.calls.append((event, fields))


async def test_logs_do_not_contain_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _RecordingLog()
    monkeypatch.setattr("app.agent.connection.log", recorder)

    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    def accepted(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    failed = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(rejected),
    )
    await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(accepted),
    )

    assert failed.error == ProviderErrorCode.AUTH.value
    assert len(recorder.calls) == 2
    for event, fields in recorder.calls:
        assert API_KEY not in event
        assert API_KEY not in str(fields)


async def test_transport_error_is_reported_as_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    result = await check_connection(
        provider_type="openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        transport=_transport(handler),
    )

    assert result.error == ProviderErrorCode.UNAVAILABLE.value
