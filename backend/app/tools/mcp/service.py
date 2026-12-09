"""Сервис MCP v2: выделенные контейнеры stdio, потоковый HTTP `2025-03-26` и валидация (D6)."""

from __future__ import annotations

import asyncio
import contextlib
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
    MCP_NETWORK_EGRESS_PROXY,
    MCP_NETWORK_MODES,
    MCP_NETWORK_NONE,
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
from app.tools.egress_proxy import proxy_env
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
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import (
    MANAGED_LABEL,
    RESOURCE_KIND_LABEL,
    RESOURCE_KIND_MCP_STDIO,
    DockerSandboxDriver,
    SpawnedProcess,
)

log = get_logger(__name__)

MCP_FORBIDDEN_ADDRESS = "mcp_forbidden_address"
MCP_STDIO_REQUIRES_TURN = "mcp_stdio_requires_turn"
MCP_RUN_DIR = "/run/berry"
MCP_ISOLATED_WORKDIR = "/srv/mcp"

TOOL_NAME_MAX_LENGTH = 64
TOOL_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# Заголовки, подделка которых в пользовательских настройках HTTP MCP запрещена (D6).
FORBIDDEN_HTTP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "upgrade",
        "te",
        "trailer",
        "proxy-connection",
        "proxy-authorization",
        "proxy-authenticate",
        "mcp-session-id",
    }
)


class McpForbiddenAddressError(ValidationError):
    """Адрес MCP-сервера отклонён защитой от SSRF."""

    code = MCP_FORBIDDEN_ADDRESS
    message = "Адрес MCP-сервера отклонён"


def serialize_discovered_tools(server: McpServer, tools: Sequence[McpTool]) -> list[dict[str, Any]]:
    """Преобразует обнаруженные тулзы MCP-сервера в JSON-дескрипторы для хранения в БД."""

    used: set[str] = set()
    serialized: list[dict[str, Any]] = []
    for tool in tools:
        binding = tool_binding(server, tool, used)
        serialized.append(
            {
                "name": binding.spec.name,
                "mcp_tool_name": tool.name,
                "description": binding.spec.description,
                "parameters": binding.spec.parameters,
            }
        )
    return serialized


async def save_discovered_tools(
    session: AsyncSession,
    *,
    server_id: uuid.UUID,
    tools: Sequence[dict[str, Any]],
) -> None:
    """Сохраняет кэш обнаруженных тулзов на записи `mcp_servers` (v2, D7)."""

    row = await session.get(McpServer, server_id)
    if row is None:
        return
    row.discovered_tools = list(tools)
    await session.flush()


@dataclass(frozen=True, slots=True)
class McpCheckResult:
    """Итог проверки подключения: успех, тулзы или код ошибки."""

    ok: bool
    tools: tuple[tuple[str, str], ...] = ()
    discovered_descriptors: tuple[dict[str, Any], ...] = ()
    error_code: str | None = None
    message: str | None = None


def headers_aad(server_id: uuid.UUID) -> str:
    return f"mcp_server:{server_id}:headers"


def env_aad(server_id: uuid.UUID) -> str:
    return f"mcp_server:{server_id}:env"


def server_headers(server: McpServer) -> dict[str, str]:
    if not server.encrypted_headers:
        return {}
    return _decrypt_mapping(server.encrypted_headers, headers_aad(server.id))


def server_env(server: McpServer) -> dict[str, str]:
    if not server.encrypted_env:
        return {}
    return _decrypt_mapping(server.encrypted_env, env_aad(server.id))


def build_tool_name(server_name: str, tool_name: str, used: set[str]) -> str:
    """Имя тулза для модели `mcp__<сервер>__<тулз>` до 64 символов с дедупликацией."""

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
    """Привязка тулза MCP: по умолчанию `approval_required`, админ может разрешить явно.

    `approval_mandatory=False` позволяет администратору (`tool.manage`) перевести конкретный
    тулз MCP в `allowed` через `ProjectToolPolicy`; флаг `readOnlyHint` игнорируется (D6, D7).
    """

    name = build_tool_name(server.name, tool.name, used)
    spec = ToolSpec(
        name=name,
        description=tool.description or f"Тулз MCP-сервера {tool.name}",
        parameters=tool.input_schema,
        kind=TOOL_KIND_MCP,
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=False,
        requires_sandbox=False,
    )
    return ToolBinding(spec=spec, mcp_server_id=server.id, mcp_tool_name=tool.name)


