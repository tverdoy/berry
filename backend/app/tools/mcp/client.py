"""JSON-RPC 2.0 клиент MCP: транспорты HTTP и stdio (D8).

Клиент собственный: HTTP — поверх `httpx`, stdio — построчный обмен с процессом
сервера. Новых зависимостей нет. Значения секретов в тело запроса, логи и метрики
не попадают: HTTP-сервер получает их заголовками, stdio-сервер — файлом в песочнице.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx

from app.agent.sse import iter_sse_frames
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.tools.contracts import ToolResult

log = get_logger(__name__)

# Фиксированные коды ошибок MCP (спека mcp, раздел «Коды ошибок MCP»).
MCP_ERROR = "mcp_error"
MCP_TIMEOUT = "mcp_timeout"
MCP_UNAVAILABLE = "mcp_unavailable"

JSONRPC_VERSION = "2.0"
# Заголовок идентификатора сессии MCP: сервер выдаёт его в `initialize`.
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_VERSION = "2024-11-05"
CLIENT_NAME = "berry"
CLIENT_VERSION = "1.0.0"

# Уведомление о готовности: ответа сервера не содержит.
NOTIFICATION_INITIALIZED = "notifications/initialized"

# Методы протокола MCP.
METHOD_INITIALIZE = "initialize"
METHOD_TOOLS_LIST = "tools/list"
METHOD_TOOLS_CALL = "tools/call"


class McpClientError(AppError):
    """Ошибка обращения к MCP-серверу с фиксированным кодом из набора MCP.

    Код ошибки — из списка `mcp_unavailable`, `mcp_timeout`, `mcp_error`: по нему
    вызов тулза записывается в состояние хода и возвращается модели.
    """

    status_code = 502
    code = MCP_ERROR
    message = "Ошибка MCP-сервера"

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str = MCP_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.code = code


@dataclass(frozen=True, slots=True)
class McpTool:
    """Описание тулза MCP-сервера: имя, описание и схема аргументов."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object"})


class McpTransport(Protocol):
    """Транспорт MCP: запрос с ответом, уведомление без ответа и закрытие."""

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Выполняет запрос и возвращает объект `result` ответа JSON-RPC."""

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Отправляет уведомление: ответа сервера не содержит."""

    async def aclose(self) -> None:
        """Освобождает ресурсы транспорта."""


