"""Сервис MCP-серверов проекта: обнаружение, вызов, ошибки, секреты и stdio (D8).

HTTP-сервер — фиктивный MCP-сервер из ``scripts/fake_mcp_server.py`` через
ASGI-транспорт. stdio-сервер — подменённый менеджер песочницы: команды выполняются
локально в тестовом каталоге, путь ``/run/berry`` отображается в него, а обмен
идёт через потоки локального процесса сервера.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from app.core.errors import ValidationError
from app.observability.metrics import render_metrics
from app.tools.contracts import (
    MCP_TRANSPORT_HTTP,
    MCP_TRANSPORT_STDIO,
    TOOL_KIND_MCP,
    TOOL_MODE_APPROVAL_REQUIRED,
    ExecResult,
    SandboxProcess,
    SandboxRunInfo,
    ToolBinding,
    ToolRunContext,
    ToolServices,
    ToolSpec,
)
from app.tools.mcp.client import MCP_ERROR, MCP_UNAVAILABLE
from app.tools.mcp.service import (
    McpForbiddenAddressError,
    McpToolService,
    build_tool_name,
    create_server,
    server_env,
    server_headers,
)
from app.tools.models import McpServer
from scripts.fake_mcp_server import create_app
from sqlalchemy.ext.asyncio import AsyncSession

# Фиктивный stdio-сервер: построчный JSON-RPC 2.0.
STDIO_SERVER_SOURCE = """import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Возвращает переданный текст",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
    }
]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    if "id" not in message:
        continue
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "fake-stdio", "version": "1.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        arguments = message.get("params", {}).get("arguments", {})
        result = {
            "content": [{"type": "text", "text": str(arguments.get("text", ""))}],
            "isError": False,
        }
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


# Срок ожидания завершения процесса при закрытии канала, как в настоящем канале.
CHANNEL_CLOSE_TIMEOUT = 5.0

# Сессия хода для проверки кэша stdio-клиента: у вызовов одного хода она общая.
TURN_SESSION_ID = uuid.uuid4()


@dataclass(slots=True)
class ExecCall:
    """Выполненная команда песочницы: команда, пользователь и stdin."""

    command: str
    user: str | None
    stdin: bytes | None