async def list_servers(session: AsyncSession, *, project_id: uuid.UUID) -> list[McpServer]:
    result = await session.execute(
        select(McpServer).where(McpServer.project_id == project_id).order_by(McpServer.name)
    )
    return list(result.scalars().all())


async def get_server(
    session: AsyncSession, *, project_id: uuid.UUID, server_id: uuid.UUID
) -> McpServer:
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
    image: str | None = None,
    network_mode: str = MCP_NETWORK_NONE,
    allowed_domains: Sequence[str] | None = None,
    headers: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    enabled: bool = True,
    requires_approval: bool = True,
    timeout_seconds: int | None = None,
) -> McpServer:
    """Создаёт MCP-сервер проекта с валидацией заголовков, env и сетевой политики (D6)."""

    _validate_transport(transport)
    _validate_network_mode(network_mode)
    _validate_approval(requires_approval)
    normalized_url, command_value = await _validate_target(
        transport=transport, url=url, command=command
    )
    server_id = uuid.uuid4()
    header_map = dict(headers or {})
    env_map = dict(env or {})
    validate_header_names(header_map)
    validate_env_names(env_map)
    server = McpServer(
        id=server_id,
        project_id=project_id,
        name=name,
        transport=transport,
        url=normalized_url,
        command=command_value,
        args=list(args or []),
        image=image.strip() if image and image.strip() else None,
        network_mode=network_mode,
        allowed_domains=[d.strip().lower() for d in (allowed_domains or []) if d.strip()],
        encrypted_headers=_encrypt_mapping(header_map, headers_aad(server_id)),
        encrypted_env=_encrypt_mapping(env_map, env_aad(server_id)),
        header_names=list(header_map),
        env_names=list(env_map),
        enabled=enabled,
        requires_approval=True,
        timeout_seconds=timeout_seconds or get_settings().mcp_timeout_seconds,
    )
    try:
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
    image: str | None = None,
    network_mode: str | None = None,
    allowed_domains: Sequence[str] | None = None,
    headers: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    requires_approval: bool | None = None,
    timeout_seconds: int | None = None,
) -> list[str]:
    """Меняет MCP-сервер с валидацией полей при смене транспорта и запретом подделки заголовков."""

    if requires_approval is not None:
        _validate_approval(requires_approval)
    target_transport = transport if transport is not None else server.transport
    _validate_transport(target_transport)
    if network_mode is not None:
        _validate_network_mode(network_mode)

    effective_url = url if url is not None else server.url
    effective_command = command if command is not None else server.command
    if transport is not None or url is not None or command is not None:
        effective_url, effective_command = await _validate_target(
            transport=target_transport, url=effective_url, command=effective_command
        )

    changed: list[str] = []
    if name is not None and name != server.name:
        server.name = name
        changed.append("name")
    if transport is not None and transport != server.transport:
        server.transport = transport
        changed.append("transport")
    if url is not None and effective_url != server.url:
        server.url = effective_url
        changed.append("url")
    if command is not None and effective_command != server.command:
        server.command = effective_command
        changed.append("command")
    if args is not None and list(args) != list(server.args):
        server.args = list(args)
        changed.append("args")
    if image is not None:
        clean_image = image.strip() or None
        if clean_image != server.image:
            server.image = clean_image
            changed.append("image")
    if network_mode is not None and network_mode != server.network_mode:
        server.network_mode = network_mode
        changed.append("network_mode")
    if allowed_domains is not None:
        clean_domains = [d.strip().lower() for d in allowed_domains if d.strip()]
        if clean_domains != list(server.allowed_domains):
            server.allowed_domains = clean_domains
            changed.append("allowed_domains")
    if headers is not None:
        header_map = dict(headers)
        validate_header_names(header_map)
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
        await session.refresh(server)
    return changed


async def delete_server(session: AsyncSession, *, server: McpServer) -> None:
    await session.delete(server)
    await session.flush()


