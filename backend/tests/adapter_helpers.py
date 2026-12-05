"""Общие помощники тестов адаптеров: подменённый транспорт httpx и сбор событий."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from app.agent.adapters import BaseAdapter, Message, ModelEvent, ModelRequest, create_adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "providers"
API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"

Handler = Callable[[httpx.Request], httpx.Response]


def fixture(name: str) -> bytes:
    """Записанный ответ провайдера."""

    return (FIXTURES / name).read_bytes()


async def chunks(body: bytes, size: int) -> AsyncIterator[bytes]:
    """Отдаёт тело ответа кусками: кадры потока разрезаны по сети."""

    for index in range(0, len(body), size):
        yield body[index : index + size]


def stream_handler(
    body: bytes,
    *,
    chunk_size: int | None = None,
    captured: list[httpx.Request] | None = None,
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        content: Any = body if chunk_size is None else chunks(body, chunk_size)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    return handler


def json_handler(body: bytes, *, captured: list[httpx.Request] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=body)

    return handler


def adapter(provider_type: str, handler: Handler) -> BaseAdapter:
    return create_adapter(
        provider_type,
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=5,
        transport=httpx.MockTransport(handler),
    )


async def collect(adapter_instance: BaseAdapter, request: ModelRequest) -> list[ModelEvent]:
    return [event async for event in adapter_instance.stream(request)]


def request(**overrides: Any) -> ModelRequest:
    base: dict[str, Any] = {
        "model": "gpt-4o-mini",
        "messages": (
            Message.text("system", "Ты помощник"),
            Message.text("user", "Привет"),
        ),
        "max_output_tokens": 4096,
    }
    base.update(overrides)
    return ModelRequest(**base)
