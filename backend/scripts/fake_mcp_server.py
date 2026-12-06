"""Фиктивный MCP-сервер: integration, eval и e2e без внешнего MCP (D8).

Запуск (из backend/):

    uv run python scripts/fake_mcp_server.py --port 8003

Сервис говорит по JSON-RPC 2.0 поверх HTTP и совместим с клиентом из D8:
`initialize`, уведомление `notifications/initialized` (без ответа), `tools/list`
и `tools/call`. Ответ — `application/json`; если клиент просит только
`text/event-stream`, ответ приходит потоком SSE. Заголовок `Mcp-Session-Id`
выдаётся при `initialize` и принимается дальше.

Тулзы сервера:

| Тулз | Аргументы | Результат |
|---|---|---|
| `echo` | `text` (строка) | текст аргумента |
| `sum` | `a`, `b` (числа) | сумма чисел |

Результат вызова — в формате MCP: `content: [{type: "text", text: ...}]` и
`isError` для ошибок исполнения. Неизвестный метод — ошибка JSON-RPC `-32601`.

Токен (секрет) проверяется опционально: `--token` или переменная окружения
`BERRY_FAKE_MCP_TOKEN`. Когда он задан, без заголовка
`Authorization: Bearer <токен>` сервер отвечает 401.
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from fastapi.responses import Response as FastAPIResponse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8003
DEFAULT_SERVER_NAME = "berry-fake-mcp"
DEFAULT_SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"
SESSION_HEADER = "Mcp-Session-Id"
CREDENTIAL_ENV = "BERRY_FAKE_MCP_TOKEN"

# Коды ошибок JSON-RPC 2.0.
METHOD_NOT_FOUND = -32601
INVALID_REQUEST = -32600
INVALID_PARAMS = -32602


@dataclass(frozen=True, slots=True)
class Tool:
    """Тулз фиктивного MCP-сервера: имя, описание и JSON Schema аргументов."""

    name: str
    description: str
    input_schema: dict[str, Any]

    def definition(self) -> dict[str, Any]:
        """Описание тулза в формате MCP `tools/list`."""

        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="echo",
        description="Возвращает переданный текст без изменений.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    ),
    Tool(
        name="sum",
        description="Складывает два числа и возвращает сумму.",
        input_schema={
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    ),
)


def _text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    """Результат вызова тулза в формате MCP."""

    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Исполняет тулз сервера: ошибка аргументов возвращается как `isError`."""

    if name == "echo":
        text = arguments.get("text")
        if not isinstance(text, str):
            return _text_result("Аргумент text должен быть строкой", is_error=True)
        return _text_result(text)
    if name == "sum":
        first = arguments.get("a")
        second = arguments.get("b")
        if not isinstance(first, (int, float)) or isinstance(first, bool):
            return _text_result("Аргумент a должен быть числом", is_error=True)
        if not isinstance(second, (int, float)) or isinstance(second, bool):
            return _text_result("Аргумент b должен быть числом", is_error=True)
        return _text_result(str(first + second))
    return _text_result(f"Неизвестный тулз: {name}", is_error=True)


def _result(payload: dict[str, Any], request_id: Any) -> dict[str, Any]:
    """Успешный ответ JSON-RPC."""

    return {"jsonrpc": "2.0", "id": request_id, "result": payload}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """Ошибка JSON-RPC."""

    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def create_app(*, token: str | None = None) -> FastAPI:
    """Приложение фиктивного MCP-сервера.

    `token` — ожидаемый секрет; `None` (или пустая строка) отключает проверку
    заголовка `Authorization`.
    """

    app = FastAPI(
        title="berry fake mcp server",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Встроенная телеметрия FastAPI несовместима с opentelemetry-api 1.46
        # (вызов _logs.get_logger с позиционными аргументами).
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    expected_token = token or os.environ.get(CREDENTIAL_ENV) or None
    sessions: set[str] = set()

    def authorized(authorization: str | None) -> bool:
        """Проверка секрета: токен обязателен, если он настроен."""

        if expected_token is None:
            return True
        if not authorization:
            return False
        scheme, _, value = authorization.partition(" ")
        return scheme.lower() == "bearer" and value.strip() == expected_token

    def wants_sse(accept: str | None) -> bool:
        """Клиент просит поток SSE, если Accept не содержит `application/json`."""

        if not accept:
            return False
        parts = {item.strip() for item in accept.split(",")}
        return "text/event-stream" in parts and "application/json" not in parts

    def respond(payload: dict[str, Any], *, sse: bool, headers: dict[str, str]) -> Response:
        """Ответ JSON-RPC: JSON или SSE в зависимости от запроса клиента."""

        if not sse:
            return JSONResponse(payload, headers=headers)
        body = f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        return FastAPIResponse(
            body,
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache"},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/mcp")
    async def rpc(
        request: Request,
        authorization: str | None = Header(default=None),
        accept: str | None = Header(default=None),
        mcp_session_id: str | None = Header(default=None),
    ) -> Response:
        """Точка входа JSON-RPC 2.0 фиктивного MCP-сервера."""

        if not authorized(authorization):
            return JSONResponse(
                status_code=401,
                content={"error": "unauthorized", "message": "Требуется корректный токен"},
            )
        if mcp_session_id is not None and mcp_session_id not in sessions:
            # Сессия неизвестна: клиент должен начать новую через initialize.
            return JSONResponse(
                status_code=404,
                content={"error": "session_not_found", "message": "Сессия MCP неизвестна"},
            )

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content=_error(None, INVALID_REQUEST, "Тело запроса не содержит JSON"),
            )
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content=_error(None, INVALID_REQUEST, "Тело запроса должно быть объектом"),
            )

        method = str(body.get("method") or "")
        params = body.get("params")
        params = params if isinstance(params, dict) else {}
        request_id = body.get("id")
        is_notification = "id" not in body
        sse = wants_sse(accept)

        if method == "initialize":
            session_id = f"mcp-session-{uuid.uuid4().hex}"
            sessions.add(session_id)
            payload = _result(
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": DEFAULT_SERVER_NAME,
                        "version": DEFAULT_SERVER_VERSION,
                    },
                },
                request_id,
            )
            return respond(payload, sse=sse, headers={SESSION_HEADER: session_id})

        if method == "notifications/initialized":
            # Уведомление: ответа нет, клиенту сообщается 202.
            return FastAPIResponse(status_code=202)

        if method == "tools/list":
            payload = _result({"tools": [tool.definition() for tool in TOOLS]}, request_id)
            return respond(payload, sse=sse, headers={})

        if method == "tools/call":
            name = str(params.get("name") or "")
            arguments = params.get("arguments")
            arguments = arguments if isinstance(arguments, dict) else {}
            payload = _result(_call_tool(name, arguments), request_id)
            return respond(payload, sse=sse, headers={})

        if is_notification:
            # Неизвестное уведомление: ответа нет, ошибка не возвращается.
            return FastAPIResponse(status_code=202)
        payload = _error(request_id, METHOD_NOT_FOUND, f"Неизвестный метод: {method}")
        return respond(payload, sse=sse, headers={})

    return app


def main() -> None:
    """Запуск сервера из командной строки."""

    parser = argparse.ArgumentParser(description="Фиктивный MCP-сервер")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--token",
        default=None,
        help=f"Секрет сервера; по умолчанию берётся из {CREDENTIAL_ENV}",
    )
    args = parser.parse_args()
    uvicorn.run(
        create_app(token=args.token),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