class HttpMcpTransport:
    """Транспорт HTTP: JSON-RPC 2.0 поверх POST, ответ JSON или SSE.

    Идентификатор сессии сервер выдаёт в `initialize`; клиент сохраняет его и
    передаёт дальше в заголовке `Mcp-Session-Id` (D8). Таймаут запроса —
    `BERRY_MCP_TIMEOUT_SECONDS`.
    """

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self._url = url
        self._headers = dict(headers or {})
        self._timeout = timeout if timeout is not None else float(settings.mcp_timeout_seconds)
        self._session_id: str | None = None
        self._request_id = 0
        self._client = httpx.AsyncClient(timeout=self._timeout, transport=transport)

    @property
    def session_id(self) -> str | None:
        """Идентификатор сессии MCP, выданный сервером."""

        return self._session_id

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        response = await self._post(method, params, request_id=self._request_id)
        payload = await _read_payload(response)
        return _result_of(payload)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._post(method, params, request_id=None)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        request_id: int | None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
        if params is not None:
            body["params"] = params
        if request_id is not None:
            body["id"] = request_id
        headers: dict[str, str] = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **self._headers,
        }
        if self._session_id is not None:
            headers[SESSION_HEADER] = self._session_id
        try:
            response = await self._client.post(self._url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise McpClientError(
                "MCP-сервер не ответил за отведённое время", code=MCP_TIMEOUT
            ) from exc
        except httpx.HTTPError as exc:
            raise McpClientError("MCP-сервер недоступен", code=MCP_UNAVAILABLE) from exc
        if response.status_code >= 400:
            raise McpClientError(
                f"MCP-сервер ответил статусом {response.status_code}", code=MCP_ERROR
            )
        session_id = response.headers.get(SESSION_HEADER)
        if session_id:
            self._session_id = session_id
        return response


class StdioChannel(Protocol):
    """Построчный канал к процессу MCP-сервера."""

    async def write_line(self, line: str) -> None:
        """Отправляет строку процессу сервера."""

    async def read_line(self) -> str:
        """Читает строку от процесса сервера."""

    async def aclose(self) -> None:
        """Закрывает канал."""


class StdioMcpTransport:
    """Транспорт stdio: сообщения JSON-RPC построчно через канал процесса.

    Сервер отвечает построчно: одно сообщение JSON-RPC — одна строка. Ответы на
    другие запросы и уведомления сервера пропускаются, пока не придёт ответ на
    запрошенный идентификатор.
    """

    def __init__(self, channel: StdioChannel, *, timeout: float | None = None) -> None:
        settings = get_settings()
        self._channel = channel
        self._timeout = timeout if timeout is not None else float(settings.mcp_timeout_seconds)
        self._request_id = 0

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        await self._write(
            {
                "jsonrpc": JSONRPC_VERSION,
                "id": request_id,
                "method": method,
                "params": params if params is not None else {},
            }
        )
        while True:
            payload = await self._read()
            if payload.get("id") != request_id:
                continue
            return _result_of(payload)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._write(
            {
                "jsonrpc": JSONRPC_VERSION,
                "method": method,
                "params": params if params is not None else {},
            }
        )

    async def aclose(self) -> None:
        await self._channel.aclose()

    async def _write(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False)
        try:
            await asyncio.wait_for(self._channel.write_line(line), timeout=self._timeout)
        except TimeoutError as exc:
            raise McpClientError(
                "MCP-сервер не принял сообщение за отведённое время", code=MCP_TIMEOUT
            ) from exc

    async def _read(self) -> dict[str, Any]:
        try:
            line = await asyncio.wait_for(self._channel.read_line(), timeout=self._timeout)
        except TimeoutError as exc:
            raise McpClientError(
                "MCP-сервер не ответил за отведённое время", code=MCP_TIMEOUT
            ) from exc
        payload = _parse_object(line)
        if payload is None:
            raise McpClientError(
                "MCP-сервер вернул сообщение не в формате JSON-RPC", code=MCP_ERROR
            )
        return payload


class McpClient:
    """Клиент MCP: инициализация, список тулзов и вызов тулза (D8).

    Результат вызова приводится к тексту и обрезается до `BERRY_MCP_RESULT_MAX_BYTES`.
    Ошибка сервера, таймаут и недоступность возвращаются модели как результат
    с ошибкой: ход при этом продолжается.
    """

    def __init__(
        self,
        transport: McpTransport,
        *,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> None:
        settings = get_settings()
        self._transport = transport
        self._timeout = timeout if timeout is not None else float(settings.mcp_timeout_seconds)
        self._max_bytes = max_bytes if max_bytes is not None else settings.mcp_result_max_bytes

    async def initialize(self) -> dict[str, Any]:
        """Инициализирует сессию MCP и подтверждает готовность уведомлением."""

        result = await self._request(
            METHOD_INITIALIZE,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
            },
        )
        await self._notify(NOTIFICATION_INITIALIZED)
        return result

    async def list_tools(self) -> tuple[McpTool, ...]:
        """Запрашивает список тулзов сервера."""

        result = await self._request(METHOD_TOOLS_LIST)
        raw = result.get("tools")
        if not isinstance(raw, list):
            raise McpClientError("Ответ MCP-сервера не содержит списка тулзов", code=MCP_ERROR)
        tools: list[McpTool] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = item.get("description")
            schema = item.get("inputSchema")
            tools.append(
                McpTool(
                    name=name,
                    description=description if isinstance(description, str) else "",
                    input_schema=(
                        cast(dict[str, Any], schema)
                        if isinstance(schema, dict)
                        else {"type": "object"}
                    ),
                )
            )
        return tuple(tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Вызывает тулз сервера и приводит результат к тексту."""

        try:
            result = await self._request(METHOD_TOOLS_CALL, {"name": name, "arguments": arguments})
        except McpClientError as exc:
            return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
        text = truncate_text(result_to_text(result), self._max_bytes)
        is_error = bool(result.get("isError"))
        return ToolResult(
            content=text,
            is_error=is_error,
            error_code=MCP_ERROR if is_error else None,
        )

    async def aclose(self) -> None:
        """Освобождает транспорт клиента."""

        await self._transport.aclose()

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Запрос с общим таймаутом вызова."""

        try:
            return await asyncio.wait_for(
                self._transport.request(method, params), timeout=self._timeout
            )
        except TimeoutError as exc:
            raise McpClientError(
                "MCP-сервер не ответил за отведённое время", code=MCP_TIMEOUT
            ) from exc

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Уведомление с общим таймаутом вызова."""

        try:
            await asyncio.wait_for(self._transport.notify(method, params), timeout=self._timeout)
        except TimeoutError as exc:
            raise McpClientError(
                "MCP-сервер не принял сообщение за отведённое время", code=MCP_TIMEOUT
            ) from exc


def result_to_text(result: Mapping[str, Any]) -> str:
    """Приводит результат MCP к тексту: блоки `content` склеиваются по строкам."""

    content = result.get("content")
    parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    if parts:
        return "\n".join(parts)
    return json.dumps(dict(result), ensure_ascii=False)


def truncate_text(text: str, max_bytes: int) -> str:
    """Обрезает текст до лимита байт, не разрывая многобайтовый символ."""

    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


async def _read_payload(response: httpx.Response) -> dict[str, Any]:
    """Читает сообщение JSON-RPC из ответа: обычный JSON или поток SSE."""

    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        async for frame in iter_sse_frames(response.aiter_bytes()):
            payload = _parse_object(frame.data)
            if payload is not None:
                return payload
        raise McpClientError("Ответ MCP-сервера не содержит сообщения JSON-RPC", code=MCP_ERROR)
    try:
        body = response.json()
    except ValueError as exc:
        raise McpClientError("Ответ MCP-сервера не является JSON", code=MCP_ERROR) from exc
    payload = _parse_object(body)
    if payload is None:
        raise McpClientError("Ответ MCP-сервера не является объектом JSON-RPC", code=MCP_ERROR)
    return payload


def _parse_object(raw: object) -> dict[str, Any] | None:
    """Разбирает JSON-объект из строки или уже разобранного значения."""

    value: object = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    return cast(dict[str, Any], value)


def _result_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Достаёт `result` из ответа JSON-RPC или превращает ошибку в исключение."""

    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        text = message if isinstance(message, str) and message else "MCP-сервер вернул ошибку"
        raise McpClientError(text, code=MCP_ERROR)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise McpClientError("Ответ MCP-сервера не содержит результата", code=MCP_ERROR)
    return cast(dict[str, Any], result)
