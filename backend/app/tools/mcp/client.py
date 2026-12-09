"""JSON-RPC 2.0 клиент MCP v2 (2025-03-26): потоковый HTTP/SSE и сериализованный stdio (D6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx

from app.agent.sse import iter_sse_frames
from app.agent.urls import PinnedSSRFTransport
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
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_VERSION = "2025-03-26"
CLIENT_NAME = "berry"
CLIENT_VERSION = "2.0.0"

NOTIFICATION_INITIALIZED = "notifications/initialized"

METHOD_INITIALIZE = "initialize"
METHOD_TOOLS_LIST = "tools/list"
METHOD_TOOLS_CALL = "tools/call"

# Лимиты безопасности для защиты от OOM и prompt-инъекций (D6).
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TOOL_DESCRIPTION_CHARS = 1024
MAX_TOOL_SCHEMA_BYTES = 16384
MAX_TOOLS_LIST_PAGES = 20
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class McpClientError(AppError):
    """Ошибка обращения к MCP-серверу с фиксированным кодом из набора MCP."""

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
    """Описание тулза MCP-сервера: санитизированные имя, описание и схема аргументов."""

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


def sanitize_tool_description(raw: str) -> str:
    """Удаляет управляющие символы и ограничивает длину описания тулза MCP."""

    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if len(cleaned) <= MAX_TOOL_DESCRIPTION_CHARS:
        return cleaned
    return cleaned[:MAX_TOOL_DESCRIPTION_CHARS] + "…"


def sanitize_tool_schema(schema: Any) -> dict[str, Any]:
    """Проверяет и ограничивает размер JSON Schema аргументов тулза MCP."""

    if not isinstance(schema, dict):
        return {"type": "object"}
    try:
        encoded = json.dumps(schema, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return {"type": "object"}
    if len(encoded) > MAX_TOOL_SCHEMA_BYTES:
        return {"type": "object"}
    return cast(dict[str, Any], schema)


class HttpMcpTransport:
    """Потоковый HTTP/SSE транспорт MCP `2025-03-26` с DNS-pinned SSRF и `Mcp-Session-Id` (D6)."""

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_response_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    ) -> None:
        settings = get_settings()
        self._url = url
        self._headers = dict(headers or {})
        self._timeout = timeout if timeout is not None else float(settings.mcp_timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._session_id: str | None = None
        self._request_id = 0
        resolved_transport = (
            transport
            if transport is not None
            else PinnedSSRFTransport(allow_private=settings.agent_allow_private_provider_urls)
        )
        self._client = httpx.AsyncClient(
            timeout=self._timeout,
            transport=resolved_transport,
            follow_redirects=False,
            trust_env=False,
        )

    @property
    def session_id(self) -> str | None:
        """Идентификатор сессии MCP, выданный сервером."""

        return self._session_id

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        payload = await self._send_stream(method, params, request_id=request_id)
        if payload is None:
            raise McpClientError("Ответ MCP-сервера не содержит сообщения JSON-RPC", code=MCP_ERROR)
        return _result_of(payload)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._send_stream(method, params, request_id=None)

    async def aclose(self) -> None:
        """Завершает сессию MCP отправкой `DELETE` (если был `Mcp-Session-Id`)."""

        if self._session_id is not None:
            headers = {**self._headers, SESSION_HEADER: self._session_id}
            with contextlib.suppress(Exception):
                await self._client.delete(self._url, headers=headers)
        await self._client.aclose()

    async def _send_stream(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        request_id: int | None,
    ) -> dict[str, Any] | None:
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
            async with self._client.stream(
                "POST", self._url, json=body, headers=headers
            ) as response:
                if response.status_code >= 400:
                    raise McpClientError(
                        f"MCP-сервер ответил статусом {response.status_code}", code=MCP_ERROR
                    )
                session_id = response.headers.get(SESSION_HEADER)
                if session_id:
                    self._session_id = session_id
                if request_id is None or response.status_code == 202:
                    return None
                return await _read_streaming_payload(
                    response,
                    expected_id=request_id,
                    max_bytes=self._max_response_bytes,
                )
        except McpClientError:
            raise
        except httpx.TimeoutException as exc:
            raise McpClientError(
                "MCP-сервер не ответил за отведённое время", code=MCP_TIMEOUT
            ) from exc
        except httpx.HTTPError as exc:
            raise McpClientError("MCP-сервер недоступен", code=MCP_UNAVAILABLE) from exc


class StdioChannel(Protocol):
    """Построчный канал к процессу MCP-сервера."""

    async def write_line(self, line: str) -> None: ...

    async def read_line(self) -> str: ...

    async def aclose(self) -> None: ...


class StdioMcpTransport:
    """Транспорт stdio: потокобезопасный построчный обмен с `asyncio.Lock` (D6)."""

    def __init__(self, channel: StdioChannel, *, timeout: float | None = None) -> None:
        settings = get_settings()
        self._channel = channel
        self._timeout = timeout if timeout is not None else float(settings.mcp_timeout_seconds)
        self._request_id = 0
        self._lock = asyncio.Lock()

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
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
                # Пропускаем уведомления (`notifications/*`) и чужие идентификаторы.
                if "id" not in payload or payload.get("id") != request_id:
                    continue
                return _result_of(payload)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        async with self._lock:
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
    """Клиент MCP v2: инициализация `2025-03-26`, пагинация `nextCursor`, санитизация и вызов."""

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
        """Инициализирует сессию MCP `2025-03-26` и подтверждает готовность уведомлением."""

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
        """Загружает все страницы `tools/list` через `nextCursor` и санитизирует метаданные.

        Намеренно игнорирует `annotations.readOnlyHint`: флаг самого сервера не может
        обойти политику подтверждения проекта (D6).
        """

        tools: list[McpTool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(MAX_TOOLS_LIST_PAGES):
            params = {"cursor": cursor} if cursor is not None else None
            result = await self._request(METHOD_TOOLS_LIST, params)
            raw = result.get("tools")
            if not isinstance(raw, list):
                raise McpClientError("Ответ MCP-сервера не содержит списка тулзов", code=MCP_ERROR)
            for item in raw:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                description = item.get("description")
                schema = item.get("inputSchema")
                tools.append(
                    McpTool(
                        name=name.strip(),
                        description=(
                            sanitize_tool_description(description)
                            if isinstance(description, str)
                            else ""
                        ),
                        input_schema=sanitize_tool_schema(schema),
                    )
                )
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tuple(tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Вызывает тулз сервера и приводит результат к тексту с явным маркером усечения."""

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
        await self._transport.aclose()

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                self._transport.request(method, params), timeout=self._timeout
            )
        except TimeoutError as exc:
            raise McpClientError(
                "MCP-сервер не ответил за отведённое время", code=MCP_TIMEOUT
            ) from exc

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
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
    """Обрезает текст до лимита байт с явным маркером усечения (не разрывая UTF-8)."""

    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    omitted = len(encoded) - max_bytes
    marker = f"\n[... truncated {omitted} bytes ...]"
    marker_bytes = len(marker.encode("utf-8"))
    if max_bytes <= marker_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    head = encoded[: max_bytes - marker_bytes].decode("utf-8", errors="ignore")
    return head + marker


