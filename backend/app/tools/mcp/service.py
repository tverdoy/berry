"""Сервис MCP-серверов проекта: реестр, обнаружение тулзов и вызов (D8).

Серверы хранятся в таблице `mcp_servers`: адрес или команда открыты, заголовки и
переменные окружения — только в зашифрованном виде, имена открыты. Тулзы всех
MCP-серверов требуют подтверждения человека: признак `requires_approval` всегда
`true`, а отключение отклоняется.

Имена серверов и тулзов в метрики, логи и спаны не попадают: метка транспорта и
результат — единственное, что там видно (D12).
"""

from __future__ import annotations

import json
import re
import shlex
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.urls import validate_provider_base_url
from app.core.config import get_settings
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.db import get_session_factory
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.observability.metrics import record_mcp_call
from app.observability.tracing import start_span
from app.tools.contracts import (
    MCP_TRANSPORT_HTTP,
    MCP_TRANSPORT_STDIO,
    TOOL_KIND_MCP,
    TOOL_MODE_APPROVAL_REQUIRED,
    ExecResult,
    McpService,
    SandboxChannel,
    SandboxManager,
    ToolBinding,
    ToolResult,
    ToolRunContext,
    ToolsError,
    ToolSpec,
)
from app.tools.mcp.client import (
    MCP_ERROR,
    MCP_UNAVAILABLE,
    HttpMcpTransport,
    McpClient,
    McpClientError,
    McpTool,
    StdioMcpTransport,
)
from app.tools.models import McpServer

log = get_logger(__name__)

# Код отказа по адресу сервера: адрес задаёт пользователь, а запрос делает сервер.
MCP_FORBIDDEN_ADDRESS = "mcp_forbidden_address"

# Код ответа проверки подключения: stdio-сервер запускается в песочнице хода,
# а проверка без контекста хода не может его запустить.
MCP_STDIO_REQUIRES_TURN = "mcp_stdio_requires_turn"

# Каталог файлов MCP-сервера внутри песочницы.
MCP_RUN_DIR = "/run/berry"

# Имя тулза для модели: mcp__<сервер>__<тулз>, не длиннее 64 символов.
TOOL_NAME_MAX_LENGTH = 64
TOOL_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")

# Имя переменной окружения сервера: буквы, цифры и подчёркивание. Имя попадает в
# файл переменных окружения, который источник читает перед запуском: имя вида
# "X; id > /tmp/pwn; Y" стало бы командой (D8).
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class McpForbiddenAddressError(ValidationError):
    """Адрес MCP-сервера отклонён защитой от SSRF."""

    code = MCP_FORBIDDEN_ADDRESS
    message = "Адрес MCP-сервера отклонён"


@dataclass(frozen=True, slots=True)
class McpCheckResult:
    """Итог проверки подключения: успех, тулзы или код ошибки."""

    ok: bool
    tools: tuple[tuple[str, str], ...] = ()
    error_code: str | None = None
    message: str | None = None


def headers_aad(server_id: uuid.UUID) -> str:
    """AAD связывает шифротекст заголовков с сервером."""

    return f"mcp_server:{server_id}:headers"


def env_aad(server_id: uuid.UUID) -> str:
    """AAD связывает шифротекст переменных окружения с сервером."""

    return f"mcp_server:{server_id}:env"


def server_headers(server: McpServer) -> dict[str, str]:
    """Расшифровывает заголовки сервера на время обращения к нему."""

    if not server.encrypted_headers:
        return {}
    return _decrypt_mapping(server.encrypted_headers, headers_aad(server.id))


def server_env(server: McpServer) -> dict[str, str]:
    """Расшифровывает переменные окружения сервера на время запуска процесса."""

    if not server.encrypted_env:
        return {}
    return _decrypt_mapping(server.encrypted_env, env_aad(server.id))


