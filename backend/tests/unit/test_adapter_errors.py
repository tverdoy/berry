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


async def test_proxy_auth_failure_maps_to_unavailable_without_leaking_credentials() -> None:
    proxy_secret = "proxy-secret-98765"
    proxy_url = f"http://alice:{proxy_secret}@127.0.0.1:8080"

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ProxyError(f"407 Proxy Authentication Required for {proxy_url}")

    instance = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=5,
        proxy_url=proxy_url,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == ProviderErrorCode.UNAVAILABLE
    assert proxy_secret not in str(exc_info.value)
    assert proxy_url not in str(exc_info.value)


async def test_shared_clients_pool_uses_sha256_fingerprint_and_lru_eviction() -> None:
    from app.agent.adapters.base import (
        _SHARED_CLIENTS,
        MAX_SHARED_CLIENTS,
        _get_shared_client,
        close_shared_clients,
    )

    await close_shared_clients()
    try:
        proxy_secret = "super-secret-proxy-token"
        first_proxy = f"socks5://alice:{proxy_secret}@127.0.0.1:1080"
        c1 = await _get_shared_client(
            allow_private=False,
            connect_timeout=5.0,
            read_timeout=10.0,
            write_timeout=5.0,
            proxy_url=first_proxy,
        )
        c1_again = await _get_shared_client(
            allow_private=False,
            connect_timeout=5.0,
            read_timeout=10.0,
            write_timeout=5.0,
            proxy_url=first_proxy,
        )
        c_direct = await _get_shared_client(
            allow_private=False,
            connect_timeout=5.0,
            read_timeout=10.0,
            write_timeout=5.0,
            proxy_url=None,
        )
        assert c1 is c1_again
        assert c1 is not c_direct
        for key in _SHARED_CLIENTS:
            assert proxy_secret not in str(key)
            assert first_proxy not in str(key)

        # Наполняем пул выше MAX_SHARED_CLIENTS: самый старый клиент вытесняется и закрывается.
        for idx in range(MAX_SHARED_CLIENTS + 2):
            await _get_shared_client(
                allow_private=False,
                connect_timeout=5.0,
                read_timeout=10.0,
                write_timeout=5.0,
                proxy_url=f"http://127.0.0.1:{20000 + idx}",
            )
        assert len(_SHARED_CLIENTS) == MAX_SHARED_CLIENTS
        assert c1.is_closed is True
    finally:
        await close_shared_clients()


async def test_call_model_falls_back_when_proxy_fails() -> None:
    import uuid

    from app.agent.adapters import BaseAdapter, Message
    from app.agent.assignments import ResolvedModel
    from app.agent.loop import Attempt, build_adapter, call_model
    from app.agent.models import ModelProvider, ProviderModel
    from app.agent.providers import provider_proxy_v2_aad, provider_v2_aad
    from app.core.crypto import encrypt_secret, mask_secret

    ws_id = uuid.uuid4()
    p1_id = uuid.uuid4()
    p2_id = uuid.uuid4()
    proxy_url = "socks5://alice:secret-pass@127.0.0.1:1080"

    p1 = ModelProvider(
        id=p1_id,
        workspace_id=ws_id,
        name="ProxiedPrimary",
        type="openai_compatible",
        base_url=BASE_URL,
        encrypted_key=encrypt_secret(
            API_KEY, aad=provider_v2_aad(workspace_id=ws_id, provider_id=p1_id)
        ),
        key_mask=mask_secret(API_KEY),
        encrypted_proxy_url=encrypt_secret(
            proxy_url, aad=provider_proxy_v2_aad(workspace_id=ws_id, provider_id=p1_id)
        ),
        proxy_url_mask="socks5://alice:********@127.0.0.1:1080",
        enabled=True,
    )
    p2 = ModelProvider(
        id=p2_id,
        workspace_id=ws_id,
        name="DirectBackup",
        type="openai_compatible",
        base_url="https://backup.example.com/v1",
        encrypted_key=encrypt_secret(
            API_KEY, aad=provider_v2_aad(workspace_id=ws_id, provider_id=p2_id)
        ),
        key_mask=mask_secret(API_KEY),
        enabled=True,
    )
    m1 = ProviderModel(
        id=uuid.uuid4(),
        provider_id=p1_id,
        model_id="primary-model",
        display_name="Primary",
        context_window=128000,
        max_output_tokens=1024,
        supports_streaming=True,
        supports_tools=False,
        supports_images=False,
        supports_prompt_caching=False,
        supports_extended_thinking=False,
        supports_stream_options=True,
        supports_temperature=True,
        max_tokens_param="max_tokens",
        enabled=True,
    )
    m2 = ProviderModel(
        id=uuid.uuid4(),
        provider_id=p2_id,
        model_id="backup-model",
        display_name="Backup",
        context_window=128000,
        max_output_tokens=1024,
        supports_streaming=True,
        supports_tools=False,
        supports_images=False,
        supports_prompt_caching=False,
        supports_extended_thinking=False,
        supports_stream_options=True,
        supports_temperature=True,
        max_tokens_param="max_tokens",
        enabled=True,
    )

    # Проверяем, что build_adapter пробрасывает расшифрованный proxy_url в AdapterConfig.
    built = build_adapter(ResolvedModel(provider=p1, model=m1))
    assert built._config.proxy_url == proxy_url

    # При отказе прокси первой модели call_model переходит ко второй модели в fallback-цепочке.
    def factory(
        provider_type: str, *, base_url: str, api_key: str, timeout_seconds: float
    ) -> BaseAdapter:
        if base_url == BASE_URL:

            def fail_proxy(_: httpx.Request) -> httpx.Response:
                raise httpx.ProxyError("407 Proxy Authentication Required")

            return create_adapter(
                provider_type,
                base_url=base_url,
                api_key=api_key,
                timeout_seconds=timeout_seconds,
                transport=httpx.MockTransport(fail_proxy),
            )
        ok_body = (
            'data: {"choices": [{"delta": {"content": "резерв"}, "finish_reason": "stop"}]}\n\n'
            "data: [DONE]\n\n"
        ).encode()
        return create_adapter(
            provider_type,
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=ok_body
                )
            ),
        )

    attempts: list[Attempt] = []
    events = [
        event
        async for event in call_model(
            chain=[ResolvedModel(provider=p1, model=m1), ResolvedModel(provider=p2, model=m2)],
            messages=(Message.text("user", "привет"),),
            on_attempt=attempts.append,
            factory=factory,
        )
    ]

    assert [e.text for e in events if isinstance(e, TextDelta)] == ["резерв"]
    assert len(attempts) == 2
    assert attempts[0].result == "error"
    assert attempts[0].error_code == ProviderErrorCode.UNAVAILABLE.value
    assert attempts[1].result == "success"