class LocalChannel:
    """Канал подменённого менеджера: потоки локального процесса сервера."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    async def write_line(self, line: str) -> None:
        writer = self._process.stdin
        assert writer is not None
        writer.write(line.encode("utf-8") + b"\n")
        await writer.drain()

    async def read_line(self) -> str:
        reader = self._process.stdout
        assert reader is not None
        raw = await reader.readline()
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    async def aclose(self) -> None:
        writer = self._process.stdin
        if writer is not None:
            writer.close()
        if self._process.returncode is None:
            self._process.terminate()
            # Как в настоящем канале: закрытие дожидается завершения процесса.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._process.wait(), timeout=CHANNEL_CLOSE_TIMEOUT)


class FakeSandbox:
    """Подменённый менеджер песочницы: команды выполняются локально.

    Путь ``/run/berry`` внутри песочницы отображается в тестовый каталог. Файл
    секретов в песочнице создаёт uid MCP-сервера, поэтому локально он принадлежит
    пользователю теста, а ``stat`` отвечает зафиксированным uid. uid кода агента
    и uid MCP-сервера различаются, как в настоящей песочнице.
    """

    def __init__(self, root: Path, *, agent_uid: int = 1000, mcp_uid: int = 65534) -> None:
        self._root = root
        self._agent_uid = agent_uid
        self._mcp_uid = mcp_uid
        self.exec_calls: list[ExecCall] = []
        self.channel_calls: list[tuple[str, str | None]] = []
        self._processes: list[asyncio.subprocess.Process] = []

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        return SandboxRunInfo(
            id=uuid.uuid4(),
            status="running",
            workspace_path=str(self._root),
            sandbox_uid=self._agent_uid,
            container_name="fake-sandbox",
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
        self.exec_calls.append(ExecCall(command=command, user=user, stdin=stdin))
        process = await asyncio.create_subprocess_shell(
            self._prepare(command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate(stdin)
        return ExecResult(
            exit_code=process.returncode if process.returncode is not None else 0,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        raise AssertionError("процесс запускается только через канал")

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> LocalChannel:
        self.channel_calls.append((command, user))
        process = await asyncio.create_subprocess_shell(
            self._prepare(command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._processes.append(process)
        return LocalChannel(process)

    async def stop(self, reason: str) -> None:
        for process in self._processes:
            if process.returncode is None:
                process.terminate()
        self._processes.clear()

    @property
    def processes(self) -> list[asyncio.subprocess.Process]:
        """Запущенные процессы серверов: по ним видно, что прежний ход закрыт."""

        return list(self._processes)

    def _prepare(self, command: str) -> str:
        """Отображает путь песочницы и отвечает за uid владельца файла."""

        prepared = command.replace("/run/berry", str(self._root))
        match = re.search(r"stat -c %u (\S+)", prepared)
        if match is not None:
            # Файл секретов в песочнице создаёт uid MCP-сервера: локально владелец
            # другой, поэтому `stat` отвечает зафиксированным uid.
            return f"echo {self._mcp_uid}"
        return prepared


@pytest_asyncio.fixture
async def sandbox_root(tmp_path: Path) -> AsyncIterator[Path]:
    """Каталог, заменяющий ``/run/berry`` внутри песочницы."""

    root = tmp_path / "run" / "berry"
    root.mkdir(parents=True, exist_ok=True)
    yield root


@pytest_asyncio.fixture
async def fake_sandbox(sandbox_root: Path) -> AsyncIterator[FakeSandbox]:
    """Подменённый менеджер песочницы."""

    sandbox = FakeSandbox(sandbox_root)
    yield sandbox
    await sandbox.stop("тест завершён")


@pytest_asyncio.fixture
async def http_server(db_session: AsyncSession, project_id: uuid.UUID) -> McpServer:
    """HTTP-сервер проекта, указывающий на фиктивный MCP-сервер."""

    row = await create_server(
        db_session,
        project_id=project_id,
        name="fake",
        transport=MCP_TRANSPORT_HTTP,
        url="https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer s3cret-value"},
    )
    await db_session.commit()
    return row


async def test_discovery_lists_tools_with_server_prefix(
    db_session: AsyncSession, project_id: uuid.UUID, http_server: McpServer
) -> None:
    """Тулзы сервера попадают в реестр хода с префиксом ``mcp__<сервер>__``."""

    service = McpToolService(
        project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
    )

    bindings = await service.discover(db_session)

    assert [binding.name for binding in bindings] == [
        "mcp__fake__echo",
        "mcp__fake__sum",
    ]
    spec = bindings[0].spec
    assert spec.kind == TOOL_KIND_MCP
    assert spec.default_mode == TOOL_MODE_APPROVAL_REQUIRED
    assert spec.approval_mandatory is False
    assert spec.requires_sandbox is False
    assert bindings[0].mcp_server_id == http_server.id
    assert bindings[0].mcp_tool_name == "echo"
    await service.aclose()


async def test_call_returns_tool_result(
    db_session: AsyncSession, project_id: uuid.UUID, http_server: McpServer
) -> None:
    """Вызов тулза возвращает текст сервера."""

    service = McpToolService(
        project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
    )
    bindings = await service.discover(db_session)

    result = await service.call(bindings[0], {"text": "привет"}, await _ctx(project_id))

    assert result.content == "привет"
    assert result.is_error is False
    await service.aclose()


async def test_call_with_unknown_tool_returns_error(
    db_session: AsyncSession, project_id: uuid.UUID, http_server: McpServer
) -> None:
    """Ошибка сервера возвращается модени как результат с ошибкой."""

    service = McpToolService(
        project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
    )
    binding = ToolBinding(
        spec=ToolSpec(name="mcp__fake__unknown", description="", kind=TOOL_KIND_MCP),
        mcp_server_id=http_server.id,
        mcp_tool_name="unknown",
    )

    result = await service.call(binding, {}, await _ctx(project_id))

    assert result.is_error is True
    assert result.error_code == MCP_ERROR
    await service.aclose()


async def test_unavailable_server_is_skipped(
    db_session: AsyncSession, project_id: uuid.UUID, http_server: McpServer
) -> None:
    """Недоступный сервер пропускается: его тулзы не предлагаются, ход продолжается."""

    service = McpToolService(project_id=project_id, http_transport=_BrokenTransport())

    bindings = await service.discover(db_session)

    assert bindings == ()
    await service.aclose()


def test_tool_name_is_sanitized_and_suffixed_on_collision() -> None:
    """Имя тулза приводится к безопасному виду, коллизия получает суффикс."""

    used: set[str] = set()

    assert build_tool_name("Фиктивный", "echo", used) == (
        "mcp__" + "_" * len("Фиктивный") + "__echo"
    )
    assert build_tool_name("fake", "echo", used) == "mcp__fake__echo"
    assert build_tool_name("fake", "echo", used) == "mcp__fake__echo_2"
    assert all(len(name) <= 64 for name in used)


async def test_private_address_is_rejected(
    db_session: AsyncSession, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Приватный адрес сервера отклоняется, пока приватные адреса запрещены."""

    async def resolve_loopback(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", resolve_loopback)

    with pytest.raises(McpForbiddenAddressError) as error:
        await create_server(
            db_session,
            project_id=project_id,
            name="local",
            transport=MCP_TRANSPORT_HTTP,
            url="http://127.0.0.1:8003/mcp",
        )

    assert error.value.status_code == 400
    assert error.value.code == "mcp_forbidden_address"


async def test_approval_cannot_be_disabled(db_session: AsyncSession, project_id: uuid.UUID) -> None:
    """Отключение подтверждения для MCP-сервера отклоняется."""

    with pytest.raises(ValidationError):
        await create_server(
            db_session,
            project_id=project_id,
            name="Без подтверждения",
            transport=MCP_TRANSPORT_HTTP,
            url="https://mcp.example.com/mcp",
            requires_approval=False,
        )


async def test_secrets_are_encrypted_and_names_stay_open(
    db_session: AsyncSession, project_id: uuid.UUID
) -> None:
    """Значения секретов лежат в зашифрованном виде, имена открыты."""

    server = await create_server(
        db_session,
        project_id=project_id,
        name="Секретный",
        transport=MCP_TRANSPORT_HTTP,
        url="https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer s3cret-value"},
        env={"TOKEN": "env-s3cret"},
    )

    assert server.header_names == ["Authorization"]
    assert server.env_names == ["TOKEN"]
    assert server.encrypted_headers is not None
    assert "s3cret-value" not in server.encrypted_headers
    assert server.encrypted_env is not None
    assert "env-s3cret" not in server.encrypted_env
    assert server_headers(server) == {"Authorization": "Bearer s3cret-value"}
    assert server_env(server) == {"TOKEN": "env-s3cret"}