def build_tool_name(server_name: str, tool_name: str, used: set[str]) -> str:
    """Имя тулза для модели с префиксом сервера и суффиксом при коллизии.

    Имя приводится к `[A-Za-z0-9_-]` и ограничивается 64 символами; при совпадении
    с уже занятым именем добавляется порядковый суффикс.
    """

    raw = f"mcp__{server_name}__{tool_name}"
    base = TOOL_NAME_UNSAFE.sub("_", raw)[:TOOL_NAME_MAX_LENGTH]
    name = base
    counter = 2
    while name in used:
        suffix = f"_{counter}"
        name = f"{base[: TOOL_NAME_MAX_LENGTH - len(suffix)]}{suffix}"
        counter += 1
    used.add(name)
    return name


def tool_binding(server: McpServer, tool: McpTool, used: set[str]) -> ToolBinding:
    """Привязка тулза MCP-сервера для реестра хода.

    Тулз всегда требует подтверждения человека; песочница нужна только stdio-серверу
    (D3, D8).
    """

    name = build_tool_name(server.name, tool.name, used)
    spec = ToolSpec(
        name=name,
        description=tool.description or f"Тулз MCP-сервера {tool.name}",
        parameters=tool.input_schema,
        kind=TOOL_KIND_MCP,
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=True,
        requires_sandbox=server.transport == MCP_TRANSPORT_STDIO,
    )
    return ToolBinding(spec=spec, mcp_server_id=server.id, mcp_tool_name=tool.name)


async def list_servers(session: AsyncSession, *, project_id: uuid.UUID) -> list[McpServer]:
    """Серверы MCP проекта по алфавиту."""

    result = await session.execute(
        select(McpServer).where(McpServer.project_id == project_id).order_by(McpServer.name)
    )
    return list(result.scalars().all())


async def get_server(
    session: AsyncSession, *, project_id: uuid.UUID, server_id: uuid.UUID
) -> McpServer:
    """Сервер MCP проекта; сервер чужого проекта не раскрывается."""

    server = await session.get(McpServer, server_id)
    if server is None or server.project_id != project_id:
        raise NotFoundError("MCP-сервер не найден")
    return server


async def create_server(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    name: str,
    transport: str,
    url: str | None = None,
    command: str | None = None,
    args: Sequence[str] | None = None,
    headers: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    enabled: bool = True,
    requires_approval: bool = True,
    timeout_seconds: int | None = None,
) -> McpServer:
    """Создаёт MCP-сервер проекта: секреты сохраняются только в зашифрованном виде."""

    _validate_transport(transport)
    _validate_approval(requires_approval)
    normalized_url, command_value = await _validate_target(
        transport=transport, url=url, command=command
    )
    server_id = uuid.uuid4()
    header_map = dict(headers or {})
    env_map = dict(env or {})
    validate_env_names(env_map)
    server = McpServer(
        id=server_id,
        project_id=project_id,
        name=name,
        transport=transport,
        url=normalized_url,
        command=command_value,
        args=list(args or []),
        encrypted_headers=_encrypt_mapping(header_map, headers_aad(server_id)),
        encrypted_env=_encrypt_mapping(env_map, env_aad(server_id)),
        header_names=list(header_map),
        env_names=list(env_map),
        enabled=enabled,
        requires_approval=True,
        timeout_seconds=timeout_seconds or get_settings().mcp_timeout_seconds,
    )
    try:
        # Savepoint: конфликт уникальности откатывает только эту вставку.
        async with session.begin_nested():
            session.add(server)
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("MCP-сервер с таким названием уже есть в проекте") from exc
    return server


