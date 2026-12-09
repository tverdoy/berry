"""MCP: клиент JSON-RPC и контракты сервиса stdio-серверов (D8).

Транспорт подменяется: HTTP-проверки идут через фиктивный MCP-сервер
``scripts/fake_mcp_server.py`` (ASGI-транспорт), stdio — через фиктивный процесс
с построчным обменом. Здесь же проверяются правила сервиса: проверка изоляции по
uid, имя переменной окружения и лимиты схемы запроса.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from app.api.routes.mcp_servers import McpServerCreateRequest
from app.core.config import get_settings
from app.core.crypto import encrypt_secret
from app.core.errors import ValidationError
from app.tools.contracts import (
    ExecResult,
    SandboxChannel,
    SandboxProcess,
    SandboxRunInfo,
    ToolRunContext,
)
from app.tools.mcp.client import (
    MCP_ERROR,
    MCP_TIMEOUT,
    MCP_UNAVAILABLE,
    HttpMcpTransport,
    McpClient,
    McpClientError,
    McpTool,
    StdioMcpTransport,
    result_to_text,
    truncate_text,
)
from app.tools.mcp.service import (
    McpToolService,
    SandboxStdioChannel,
    env_aad,
    validate_env_names,
)
from app.tools.models import McpServer
from pydantic import ValidationError as PydanticValidationError
from scripts.fake_mcp_server import create_app


class StubTransport:
    """Подменённый транспорт: заранее заданные ответы и запись вызовов."""

    def __init__(
        self,
        results: dict[str, Any] | None = None,
        *,
        error: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self.results = results or {}
        self.error = error
        self.delay = delay
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.notifications: list[tuple[str, dict[str, Any] | None]] = []
        self.closed = False

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((method, params))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        result: dict[str, Any] | None = self.results.get(method)
        if result is None:
            raise McpClientError(f"Нет ответа на метод {method}", code=MCP_ERROR)
        return result

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.notifications.append((method, params))

    async def aclose(self) -> None:
        self.closed = True


class FakeProcess:
    """Фиктивный процесс MCP-сервера: построчный обмен по заранее заданным ответам."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.written: list[str] = []
        self.closed = False

    async def write_line(self, line: str) -> None:
        self.written.append(line)

    async def read_line(self) -> str:
        if not self._responses:
            # Сервер молчит: вызов должен прерваться по таймауту.
            await asyncio.sleep(3600)
        return self._responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True