async def test_stdio_server_is_called_in_sandbox(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    sandbox_root: Path,
    fake_sandbox: FakeSandbox,
) -> None:
    """stdio-сервер запускается в песочнице и отвечает на вызов тулза."""

    script = sandbox_root.parent / "stdio_server.py"
    script.write_text(STDIO_SERVER_SOURCE, encoding="utf-8")
    await create_server(
        db_session,
        project_id=project_id,
        name="local",
        transport=MCP_TRANSPORT_STDIO,
        command=f"{sys.executable} {script}",
        env={"TOKEN": "env-s3cret"},
    )
    await db_session.commit()
    ctx = await _ctx(project_id, sandbox=fake_sandbox)
    service = McpToolService(project_id=project_id, ctx=ctx)

    bindings = await service.discover(db_session)
    result = await service.call(bindings[0], {"text": "привет"}, ctx)

    assert [binding.name for binding in bindings] == ["mcp__local__echo"]
    # В v2 stdio MCP живёт в собственном выделенном контейнере и не зависит от песочницы хода (D6).
    assert bindings[0].spec.requires_sandbox is False
    assert result.content == "привет"
    assert result.is_error is False
    await service.aclose()


async def test_stdio_secrets_are_passed_through_file_not_arguments(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    sandbox_root: Path,
    fake_sandbox: FakeSandbox,
) -> None:
    """Секреты stdio-сервера передаются файлом из stdin, а не аргументами команды."""

    script = sandbox_root.parent / "stdio_server.py"
    script.write_text(STDIO_SERVER_SOURCE, encoding="utf-8")
    await create_server(
        db_session,
        project_id=project_id,
        name="local",
        transport=MCP_TRANSPORT_STDIO,
        command=f"{sys.executable} {script}",
        env={"TOKEN": "env-s3cret"},
    )
    await db_session.commit()
    ctx = await _ctx(project_id, sandbox=fake_sandbox)
    service = McpToolService(project_id=project_id, ctx=ctx)

    await service.discover(db_session)

    secret_calls = [call for call in fake_sandbox.exec_calls if "cat >" in call.command]
    assert len(secret_calls) == 1
    secret_call = secret_calls[0]
    # Файл секретов создаёт воркер от uid MCP-сервера: права root не нужны.
    assert secret_call.user == "65534:65534"
    assert "umask 077" in secret_call.command
    assert secret_call.stdin is not None
    assert b"env-s3cret" in secret_call.stdin
    assert "env-s3cret" not in secret_call.command
    # Каталог и файл создаёт тот же uid, смены владельца нет.
    assert not any("chown" in call.command for call in fake_sandbox.exec_calls)
    assert all(call.user == "65534:65534" for call in fake_sandbox.exec_calls)
    assert all("env-s3cret" not in call.command for call in fake_sandbox.exec_calls)
    # Процесс сервера запускается от uid MCP-сервера, а секретов в команде нет.
    assert len(fake_sandbox.channel_calls) == 1
    command, user = fake_sandbox.channel_calls[0]
    assert user == "65534:65534"
    assert "env-s3cret" not in command
    await service.aclose()


