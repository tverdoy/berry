"""Фиктивный MCP-сервер: протокол JSON-RPC 2.0, ошибки и отказ без токена.

Адрес сервера проверяется тем же правилом SSRF, что и адрес провайдера моделей:
`validate_provider_base_url` — источник истины, поэтому приватный адрес проходит
только при разрешённых приватных адресах. Обход проверки не хардкодится: тест
проверяет и разрешённый, и запрещённый случаи, а запросы идут по проверенному адресу.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent.sse import iter_sse_frames
from app.agent.urls import validate_provider_base_url
from app.core.config import get_settings
from app.core.errors import ValidationError
from scripts.fake_mcp_server import SESSION_HEADER, create_app

SERVER_URL = "http://127.0.0.1:8003/mcp"
TOKEN = "fake-mcp-token"


@pytest_asyncio.fixture
async def server_url(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Проверенный адрес фиктивного MCP-сервера.

    Приватный адрес проходит проверку SSRF только при разрешённых приватных
    адресах — так же, как адрес настоящего MCP-сервера проекта (D8). Проверка
    `validate_provider_base_url` остаётся источником истины: подменяется только
    разрешение имени, чтобы адрес loopback не зависел от DNS окружения.
    """

    async def resolve_loopback(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", resolve_loopback)
    monkeypatch.setattr(get_settings(), "agent_allow_private_provider_urls", True)
    yield await validate_provider_base_url(SERVER_URL)


def _client(*, token: str | None = None) -> httpx.AsyncClient:
    """Клиент фиктивного MCP-сервера: транспорт без заголовка авторизации."""

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(token=token)),
        base_url="http://fake-mcp",
    )


async def _rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    request_id: int | None = 1,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Отправляет JSON-RPC запрос и возвращает ответ."""

    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    if request_id is not None:
        body["id"] = request_id
    return await client.post("/mcp", json=body, headers=headers)


async def test_private_address_is_rejected_without_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Приватный адрес сервера отклоняется, пока приватные адреса запрещены."""

    async def resolve_loopback(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", resolve_loopback)
    monkeypatch.setattr(get_settings(), "agent_allow_private_provider_urls", False)

    with pytest.raises(ValidationError):
        await validate_provider_base_url(SERVER_URL)


async def test_private_address_passes_when_allowed(server_url: str) -> None:
    """С разрешёнными приватными адресами адрес сервера проверку проходит."""

    assert server_url == SERVER_URL


async def test_initialize_returns_session_and_server_info(server_url: str) -> None:
    """`initialize` выдаёт идентификатор сессии и данные сервера."""

    async with _client() as client:
        response = await client.post(
            server_url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        )

    assert response.status_code == 200
    assert response.headers[SESSION_HEADER].startswith("mcp-session-")
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    assert body["result"]["serverInfo"]["name"] == "berry-fake-mcp"
    assert body["result"]["capabilities"]["tools"] == {"listChanged": False}


async def test_initialized_notification_gets_no_response_body(server_url: str) -> None:
    """Уведомление `notifications/initialized` ответа не содержит."""

    async with _client() as client:
        response = await _rpc(client, "notifications/initialized", request_id=None)

    assert response.status_code == 202
    assert response.content == b""


async def test_tools_list_returns_tool_definitions(server_url: str) -> None:
    """`tools/list` отдаёт описания тулзов с JSON Schema аргументов."""

    async with _client() as client:
        response = await _rpc(client, "tools/list")

    body = response.json()
    tools = body["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["echo", "sum"]
    assert tools[0]["inputSchema"]["required"] == ["text"]
    assert tools[1]["inputSchema"]["required"] == ["a", "b"]


async def test_tools_call_echo_returns_text(server_url: str) -> None:
    """Вызов `echo` возвращает текст в формате MCP."""

    async with _client() as client:
        response = await _rpc(
            client, "tools/call", {"name": "echo", "arguments": {"text": "привет"}}
        )

    result = response.json()["result"]
    assert result["content"] == [{"type": "text", "text": "привет"}]
    assert result["isError"] is False


async def test_tools_call_sum_returns_sum(server_url: str) -> None:
    """Вызов `sum` возвращает сумму чисел."""

    async with _client() as client:
        response = await _rpc(client, "tools/call", {"name": "sum", "arguments": {"a": 2, "b": 3}})

    assert response.json()["result"]["content"] == [{"type": "text", "text": "5"}]


async def test_tools_call_with_bad_arguments_returns_error_result(server_url: str) -> None:
    """Ошибка аргументов возвращается как результат с `isError`, а не как отказ."""

    async with _client() as client:
        response = await _rpc(
            client, "tools/call", {"name": "sum", "arguments": {"a": "x", "b": 3}}
        )

    result = response.json()["result"]
    assert result["isError"] is True
    assert "a" in result["content"][0]["text"]


async def test_unknown_method_returns_json_rpc_error(server_url: str) -> None:
    """Неизвестный метод даёт ошибку JSON-RPC `-32601`."""

    async with _client() as client:
        response = await _rpc(client, "tools/unknown", request_id=7)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 7
    assert body["error"]["code"] == -32601


async def test_response_is_sse_when_client_accepts_only_event_stream(server_url: str) -> None:
    """При `Accept: text/event-stream` ответ приходит потоком SSE."""

    async with _client() as client:
        response = await client.post(
            server_url,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "text/event-stream"},
        )

    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [frame async for frame in iter_sse_frames(response.aiter_bytes())]
    assert len(frames) == 1
    payload = json.loads(frames[0].data)
    assert [tool["name"] for tool in payload["result"]["tools"]] == ["echo", "sum"]


async def test_response_is_json_by_default(server_url: str) -> None:
    """Без `Accept: text/event-stream` ответ — обычный JSON."""

    async with _client() as client:
        response = await _rpc(client, "tools/list")

    assert response.headers["content-type"].startswith("application/json")


async def test_request_without_token_is_rejected(server_url: str) -> None:
    """С настроенным секретом запрос без токена отклоняется с 401."""

    async with _client(token=TOKEN) as client:
        response = await _rpc(client, "tools/list")

    assert response.status_code == 401


async def test_request_with_wrong_token_is_rejected(server_url: str) -> None:
    """С настроенным секретом запрос с чужим токеном отклоняется с 401."""

    async with _client(token=TOKEN) as client:
        response = await _rpc(client, "tools/list", headers={"Authorization": "Bearer wrong"})

    assert response.status_code == 401


async def test_request_with_token_is_accepted(server_url: str) -> None:
    """С настроенным секретом запрос с верным токеном выполняется."""

    async with _client(token=TOKEN) as client:
        response = await _rpc(client, "tools/list", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200
    assert len(response.json()["result"]["tools"]) == 2


async def test_unknown_session_is_rejected(server_url: str) -> None:
    """Запрос с неизвестной сессией отклоняется: клиент должен начать новую."""

    async with _client() as client:
        response = await _rpc(client, "tools/list", headers={SESSION_HEADER: "mcp-session-unknown"})

    assert response.status_code == 404