class BrokenTransport(httpx.AsyncBaseTransport):
    """Транспорт без соединения: сервер недоступен."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("соединение отклонено", request=request)


def _asgi_transport() -> httpx.AsyncBaseTransport:
    """Транспорт фиктивного MCP-сервера."""

    return httpx.ASGITransport(app=create_app())


async def test_initialize_sends_protocol_and_initialized_notification() -> None:
    """Инициализация передаёт версию протокола `2025-03-26` и подтверждает готовность."""

    transport = StubTransport({"initialize": {"protocolVersion": "2025-03-26"}})
    client = McpClient(transport)

    result = await client.initialize()

    assert result == {"protocolVersion": "2025-03-26"}
    method, params = transport.calls[0]
    assert method == "initialize"
    assert params is not None
    assert params["protocolVersion"] == "2025-03-26"
    assert transport.notifications == [("notifications/initialized", None)]


async def test_list_tools_returns_tool_specs() -> None:
    """Список тулзов сервера приходит описаниями со схемой аргументов."""

    schema = {"type": "object", "properties": {"text": {"type": "string"}}}
    transport = StubTransport(
        {
            "tools/list": {
                "tools": [
                    {"name": "echo", "description": "Эхо", "inputSchema": schema},
                    {"name": "sum"},
                ]
            }
        }
    )
    client = McpClient(transport)

    tools = await client.list_tools()

    assert tools[0] == McpTool(name="echo", description="Эхо", input_schema=schema)
    assert tools[1].name == "sum"
    assert tools[1].input_schema == {"type": "object"}


async def test_call_tool_returns_text_result() -> None:
    """Успешный вызов приводится к тексту без признака ошибки."""

    transport = StubTransport(
        {"tools/call": {"content": [{"type": "text", "text": "привет"}], "isError": False}}
    )
    client = McpClient(transport)

    result = await client.call_tool("echo", {"text": "привет"})

    assert result.content == "привет"
    assert result.is_error is False
    assert result.error_code is None


async def test_call_tool_with_tool_error_is_error_result() -> None:
    """Ошибка исполнения тулза — результат с ошибкой, а не отказ хода."""

    transport = StubTransport(
        {
            "tools/call": {
                "content": [{"type": "text", "text": "аргумент a должен быть числом"}],
                "isError": True,
            }
        }
    )
    client = McpClient(transport)

    result = await client.call_tool("sum", {"a": "x", "b": 3})

    assert result.is_error is True
    assert result.error_code == MCP_ERROR
    assert "должен быть числом" in result.content


async def test_call_tool_with_protocol_error_is_error_result() -> None:
    """Ошибка JSON-RPC сервера возвращается модени как результат с ошибкой."""

    transport = StubTransport(error=McpClientError("Неизвестный метод", code=MCP_ERROR))
    client = McpClient(transport)

    result = await client.call_tool("echo", {"text": "x"})

    assert result.is_error is True
    assert result.error_code == MCP_ERROR
    assert "Неизвестный метод" in result.content


async def test_call_tool_truncates_result_to_limit() -> None:
    """Результат обрезается до ``BERRY_MCP_RESULT_MAX_BYTES``."""

    transport = StubTransport({"tools/call": {"content": [{"type": "text", "text": "x" * 100}]}})
    client = McpClient(transport, max_bytes=10)

    result = await client.call_tool("echo", {})

    assert result.content == "x" * 10


async def test_client_timeout_breaks_the_call() -> None:
    """Сервер без ответа обрывается по таймауту с кодом ``mcp_timeout``."""

    transport = StubTransport({"tools/call": {}}, delay=3600)
    client = McpClient(transport, timeout=0.05)

    result = await client.call_tool("echo", {})

    assert result.is_error is True
    assert result.error_code == MCP_TIMEOUT


async def test_http_transport_keeps_session_id_from_initialize() -> None:
    """Идентификатор сессии сохраняется после ``initialize`` и передаётся дальше."""

    transport = HttpMcpTransport("http://fake-mcp/mcp", transport=_asgi_transport())
    client = McpClient(transport)

    await client.initialize()
    tools = await client.list_tools()

    assert transport.session_id is not None
    assert transport.session_id.startswith("mcp-session-")
    assert [tool.name for tool in tools] == ["echo", "sum"]
    await transport.aclose()


async def test_http_transport_reads_sse_response() -> None:
    """Ответ потоком SSE читается так же, как обычный JSON."""

    transport = HttpMcpTransport(
        "http://fake-mcp/mcp",
        headers={"accept": "text/event-stream"},
        transport=_asgi_transport(),
    )
    client = McpClient(transport)

    tools = await client.list_tools()

    assert [tool.name for tool in tools] == ["echo", "sum"]
    await transport.aclose()


async def test_http_transport_unavailable_on_connection_error() -> None:
    """Недоступный сервер даёт код ``mcp_unavailable``."""

    transport = HttpMcpTransport("http://fake-mcp/mcp", transport=BrokenTransport())
    client = McpClient(transport)

    result = await client.call_tool("echo", {"text": "x"})

    assert result.is_error is True
    assert result.error_code == MCP_UNAVAILABLE


async def test_http_transport_reports_server_error_status() -> None:
    """Ответ сервера с ошибкой 401 даёт код ``mcp_error``."""

    transport = HttpMcpTransport(
        "http://fake-mcp/mcp",
        transport=httpx.ASGITransport(app=create_app(token="secret")),
    )
    client = McpClient(transport)

    result = await client.call_tool("echo", {"text": "x"})

    assert result.is_error is True
    assert result.error_code == MCP_ERROR


async def test_stdio_transport_exchanges_lines() -> None:
    """Обмен по stdio построчный: запрос уходит строкой, ответ читается строкой."""

    process = FakeProcess(
        [json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "echo"}]}})]
    )
    transport = StdioMcpTransport(process)
    client = McpClient(transport)

    tools = await client.list_tools()

    assert [tool.name for tool in tools] == ["echo"]
    sent = json.loads(process.written[0])
    assert sent["method"] == "tools/list"
    assert sent["jsonrpc"] == "2.0"


async def test_stdio_transport_skips_foreign_messages() -> None:
    """Уведомления сервера не путаются с ответом на запрос."""

    process = FakeProcess(
        [
            json.dumps({"jsonrpc": "2.0", "method": "notifications/progress"}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "sum"}]}}),
        ]
    )
    transport = StdioMcpTransport(process)
    client = McpClient(transport)

    tools = await client.list_tools()

    assert [tool.name for tool in tools] == ["sum"]


async def test_stdio_transport_timeout_is_reported() -> None:
    """Молчащий процесс обрывается по таймауту с кодом ``mcp_timeout``."""

    process = FakeProcess([])
    transport = StdioMcpTransport(process, timeout=0.05)
    client = McpClient(transport)

    result = await client.call_tool("echo", {})

    assert result.is_error is True
    assert result.error_code == MCP_TIMEOUT


def test_result_to_text_joins_text_blocks() -> None:
    """Блоки ``content`` склеиваются по строкам."""

    result = {"content": [{"type": "text", "text": "первый"}, {"type": "text", "text": "второй"}]}

    assert result_to_text(result) == "первый\nвторой"


def test_truncate_text_keeps_limit_in_bytes() -> None:
    """Обрезка не разрывает многобайтовый символ."""

    assert truncate_text("ыыы", 4) == "ыы"
    assert truncate_text("короткий", 100) == "короткий"


class StubChannel:
    """Канал подменённого менеджера: обмен с процессом не нужен."""

    async def write_line(self, line: str) -> None:
        return None

    async def read_line(self) -> str:
        return ""

    async def aclose(self) -> None:
        return None


class StubSandbox:
    """Песочница подменена: uid кода агента и вызовы менеджера заданы тестом."""

    def __init__(self, *, agent_uid: int | None) -> None:
        self._agent_uid = agent_uid
        self.exec_calls: list[tuple[str, str | None]] = []
        self.channel_calls: list[tuple[str, str | None]] = []

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        return SandboxRunInfo(
            id=uuid.uuid4(),
            status="running",
            workspace_path="/workspace",
            sandbox_uid=self._agent_uid,
        )

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        self.exec_calls.append((command, user))
        if "stat -c %u" in command:
            # Файл секретов в песочнице создаёт uid MCP-сервера.
            uid = get_settings().sandbox_mcp_uid
            return ExecResult(exit_code=0, stdout=f"{uid}\n")
        return ExecResult(exit_code=0, stdout="")

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        self.channel_calls.append((command, user))
        return StubChannel()

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        raise AssertionError("процесс не должен запускаться")

    async def stop(self, reason: str) -> None:
        return None


def _stdio_server() -> McpServer:
    """Сервер проекта с транспортом stdio."""

    return McpServer(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="local",
        transport="stdio",
        command="server",
        args=[],
        header_names=[],
        env_names=[],
        enabled=True,
        requires_approval=True,
        timeout_seconds=30,
    )


def _tool_ctx() -> ToolRunContext:
    """Контекст хода для вызовов сервиса."""

    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
    )


async def test_stdio_channel_refuses_when_uid_matches_agent_code() -> None:
    """Совпадение uid MCP-сервера с uid кода агента запрещает запуск (D8)."""

    sandbox = StubSandbox(agent_uid=get_settings().sandbox_mcp_uid)
    channel = SandboxStdioChannel(sandbox=sandbox, ctx=_tool_ctx(), server=_stdio_server())

    with pytest.raises(McpClientError) as error:
        await channel.open()

    assert error.value.code == MCP_UNAVAILABLE
    # Проверка идёт до создания каталога и файла секретов.
    assert sandbox.exec_calls == []
    assert sandbox.channel_calls == []


async def test_stdio_channel_refuses_when_agent_uid_is_unknown() -> None:
    """Неизвестный uid кода агента не даёт запустить stdio-сервер."""

    sandbox = StubSandbox(agent_uid=None)
    channel = SandboxStdioChannel(sandbox=sandbox, ctx=_tool_ctx(), server=_stdio_server())

    with pytest.raises(McpClientError) as error:
        await channel.open()

    assert error.value.code == MCP_UNAVAILABLE
    assert sandbox.exec_calls == []


async def test_stdio_channel_prepares_secrets_as_server_uid() -> None:
    """Каталог и файл секретов создаёт воркер от uid MCP-сервера (D8)."""

    sandbox = StubSandbox(agent_uid=1000)
    server = _stdio_server()
    server.encrypted_env = encrypt_secret(
        json.dumps({"TOKEN": "s3cret-value"}), aad=env_aad(server.id)
    )
    channel = SandboxStdioChannel(sandbox=sandbox, ctx=_tool_ctx(), server=server)

    await channel.open()

    # Права root не нужны: файлы принадлежат uid MCP-сервера.
    assert sandbox.exec_calls
    assert all(user == "65534:65534" for _, user in sandbox.exec_calls)
    assert not any("chown" in command for command, _ in sandbox.exec_calls)
    secret_call = next(call for call in sandbox.exec_calls if "cat >" in call[0])
    assert "umask 077" in secret_call[0]
    # Процесс сервера запускается от того же uid, секретов в команде нет.
    assert len(sandbox.channel_calls) == 1
    command, user = sandbox.channel_calls[0]
    assert user == "65534:65534"
    assert "s3cret-value" not in command


async def test_check_server_for_stdio_without_turn_reports_code() -> None:
    """Проверка stdio-сервера без контекста хода поднимает одноразовый контейнер (v2, D6)."""

    from app.tools.sandbox.driver import CommandResult, DockerSandboxDriver

    class OfflineDockerRunner:
        async def run(self, *_args: Any, **_kwargs: Any) -> CommandResult:
            return CommandResult(
                returncode=1, stdout=b"", stderr=b"cannot connect to the docker daemon"
            )

        async def spawn(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("spawn не вызывается при недоступном демоне")

    driver = DockerSandboxDriver(runner=OfflineDockerRunner())
    service = McpToolService(project_id=uuid.uuid4(), docker_driver=driver)

    result = await service.check_server(_stdio_server())

    assert result.ok is False
    assert result.error_code == MCP_UNAVAILABLE
    assert result.message is not None
    assert result.tools == ()


def test_env_name_is_validated() -> None:
    """Имя переменной окружения проверяется: имя-команда не принимается."""

    validate_env_names({"TOKEN": "value"})

    with pytest.raises(ValidationError):
        validate_env_names({"X; id > /tmp/pwn; Y": "value"})


def test_request_schema_limits_secret_values_and_arguments() -> None:
    """Схема запроса ограничивает размер значений, имя переменной и число аргументов."""

    with pytest.raises(PydanticValidationError):
        McpServerCreateRequest(
            name="сервер",
            transport="http",
            url="https://mcp.example.com/mcp",
            env={"TOKEN": "x" * 5000},
        )
    with pytest.raises(PydanticValidationError):
        McpServerCreateRequest(
            name="сервер",
            transport="http",
            url="https://mcp.example.com/mcp",
            env={"BAD;NAME": "value"},
        )
    with pytest.raises(PydanticValidationError):
        McpServerCreateRequest(
            name="сервер",
            transport="http",
            url="https://mcp.example.com/mcp",
            args=["arg"] * 100,
        )