def _same_turn(left: ToolRunContext | None, right: ToolRunContext | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return (left.session_id, left.turn_id) == (right.session_id, right.turn_id)


class IsolatedStdioContainerChannel:
    """Выделенный эфемерный контейнер для одного stdio MCP-сервера (v2, D6).

    - `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--ipc=private`.
    - Рабочая директория `/srv/mcp` (полностью изолирована от `/workspace` агента и других MCP).
    - Ненулевой пользователь `BERRY_SANDBOX_MCP_UID` (UID 0 запрещён).
    - Сеть: `--network none` по умолчанию либо `--network berry-egress-net` с
      `HTTP_PROXY`/`HTTPS_PROXY` на Berry Egress Proxy при `network_mode="egress_proxy"`.
    - Секреты идут через stdin в `/srv/mcp/env` (режим 600), никогда не в CLI аргументах.
    - `aclose()` удаляет контейнер (`docker rm -f`) и дожидается завершения `process.wait()`.
    """

    def __init__(
        self,
        *,
        server: McpServer,
        driver: DockerSandboxDriver | None = None,
        uid: int | None = None,
    ) -> None:
        settings = get_settings()
        self._server = server
        self._settings = settings
        self._driver = driver or DockerSandboxDriver(
            output_max_bytes=settings.sandbox_output_max_bytes,
            sandbox_root=settings.sandbox_root,
            host_root=settings.sandbox_host_root,
            daemon=sandbox_daemon(settings),
        )
        self._uid = uid if uid is not None else settings.sandbox_mcp_uid
        self._container_name = f"berry-mcp-{server.id.hex[:8]}-{uuid.uuid4().hex[:8]}"
        self._process: SpawnedProcess | None = None
        self._started = False

    @property
    def container_name(self) -> str:
        return self._container_name

    async def open(self) -> None:
        """Поднимает выделенный контейнер stdio MCP, записывает секреты и запускает процесс."""

        if self._uid <= 0:
            raise McpClientError(
                "Запуск stdio MCP-сервера от root (UID 0) запрещён", code=MCP_UNAVAILABLE
            )
        parts = [*shlex.split(self._server.command or ""), *self._server.args]
        if not parts:
            raise McpClientError("Команда stdio-сервера MCP не задана", code=MCP_UNAVAILABLE)

        image = self._server.image or self._settings.sandbox_image
        network = "none"
        env_map = server_env(self._server)
        validate_env_names(env_map)

        if self._server.network_mode == MCP_NETWORK_EGRESS_PROXY:
            if not self._settings.sandbox_egress_proxy_url:
                raise McpClientError(
                    "Режим egress_proxy требует настроенный BERRY_SANDBOX_EGRESS_PROXY_URL",
                    code=MCP_UNAVAILABLE,
                )
            network = self._settings.sandbox_egress_network
            env_map.update(proxy_env(self._settings.sandbox_egress_proxy_url))

        user_spec = f"{self._uid}:{self._uid}"
        run_args = [
            "run",
            "-d",
            "--name",
            self._container_name,
            "--network",
            network,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--ipc",
            "private",
            "--ulimit",
            "nofile=512:512",
            "--memory",
            "512m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "128",
            "--user",
            user_spec,
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",  # noqa: S108 - tmpfs изолированного контейнера
            "--tmpfs",
            f"{MCP_ISOLATED_WORKDIR}:rw,noexec,nosuid,uid={self._uid},gid={self._uid},mode=0700,size=16m",
            "--workdir",
            MCP_ISOLATED_WORKDIR,
            "--label",
            f"{MANAGED_LABEL}=true",
            "--label",
            f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_MCP_STDIO}",
            "--label",
            f"berry.mcp_server_id={self._server.id}",
            image,
            "sh",
            "-c",
            "while true; do sleep 3600; done",
        ]
        res = await self._driver.run_docker(run_args)
        if res.returncode != 0:
            raise McpClientError(
                "Не удалось запустить изолированный контейнер stdio MCP", code=MCP_UNAVAILABLE
            )
        self._started = True

        try:
            env_file = f"{MCP_ISOLATED_WORKDIR}/env"
            payload = "".join(
                f"{name}={_shell_quote(value)}\n" for name, value in env_map.items()
            ).encode("utf-8")
            write_res = await self._driver.run_docker(
                [
                    "exec",
                    "-i",
                    "--user",
                    user_spec,
                    self._container_name,
                    "sh",
                    "-c",
                    f"umask 077; cat > {env_file} && chmod 600 {env_file}",
                ],
                stdin=payload,
                timeout_seconds=15.0,
            )
            if write_res.returncode != 0:
                raise McpClientError(
                    "Не удалось записать секреты в контейнер stdio MCP", code=MCP_UNAVAILABLE
                )
            command_line = " ".join(shlex.quote(part) for part in parts)
            inner = f"set -a; . {env_file}; set +a; exec {command_line}"
            self._process = await self._driver.spawn_process(
                self._container_name, inner, user=user_spec
            )
        except Exception:
            await self.aclose()
            raise

    async def write_line(self, line: str) -> None:
        proc = self._require_process()
        writer = proc.stdin
        if writer is None:
            raise McpClientError("Процесс stdio MCP не принимает ввод", code=MCP_UNAVAILABLE)
        writer.write(line.encode("utf-8") + b"\n")
        await writer.drain()

    async def read_line(self) -> str:
        proc = self._require_process()
        reader = proc.stdout
        if reader is None:
            raise McpClientError("Процесс stdio MCP не отдаёт вывод", code=MCP_UNAVAILABLE)
        raw = await reader.readline()
        if not raw:
            raise McpClientError("Процесс stdio MCP завершился", code=MCP_UNAVAILABLE)
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    async def aclose(self) -> None:
        """Гарантированно убивает процесс (`wait()`) и удаляет контейнер (`docker rm -f`)."""

        proc, self._process = self._process, None
        if proc is not None:
            if proc.stdin is not None:
                proc.stdin.close()
                with contextlib.suppress(Exception):
                    await proc.stdin.wait_closed()
            proc.terminate()
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=5.0)
        if self._started:
            self._started = False
            with contextlib.suppress(Exception):
                await self._driver.stop(self._container_name)

    def _require_process(self) -> SpawnedProcess:
        if self._process is None:
            raise McpClientError("Процесс stdio MCP не запущен", code=MCP_UNAVAILABLE)
        return self._process