async def test_stdio_start_is_refused_when_uid_matches_agent_code(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    sandbox_root: Path,
) -> None:
    """Совпадение uid MCP-сервера с uid кода агента запрещает запуск."""

    script = sandbox_root.parent / "stdio_server.py"
    script.write_text(STDIO_SERVER_SOURCE, encoding="utf-8")
    server = await create_server(
        db_session,
        project_id=project_id,
        name="local",
        transport=MCP_TRANSPORT_STDIO,
        command=f"{sys.executable} {script}",
    )
    await db_session.commit()
    sandbox = FakeSandbox(sandbox_root, agent_uid=65534)
    ctx = await _ctx(project_id, sandbox=sandbox)
    service = McpToolService(project_id=project_id, ctx=ctx)
    binding = ToolBinding(
        spec=ToolSpec(name="mcp__local__echo", description="", kind=TOOL_KIND_MCP),
        mcp_server_id=server.id,
        mcp_tool_name="echo",
    )

    result = await service.call(binding, {"text": "x"}, ctx)

    assert result.is_error is True
    assert result.error_code == MCP_UNAVAILABLE
    # Проверка изоляции идёт до создания каталога и файла секретов.
    assert sandbox.exec_calls == []
    assert sandbox.channel_calls == []
    await service.aclose()


async def test_secrets_do_not_reach_logs(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    http_server: McpServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Значения секретов не попадают в логи."""

    caplog.set_level(logging.INFO)
    service = McpToolService(project_id=project_id, http_transport=_BrokenTransport())

    await service.discover(db_session)

    assert "s3cret-value" not in caplog.text
    await service.aclose()


async def test_call_metrics_contain_no_server_or_tool_names(
    db_session: AsyncSession, project_id: uuid.UUID, http_server: McpServer
) -> None:
    """Метрики вызова содержат только транспорт и результат (D12)."""

    service = McpToolService(
        project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
    )
    bindings = await service.discover(db_session)

    await service.call(bindings[0], {"text": "привет"}, await _ctx(project_id))

    metrics = render_metrics()[0].decode("utf-8")
    lines = [line for line in metrics.splitlines() if line.startswith("mcp_calls_total")]

    assert lines
    assert any('transport="http"' in line and 'result="ok"' in line for line in lines)
    assert all("fake" not in line for line in lines)
    assert all("echo" not in line for line in lines)
    await service.aclose()


class _BrokenTransport(httpx.AsyncBaseTransport):
    """Транспорт без соединения: сервер недоступен."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("соединение отклонено", request=request)


async def _ctx(project_id: uuid.UUID, sandbox: FakeSandbox | None = None) -> ToolRunContext:
    """Контекст хода для вызовов сервиса."""

    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=project_id,
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=sandbox),
    )


def _turn_ctx(project_id: uuid.UUID, sandbox: FakeSandbox, *, turn_id: uuid.UUID) -> ToolRunContext:
    """Контекст вызова заданного хода: исполнитель создаёт новый объект на каждый вызов."""

    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=project_id,
        session_id=TURN_SESSION_ID,
        turn_id=turn_id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=sandbox),
    )


async def test_stdio_process_lives_for_the_turn(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    sandbox_root: Path,
    fake_sandbox: FakeSandbox,
) -> None:
    """Процесс stdio-сервера один на ход, а для другого хода прежний закрывается (D8)."""

    script = sandbox_root.parent / "stdio_server.py"
    script.write_text(STDIO_SERVER_SOURCE, encoding="utf-8")
    await create_server(
        db_session,
        project_id=project_id,
        name="local",
        transport=MCP_TRANSPORT_STDIO,
        command=f"{sys.executable} {script}",
    )
    await db_session.commit()
    turn_id = uuid.uuid4()
    service = McpToolService(
        project_id=project_id, ctx=_turn_ctx(project_id, fake_sandbox, turn_id=turn_id)
    )

    bindings = await service.discover(db_session)
    first = await service.call(
        bindings[0], {"text": "первый"}, _turn_ctx(project_id, fake_sandbox, turn_id=turn_id)
    )
    second = await service.call(
        bindings[0], {"text": "второй"}, _turn_ctx(project_id, fake_sandbox, turn_id=turn_id)
    )

    # Новый объект контекста того же хода не запускает новый процесс сервера.
    assert len(fake_sandbox.channel_calls) == 1
    assert first.content == "первый"
    assert second.content == "второй"

    other = await service.call(
        bindings[0], {"text": "третий"}, _turn_ctx(project_id, fake_sandbox, turn_id=uuid.uuid4())
    )

    assert len(fake_sandbox.channel_calls) == 2
    assert other.content == "третий"
    # Процесс прежнего хода закрыт: в песочнице не копятся серверы.
    assert fake_sandbox.processes[0].returncode is not None
    await service.aclose()