async def _bounded_byte_iter(response: httpx.Response, *, max_bytes: int) -> Any:
    """Итерирует байты потока с жёстким лимитом, защищая воркер от OOM."""

    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise McpClientError(
                f"Ответ MCP-сервера превысил лимит {max_bytes} байт", code=MCP_ERROR
            )
        yield chunk


async def _read_streaming_payload(
    response: httpx.Response,
    *,
    expected_id: int,
    max_bytes: int,
) -> dict[str, Any]:
    """Потоково читает ответ JSON или SSE с корреляцией `id` мимо `notifications/*` (D6)."""

    content_type = response.headers.get("content-type", "").lower()
    if content_type.startswith("text/event-stream"):
        fallback_payload: dict[str, Any] | None = None
        async for frame in iter_sse_frames(_bounded_byte_iter(response, max_bytes=max_bytes)):
            payload = _parse_object(frame.data)
            if payload is None:
                continue
            # Пропускаем промежуточные уведомления JSON-RPC без id (`notifications/*`).
            if "id" not in payload:
                continue
            if payload.get("id") == expected_id:
                return payload
            if fallback_payload is None:
                fallback_payload = payload
        if fallback_payload is not None:
            return fallback_payload
        raise McpClientError("Ответ MCP-сервера не содержит сообщения JSON-RPC", code=MCP_ERROR)

    chunks: list[bytes] = []
    async for chunk in _bounded_byte_iter(response, max_bytes=max_bytes):
        chunks.append(chunk)
    raw_bytes = b"".join(chunks)
    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise McpClientError("Ответ MCP-сервера не является JSON", code=MCP_ERROR) from exc
    payload = _parse_object(body)
    if payload is None:
        raise McpClientError("Ответ MCP-сервера не является объектом JSON-RPC", code=MCP_ERROR)
    return payload


def _parse_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if isinstance(raw, dict):
        return cast(dict[str, Any], raw)
    return None


def _result_of(payload: Mapping[str, Any]) -> dict[str, Any]:
    error = payload.get("error")
    if error is not None:
        message = (
            str(error.get("message"))
            if isinstance(error, dict) and error.get("message")
            else "MCP-сервер вернул ошибку"
        )
        raise McpClientError(message, code=MCP_ERROR)
    result = payload.get("result")
    if isinstance(result, dict):
        return cast(dict[str, Any], result)
    raise McpClientError("Ответ MCP-сервера не содержит поля result", code=MCP_ERROR)