class McpToolService(McpService):
    """MCP-сервис хода v2: `Mcp-Session-Id`, выделенные контейнеры stdio и `/check`."""

    def __init__(
        self,
        *,
        project_id: uuid.UUID,
        ctx: ToolRunContext | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        docker_driver: DockerSandboxDriver | None = None,
    ) -> None:
        self._project_id = project_id
        self._ctx = ctx
        self._session_factory = session_factory
        self._http_transport = http_transport
        self._docker_driver = docker_driver
        self._servers: dict[uuid.UUID, McpServer] = {}
        self._stdio_clients: dict[uuid.UUID, tuple[McpClient, ToolRunContext | None]] = {}
        self._http_clients: dict[uuid.UUID, McpClient] = {}
        self._client_locks: dict[uuid.UUID, asyncio.Lock] = {}

    def _lock_for(self, server_id: uuid.UUID) -> asyncio.Lock:
        lock = self._client_locks.get(server_id)
        if lock is None:
            lock = asyncio.Lock()
            self._client_locks[server_id] = lock
        return lock

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        """Тулзы серверов проекта вне открытой транзакции БД (D11)."""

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
            server_bindings: list[ToolBinding] = []
            for tool in tools:
                binding = tool_binding(server, tool, used)
                bindings.append(binding)
                server_bindings.append(binding)
            descriptors = [
                {
                    "name": b.spec.name,
                    "mcp_tool_name": b.mcp_tool_name or b.spec.name,
                    "description": b.spec.description,
                    "parameters": b.spec.parameters,
                }
                for b in server_bindings
            ]
            await self._persist_discovered(server.id, descriptors)
        return tuple(bindings)

    async def _persist_discovered(
        self, server_id: uuid.UUID, descriptors: Sequence[dict[str, Any]]
    ) -> None:
        """Обновляет `mcp_servers.discovered_tools` в короткой транзакции при наличии БД."""

        if self._session_factory is None:
            return
        try:
            async with self._session_factory() as session:
                await save_discovered_tools(session, server_id=server_id, tools=descriptors)
                await session.commit()
        except Exception as exc:
            log.debug(
                "mcp.persist_discovered_skipped",
                server_id=str(server_id),
                error=type(exc).__name__,
            )

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        """Вызывает тулз MCP-сервера по привязке реестра с автоэвикцией упавшего stdio."""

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
            await self._evict_stdio(server.id)
            return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
        except ToolsError as exc:
            await self._evict_stdio(server.id)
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
        """Проверяет подключение HTTP и stdio MCP (в одноразовом контейнере, D6)."""

        try:
            if server.transport == MCP_TRANSPORT_STDIO and ctx is None:
                channel = IsolatedStdioContainerChannel(server=server, driver=self._docker_driver)
                await channel.open()
                timeout = float(server.timeout_seconds)
                client = McpClient(StdioMcpTransport(channel, timeout=timeout), timeout=timeout)
                try:
                    await client.initialize()
                    tools = await client.list_tools()
                finally:
                    await client.aclose()
            else:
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
        descriptors = serialize_discovered_tools(server, tools)
        return McpCheckResult(
            ok=True,
            tools=tuple((tool.name, tool.description) for tool in tools),
            discovered_descriptors=tuple(descriptors),
        )

    async def aclose(self) -> None:
        """Закрывает все HTTP-сессии (`DELETE Mcp-Session-Id`) и контейнеры stdio."""

        for client, _ in list(self._stdio_clients.values()):
            with contextlib.suppress(Exception):
                await client.aclose()
        self._stdio_clients.clear()
        for client in list(self._http_clients.values()):
            with contextlib.suppress(Exception):
                await client.aclose()
        self._http_clients.clear()

    async def _evict_stdio(self, server_id: uuid.UUID) -> None:
        cached = self._stdio_clients.pop(server_id, None)
        if cached is not None:
            with contextlib.suppress(Exception):
                await cached[0].aclose()

    async def _server_tools(
        self, server: McpServer, ctx: ToolRunContext | None = None
    ) -> tuple[McpTool, ...]:
        if server.transport == MCP_TRANSPORT_HTTP:
            client = await self._http_client_session(server)
            return await client.list_tools()
        client = await self._stdio_client(server, ctx)
        return await client.list_tools()

    async def _call_tool(
        self,
        server: McpServer,
        tool_name: str,
        arguments: dict[str, Any],
        ctx: ToolRunContext,
    ) -> ToolResult:
        if server.transport == MCP_TRANSPORT_HTTP:
            client = await self._http_client_session(server)
            return await client.call_tool(tool_name, arguments)
        client = await self._stdio_client(server, ctx)
        return await client.call_tool(tool_name, arguments)

    async def _http_client_session(self, server: McpServer) -> McpClient:
        """Переиспользует инициализированный HTTP-клиент с `Mcp-Session-Id` в рамках хода (D6)."""

        async with self._lock_for(server.id):
            cached = self._http_clients.get(server.id)
            if cached is not None:
                return cached
            client = await self._http_client(server)
            try:
                await client.initialize()
            except Exception:
                await client.aclose()
                raise
            self._http_clients[server.id] = client
            return client

    async def _http_client(self, server: McpServer) -> McpClient:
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
        """Выделенный контейнер stdio-сервера с защитой `asyncio.Lock` (D6)."""

        run_ctx = ctx or self._ctx
        async with self._lock_for(server.id):
            cached = self._stdio_clients.get(server.id)
            if cached is not None and _same_turn(cached[1], run_ctx):
                return cached[0]
            client = await self._open_stdio_client(server, run_ctx)
            if cached is not None:
                await cached[0].aclose()
            self._stdio_clients[server.id] = (client, run_ctx)
            return client

    async def _open_stdio_client(self, server: McpServer, ctx: ToolRunContext | None) -> McpClient:
        """Поднимает выделенный контейнер stdio MCP (или fake sandbox в тестах)."""

        timeout = float(server.timeout_seconds)
        # Если в контексте передан кастомный тестовый fake-sandbox (не реальный SandboxManagerImpl
        # поверх Docker), сохраняем совместимость через SandboxStdioChannel; иначе запускаем
        # выделенный изолированный контейнер (v2, D6).
        if (
            self._docker_driver is None
            and ctx is not None
            and ctx.services.sandbox is not None
            and type(ctx.services.sandbox).__name__ != "SandboxManagerImpl"
        ):
            channel: Any = SandboxStdioChannel(sandbox=ctx.services.sandbox, ctx=ctx, server=server)
        else:
            channel = IsolatedStdioContainerChannel(server=server, driver=self._docker_driver)

        await channel.open()
        client = McpClient(StdioMcpTransport(channel, timeout=timeout), timeout=timeout)
        try:
            await client.initialize()
        except Exception:
            await channel.aclose()
            raise
        return client

    async def _server(self, server_id: uuid.UUID | None) -> McpServer | None:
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
    """Канал stdio поверх кастомного `SandboxManager` (для тестов с фейк-песочницей)."""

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
        await self._check_isolation()
        await self._prepare_dir()
        await self._write_secrets()
        await self._spawn()

    async def write_line(self, line: str) -> None:
        await self._require_channel().write_line(line)

    async def read_line(self) -> str:
        return await self._require_channel().read_line()

    async def aclose(self) -> None:
        channel, self._channel = self._channel, None
        if channel is not None:
            await channel.aclose()

    def _require_channel(self) -> SandboxChannel:
        channel = self._channel
        if channel is None:
            raise McpClientError("Процесс stdio-сервера MCP не запущен", code=MCP_UNAVAILABLE)
        return channel

    async def _check_isolation(self) -> None:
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
        await self._exec(f"mkdir -p {self._dir}", user=self._server_user)
        await self._exec(f"chmod 700 {self._dir}", user=self._server_user)

    async def _write_secrets(self) -> None:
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
        result = await self._sandbox.exec(
            self._ctx, command, timeout_seconds=self._timeout, user=user, stdin=stdin
        )
        if result.exit_code != 0:
            raise McpClientError("Команда в песочнице завершилась с ошибкой", code=MCP_UNAVAILABLE)
        return result


