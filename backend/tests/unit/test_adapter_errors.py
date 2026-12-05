"""Нормализация ошибок адаптеров: коды причин без ключа и тела запроса."""

from __future__ import annotations

import httpx
import pytest
from app.agent.adapters import TextDelta, create_adapter
from app.agent.errors import ProviderError, ProviderErrorCode
from app.core.errors import ValidationError

from tests.adapter_helpers import API_KEY, BASE_URL, Handler, adapter, collect, request


def _status_handler(status_code: int, body: bytes = b"{}") -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, content=body)

    return handler


@pytest.mark.parametrize(
    ("status_code", "code"),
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
async def test_http_status_is_mapped_to_code(status_code: int, code: ProviderErrorCode) -> None:
    instance = adapter("openai_compatible", _status_handler(status_code))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == code
    assert exc_info.value.status_code == status_code


@pytest.mark.parametrize(
    "body",
    [
        b'{"error": {"message": "maximum context length is 8192 tokens"}}',
        b'{"error": {"code": "context_length_exceeded"}}',
        b"prompt is too long",
    ],
)
async def test_context_limit_is_detected_on_bad_request(body: bytes) -> None:
    instance = adapter("openai_compatible", _status_handler(400, body))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == ProviderErrorCode.CONTEXT_TOO_LARGE


async def test_timeout_is_mapped_to_timeout_code() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    with pytest.raises(ProviderError) as exc_info:
        await collect(adapter("openai_compatible", handler), request())

    assert exc_info.value.code == ProviderErrorCode.TIMEOUT


async def test_connection_error_is_mapped_to_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ProviderError) as exc_info:
        await collect(adapter("openai_compatible", handler), request())

    assert exc_info.value.code == ProviderErrorCode.UNAVAILABLE


async def test_invalid_json_body_is_protocol_error() -> None:
    instance = adapter("openai_compatible", _status_handler(200, b"not-json"))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request(stream=False))

    assert exc_info.value.code == ProviderErrorCode.PROTOCOL


async def test_error_text_contains_neither_key_nor_request_body() -> None:
    secret_text = "секретный текст сообщения"

    def handler(sent: httpx.Request) -> httpx.Response:
        # Провайдер возвращает и ключ, и тело запроса: в ошибку они попадать не должны.
        echo = sent.read().decode()
        payload = f'{{"error": {{"message": "invalid key {API_KEY}", "echo": "{echo}"}}}}'
        return httpx.Response(401, content=payload.encode())

    with pytest.raises(ProviderError) as exc_info:
        await collect(adapter("openai_compatible", handler), request())

    message = str(exc_info.value)
    assert exc_info.value.code == ProviderErrorCode.AUTH
    assert API_KEY not in message
    assert secret_text not in message
    assert "invalid key" not in message
    assert "echo" not in message


async def test_stream_error_does_not_leak_key_or_body() -> None:
    body = (
        f'data: {{"error": {{"message": "invalid key {API_KEY}", "echo": "тело"}}}}\n\n'
    ).encode()

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    with pytest.raises(ProviderError) as exc_info:
        await collect(adapter("openai_compatible", handler), request())

    assert API_KEY not in str(exc_info.value)


async def test_unknown_provider_type_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Неподдерживаемый тип"):
        create_adapter("unknown", base_url=BASE_URL, api_key=API_KEY, timeout_seconds=5)


async def test_successful_call_yields_events_without_error() -> None:
    body = (
        'data: {"choices": [{"delta": {"content": "ок"}, "finish_reason": "stop"}]}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    events = await collect(adapter("openai_compatible", handler), request())

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["ок"]