async def update_server(
    session: AsyncSession,
    *,
    server: McpServer,
    name: str | None = None,
    transport: str | None = None,
    url: str | None = None,
    command: str | None = None,
    args: Sequence[str] | None = None,
    headers: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    requires_approval: bool | None = None,
    timeout_seconds: int | None = None,
) -> list[str]:
    """Меняет MCP-сервер и возвращает перечень изменённых полей (без значений).

    Объект `headers` или `env` заменяет набор секретов целиком; отсутствие объекта
    оставляет набор без изменений.
    """

    if requires_approval is not None:
        _validate_approval(requires_approval)
    changed: list[str] = []
    if name is not None and name != server.name:
        server.name = name
        changed.append("name")
    if transport is not None and transport != server.transport:
        _validate_transport(transport)
        server.transport = transport
        changed.append("transport")
    if url is not None and url != server.url:
        server.url = await _normalize_url(url)
        changed.append("url")
    if command is not None and command != server.command:
        server.command = command
        changed.append("command")
    if args is not None and list(args) != list(server.args):
        server.args = list(args)
        changed.append("args")
    if headers is not None:
        header_map = dict(headers)
        server.encrypted_headers = _encrypt_mapping(header_map, headers_aad(server.id))
        server.header_names = list(header_map)
        changed.append("headers")
    if env is not None:
        env_map = dict(env)
        validate_env_names(env_map)
        server.encrypted_env = _encrypt_mapping(env_map, env_aad(server.id))
        server.env_names = list(env_map)
        changed.append("env")
    if enabled is not None and enabled != server.enabled:
        server.enabled = enabled
        changed.append("enabled")
    if timeout_seconds is not None and timeout_seconds != server.timeout_seconds:
        server.timeout_seconds = timeout_seconds
        changed.append("timeout_seconds")
    if changed:
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            raise ConflictError("MCP-сервер с таким названием уже есть в проекте") from exc
        # updated_at считает сторона БД: без refresh чтение атрибута делает ленивый запрос.
        await session.refresh(server)
    return changed


async def delete_server(session: AsyncSession, *, server: McpServer) -> None:
    """Удаляет MCP-сервер проекта."""

    await session.delete(server)
    await session.flush()


def _same_turn(left: ToolRunContext | None, right: ToolRunContext | None) -> bool:
    """Один ли ход у двух контекстов вызова (D8).

    Сравниваются идентификаторы сессии и хода, а не объекты: исполнитель создаёт
    новый контекст на каждый вызов тулза.
    """

    if left is None or right is None:
        return left is None and right is None
    return (left.session_id, left.turn_id) == (right.session_id, right.turn_id)