def _validate_transport(transport: str) -> None:
    if transport not in (MCP_TRANSPORT_HTTP, MCP_TRANSPORT_STDIO):
        raise ValidationError(f"Неподдерживаемый транспорт MCP-сервера: {transport}")


def _validate_network_mode(network_mode: str) -> None:
    if network_mode not in MCP_NETWORK_MODES:
        allowed = ", ".join(MCP_NETWORK_MODES)
        raise ValidationError(f"Недопустимый режим сети MCP {network_mode!r}: допустимы {allowed}")


def validate_header_names(headers: Mapping[str, str]) -> None:
    """Проверяет HTTP-заголовки MCP: запрещает Host, Content-Length и CRLF."""

    for name, value in headers.items():
        if not name or not HEADER_NAME_PATTERN.match(name):
            raise ValidationError(f"Недопустимое имя HTTP-заголовка: {name!r}")
        if name.lower() in FORBIDDEN_HTTP_HEADERS:
            raise ValidationError(f"Запрещённый HTTP-заголовок MCP: {name}")
        if "\r" in value or "\n" in value or "\x00" in value:
            raise ValidationError(f"Значение заголовка {name} содержит управляющие символы")


def validate_env_names(env: Mapping[str, str]) -> None:
    for name in env:
        if not ENV_NAME_PATTERN.match(name):
            raise ValidationError(f"Недопустимое имя переменной окружения: {name}")