class McpToolService(McpService):
    """MCP-сервис хода: обнаружение тулзов серверов проекта и вызов по привязке.

    Недоступный сервер пропускается: его тулзы не предлагаются модели, а ход
    продолжается (D8).
    """

    def __init__(
        self,
        *,
        project_id: uuid.UUID,
        ctx: ToolRunContext | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._project_id = project_id
        self._ctx = ctx
        self._session_factory = session_factory
        self._http_transport = http_transport
        self._servers: dict[uuid.UUID, McpServer] = {}
        self._stdio_clients: dict[uuid.UUID, tuple[McpClient, ToolRunContext | None]] = {}

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        """Тулзы серверов проекта для реестра хода.

        Если в переданной сессии нет незакоммиченных правок и она не в savepoint,
        read-only транзакция закрывается до внешнего сетевого/stdio I/O (D11).
        """

        servers = await list_servers(session, project_id=self._project_id)
        for server in servers:
            session.expunge(server)
        if (
            session.in_transaction()
            and not session.in_nested_transaction()
            and not session.new
            and not session.dirty
            and not session.deleted
        ):
            await session.rollback()
        return await self._discover_from_servers(servers)

    async def discover_detached(self) -> tuple[ToolBinding, ...]:
        """Читает список MCP-серверов в короткой транзакции и опрашивает их вне БД (D11)."""

        factory = self._session_factory or get_session_factory()
        async with factory() as session:
            servers = await list_servers(session, project_id=self._project_id)
            for server in servers:
                session.expunge(server)
        return await self._discover_from_servers(servers)

    async def _discover_from_servers(self, servers: Sequence[McpServer]) -> tuple[ToolBinding, ...]:
        self._servers = {server.id: server for server in servers}
        bindings: list[ToolBinding] = []
        used: set[str] = set()
        for server in servers:
            if not server.enabled:
                continue
            try:
                tools = await self._server_tools(server)
            except McpClientError as exc:
                log.info(
                    "mcp.server_unavailable",
                    server_id=str(server.id),
                    transport=server.transport,
                    error=exc.code,
                )
                continue
            except ToolsError:
                log.info(
                    "mcp.server_unavailable",
                    server_id=str(server.id),
                    transport=server.transport,
                    error=MCP_UNAVAILABLE,
                )
                continue
            for tool in tools:
                bindings.append(tool_binding(server, tool, used))
        return tuple(bindings)

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        """Вызывает тулз MCP-сервера по привязке реестра."""

        server = await self._server(binding.mcp_server_id)
        tool_name = binding.mcp_tool_name
        if server is None or tool_name is None:
            return ToolResult(
                content="MCP-сервер не найден",
                is_error=True,
                error_code=MCP_UNAVAILABLE,
            )
        started = time.monotonic()
        outcome = "error"
        try:
            with start_span("mcp.call", attributes={"transport": server.transport}):
                result = await self._call_tool(server, tool_name, arguments, ctx)
            outcome = "error" if result.is_error else "ok"
            return result
        except McpClientError as exc:
            return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
        except ToolsError as exc:
            # Отказ песочницы или закрытый канал: модель получает результат с ошибкой.
            return ToolResult(content=exc.message, is_error=True, error_code=MCP_UNAVAILABLE)
        finally:
            record_mcp_call(
                transport=server.transport,
                result=outcome,
                duration=time.monotonic() - started,
            )

    async def check_server(
        self, server: McpServer, ctx: ToolRunContext | None = None
    ) -> McpCheckResult:
        """Проверяет подключение к серверу: тулзы или код ошибки."""

        if server.transport == MCP_TRANSPORT_STDIO and ctx is None:
            # stdio-сервер запускается в песочнице хода: без хода его не запустить.
            return McpCheckResult(
                ok=False,
                error_code=MCP_STDIO_REQUIRES_TURN,
                message=(
                    "Проверка stdio-сервера MCP требует контекста хода: "
                    "сервер запускается в песочнице хода"
                ),
            )
        try:
            tools = await self._server_tools(server, ctx=ctx)
        except McpClientError as exc:
            return McpCheckResult(ok=False, error_code=exc.code, message=exc.message)
        except Exception:
            log.exception("mcp.check_failed", server_id=str(server.id))
            return McpCheckResult(
                ok=False,
                error_code=MCP_ERROR,
                message="Проверка MCP-сервера не удалась",
            )
        return McpCheckResult(ok=True, tools=tuple((tool.name, tool.description) for tool in tools))

    async def aclose(self) -> None:
        """Закрывает транспорты клиентов."""

        for client, _ in self._stdio_clients.values():
            await client.aclose()
        self._stdio_clients.clear()

    async def _server_tools(
        self, server: McpServer, ctx: ToolRunContext | None = None
    ) -> tuple[McpTool, ...]:
        """Список тулзов сервера: HTTP-клиент или процесс в песочнице."""

        if server.transport == MCP_TRANSPORT_HTTP:
            client = await self._http_client(server)
            try:
                await client.initialize()
                return await client.list_tools()
            finally:
                await client.aclose()
        client = await self._stdio_client(server, ctx)
        return await client.list_tools()

    async def _call_tool(
        self,
        server: McpServer,
        tool_name: str,
        arguments: dict[str, Any],
        ctx: ToolRunContext,
    ) -> ToolResult:
        """Вызов тулза сервера."""

        if server.transport == MCP_TRANSPORT_HTTP:
            client = await self._http_client(server)
            try:
                await client.initialize()
                return await client.call_tool(tool_name, arguments)
            finally:
                await client.aclose()
        client = await self._stdio_client(server, ctx)
        return await client.call_tool(tool_name, arguments)

    async def _http_client(self, server: McpServer) -> McpClient:
        """Клиент HTTP-сервера: адрес проверяется перед каждым обращением."""

        url = server.url
        if not url:
            raise McpClientError("У HTTP-сервера MCP не задан адрес", code=MCP_UNAVAILABLE)
        try:
            checked = await validate_provider_base_url(url)
        except ValidationError as exc:
            raise McpClientError(
                f"Адрес MCP-сервера отклонён: {exc.message}",
                code=MCP_FORBIDDEN_ADDRESS,
            ) from exc
        timeout = float(server.timeout_seconds)
        transport = HttpMcpTransport(
            checked,
            headers=server_headers(server),
            timeout=timeout,
            transport=self._http_transport,
        )
        return McpClient(transport, timeout=timeout)

    async def _stdio_client(self, server: McpServer, ctx: ToolRunContext | None) -> McpClient:
        """Клиент stdio-сервера: процесс в песочнице живёт до конца хода (D8).

        Исполнитель создаёт новый объект контекста на каждый вызов тулза, поэтому
        кэш сравнивается по идентификаторам сессии и хода: сравнение по объекту
        запускало бы новый процесс сервера на каждый вызов.
        """

        run_ctx = ctx or self._ctx
        cached = self._stdio_clients.get(server.id)
        if cached is not None and _same_turn(cached[1], run_ctx):
            return cached[0]
        client = await self._open_stdio_client(server, run_ctx)
        if cached is not None:
            # Процесс прежнего хода больше не нужен: закрываем, чтобы не копить их в контейнере.
            await cached[0].aclose()
        self._stdio_clients[server.id] = (client, run_ctx)
        return client

    async def _open_stdio_client(self, server: McpServer, ctx: ToolRunContext | None) -> McpClient:
        """Запускает stdio-сервер в песочнице и инициализирует сессию."""

        if ctx is None:
            raise McpClientError("Контекст хода недоступен для stdio-сервера", code=MCP_UNAVAILABLE)
        sandbox = ctx.services.sandbox
        if sandbox is None:
            raise McpClientError(
                "Песочница недоступна: stdio-сервер не запускается", code=MCP_UNAVAILABLE
            )
        channel = SandboxStdioChannel(sandbox=sandbox, ctx=ctx, server=server)
        await channel.open()
        timeout = float(server.timeout_seconds)
        client = McpClient(StdioMcpTransport(channel, timeout=timeout), timeout=timeout)
        try:
            await client.initialize()
        except McpClientError:
            await channel.aclose()
            raise
        return client

    async def _server(self, server_id: uuid.UUID | None) -> McpServer | None:
        """Сервер проекта по идентификатору; чужой сервер не виден."""

        if server_id is None:
            return None
        cached = self._servers.get(server_id)
        if cached is not None:
            return cached
        factory = self._session_factory or get_session_factory()
        async with factory() as session:
            server = await session.get(McpServer, server_id)
            if server is None or server.project_id != self._project_id:
                return None
            self._servers[server_id] = server
            return server


class SandboxStdioChannel:
    """Построчный канал к процессу stdio-сервера MCP в песочнице (D8).

    Обмен идёт через потоки процесса: запрос пишется в stdin, ответ читается из
    stdout, промежуточных файлов в контейнере нет. Секреты лежат в файле
    `/run/berry/<server_id>/env`: каталог и файл создаёт воркер от uid
    `BERRY_SANDBOX_MCP_UID` (родительский tmpfs принадлежит этому же uid), режим
    файла — 600. Расширенных прав не требуется, значения секретов в аргументы
    `docker exec` не попадают (D8).
    """

    def __init__(self, *, sandbox: SandboxManager, ctx: ToolRunContext, server: McpServer) -> None:
        settings = get_settings()
        self._sandbox = sandbox
        self._ctx = ctx
        self._server = server
        self._uid = settings.sandbox_mcp_uid
        self._server_user = f"{self._uid}:{self._uid}"
        self._timeout = float(server.timeout_seconds)
        self._dir = f"{MCP_RUN_DIR}/{server.id}"
        self._env_file = f"{self._dir}/env"
        self._channel: SandboxChannel | None = None

    async def open(self) -> None:
        """Проверяет изоляцию, готовит файл секретов и запускает сервер."""

        await self._check_isolation()
        await self._prepare_dir()
        await self._write_secrets()
        await self._spawn()

    async def write_line(self, line: str) -> None:
        """Пишет строку запроса в stdin процесса сервера."""

        await self._require_channel().write_line(line)

    async def read_line(self) -> str:
        """Читает строку ответа из stdout процесса сервера."""

        return await self._require_channel().read_line()

    async def aclose(self) -> None:
        """Закрывает канал: процесс сервера останавливается."""

        channel, self._channel = self._channel, None
        if channel is not None:
            await channel.aclose()

    def _require_channel(self) -> SandboxChannel:
        """Канал процесса сервера: без него обмен невозможен."""

        channel = self._channel
        if channel is None:
            raise McpClientError("Процесс stdio-сервера MCP не запущен", code=MCP_UNAVAILABLE)
        return channel

    async def _check_isolation(self) -> None:
        """Отказывает в запуске, если uid сервера совпадает с uid кода агента.

        Проверка идёт до создания каталога и файла секретов: при совпадении uid
        агент прочитал бы и файл секретов, и окружение процесса сервера. Сравнивается
        фактический uid кода агента в контейнере, а не владелец рабочей копии (D8).
        """

        info = await self._sandbox.ensure(self._ctx)
        agent_uid = info.sandbox_uid
        if agent_uid is None:
            raise McpClientError(
                "uid кода агента в песочнице неизвестен: запуск stdio-сервера запрещён",
                code=MCP_UNAVAILABLE,
            )
        if agent_uid == self._uid:
            raise McpClientError(
                "uid MCP-сервера совпадает с uid кода агента: запуск запрещён",
                code=MCP_UNAVAILABLE,
            )

    async def _prepare_dir(self) -> None:
        """Каталог файлов сервера: его создаёт воркер от uid MCP-сервера.

        Родительский tmpfs `/run/berry` принадлежит этому же uid, поэтому каталог
        создаётся без прав root: код агента с другим uid каталог не откроет, а
        сервер прочитает свой файл секретов (D8).
        """

        await self._exec(f"mkdir -p {self._dir}", user=self._server_user)
        await self._exec(f"chmod 700 {self._dir}", user=self._server_user)

    async def _write_secrets(self) -> None:
        """Создаёт файл секретов: значения приходят из stdin, а не из аргументов.

        Файл создаёт воркер от uid MCP-сервера, режим — 600 (`umask 077`): код
        агента с другим uid файл не прочитает, расширенных прав не нужно (D8).
        """

        env = server_env(self._server)
        validate_env_names(env)
        payload = "".join(f"{name}={_shell_quote(value)}\n" for name, value in env.items()).encode(
            "utf-8"
        )
        await self._exec(
            f"umask 077; cat > {self._env_file}", user=self._server_user, stdin=payload
        )
        await self._exec(f"chmod 600 {self._env_file}", user=self._server_user)
        result = await self._exec(f"stat -c %u {self._env_file}", user=self._server_user)
        owner = _parse_uid(result.stdout)
        if owner != self._uid:
            raise McpClientError(
                "Файл секретов MCP-сервера недоступен uid сервера",
                code=MCP_UNAVAILABLE,
            )

    async def _spawn(self) -> None:
        """Запускает процесс сервера от uid MCP-сервера.

        Команда и аргументы собираются в одну строку: команда может содержать
        собственные ключи запуска, а секретов в строке нет — они лежат в файле
        переменных окружения, который источник читает перед запуском.
        """

        parts = [*shlex.split(self._server.command or ""), *self._server.args]
        if not parts:
            raise McpClientError("Команда stdio-сервера MCP не задана", code=MCP_UNAVAILABLE)
        command_line = " ".join(shlex.quote(part) for part in parts)
        inner = f"set -a; . {self._env_file}; set +a; exec {command_line}"
        self._channel = await self._sandbox.open_channel(
            self._ctx, inner, user=f"{self._uid}:{self._uid}"
        )

    async def _exec(
        self,
        command: str,
        *,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в песочнице и проверяет код завершения."""

        result = await self._sandbox.exec(
            self._ctx, command, timeout_seconds=self._timeout, user=user, stdin=stdin
        )
        if result.exit_code != 0:
            raise McpClientError("Команда в песочнице завершилась с ошибкой", code=MCP_UNAVAILABLE)
        return result


def _validate_transport(transport: str) -> None:
    """Транспорт сервера: только HTTP или stdio."""

    if transport not in (MCP_TRANSPORT_HTTP, MCP_TRANSPORT_STDIO):
        raise ValidationError(f"Неподдерживаемый транспорт MCP-сервера: {transport}")


def validate_env_names(env: Mapping[str, str]) -> None:
    """Проверяет имена переменных окружения сервера.

    Имя попадает в файл переменных окружения, который источник читает перед
    запуском сервера: имя вида "X; id > /tmp/pwn; Y" стало бы командой (D8).
    """

    for name in env:
        if not ENV_NAME_PATTERN.match(name):
            raise ValidationError(f"Недопустимое имя переменной окружения: {name}")


def _validate_approval(requires_approval: bool) -> None:
    """Тулзы MCP-серверов всегда требуют подтверждения человека."""

    if not requires_approval:
        raise ValidationError(
            "Тулзы MCP-сервера всегда требуют подтверждения: отключить его нельзя"
        )


async def _validate_target(
    *, transport: str, url: str | None, command: str | None
) -> tuple[str | None, str | None]:
    """Проверяет адрес или команду сервера."""

    if transport == MCP_TRANSPORT_HTTP:
        if not url:
            raise ValidationError("Адрес HTTP-сервера MCP обязателен")
        return await _normalize_url(url), command
    if not command:
        raise ValidationError("Команда stdio-сервера MCP обязательна")
    return url, command


async def _normalize_url(url: str) -> str:
    """Проверяет адрес HTTP-сервера теми же правилами, что и адрес провайдера."""

    try:
        return await validate_provider_base_url(url)
    except ValidationError as exc:
        raise McpForbiddenAddressError(exc.message) from exc


def _encrypt_mapping(values: Mapping[str, str], aad: str) -> str | None:
    """Шифрует набор секретов; пустой набор не хранится."""

    if not values:
        return None
    return encrypt_secret(json.dumps(dict(values), ensure_ascii=False), aad=aad)


def _decrypt_mapping(envelope: str, aad: str) -> dict[str, str]:
    """Расшифровывает набор секретов."""

    raw = decrypt_secret(envelope, aad=aad)
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise McpClientError("Секреты MCP-сервера повреждены", code=MCP_ERROR) from exc
    if not isinstance(value, dict):
        raise McpClientError("Секреты MCP-сервера повреждены", code=MCP_ERROR)
    return {str(key): str(item) for key, item in value.items()}


def _shell_quote(value: str) -> str:
    """Оборачивает значение переменной окружения в одинарные кавычки."""

    return "'" + value.replace("'", "'\\''") + "'"


def _parse_uid(output: str) -> int | None:
    """Читает uid из вывода команды `stat`."""

    for part in output.split():
        if part.isdigit():
            return int(part)
    return None