def _validate_approval(requires_approval: bool) -> None:
    if not requires_approval:
        raise ValidationError(
            "Тулзы MCP-сервера требуют подтверждения по умолчанию: глобально отключить нельзя"
        )


async def _validate_target(
    *, transport: str, url: str | None, command: str | None
) -> tuple[str | None, str | None]:
    if transport == MCP_TRANSPORT_HTTP:
        if not url:
            raise ValidationError("Адрес HTTP-сервера MCP обязателен")
        return await _normalize_url(url), command
    if not command:
        raise ValidationError("Команда stdio-сервера MCP обязательна")
    return url, command


async def _normalize_url(url: str) -> str:
    try:
        return await validate_provider_base_url(url)
    except ValidationError as exc:
        raise McpForbiddenAddressError(exc.message) from exc


def _encrypt_mapping(values: Mapping[str, str], aad: str) -> str | None:
    if not values:
        return None
    return encrypt_secret(json.dumps(dict(values), ensure_ascii=False), aad=aad)


def _decrypt_mapping(envelope: str, aad: str) -> dict[str, str]:
    raw = decrypt_secret(envelope, aad=aad)
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise McpClientError("Секреты MCP-сервера повреждены", code=MCP_ERROR) from exc
    if not isinstance(value, dict):
        raise McpClientError("Секреты MCP-сервера повреждены", code=MCP_ERROR)
    return {str(key): str(item) for key, item in value.items()}


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _parse_uid(output: str) -> int | None:
    for part in output.split():
        if part.isdigit():
            return int(part)
    return None
