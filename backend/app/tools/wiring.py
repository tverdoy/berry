"""Сборка исполнителя хода через протокол `ToolProvider` без импорта доменных слоёв (v2, D7).

Модуль не импортирует `app.office`, `app.workflow` и `app.coo`:
- `CoreToolProvider` регистрирует базовые тулзы кодирования, файловой системы, shell, git
  и саб-агентов;
- доменные провайдеры (`office`, `workflow`, `coo`) и резолвер контекста сессии
  подключаются в композиционном корне `app/bootstrap.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import AgentSession, AgentTurn
from app.agent.turns import FINAL_STATUSES
from app.core.config import Settings, get_settings
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.tools.builtin.coding import (
    ApplyPatchTool,
    DeleteFileTool,
    EditFileTool,
    GlobFilesTool,
    GrepSearchTool,
    MoveFileTool,
    ReadFileTool,
    WriteFileTool,
)
from app.tools.builtin.fs import FsListTool, FsReadTool, FsSearchTool, FsWriteTool
from app.tools.builtin.git import (
    GitCommitTool,
    GitDiffTool,
    GitLogTool,
    GitOpenPrTool,
    GitPushTool,
    GitStatusTool,
)
from app.tools.builtin.shell import ShellExecTool
from app.tools.builtin.subagent import SubagentSpawnTool
from app.tools.catalog import CORE_BUILTIN_SPECS
from app.tools.contracts import (
    BuiltinTool,
    ExecResult,
    McpService,
    SandboxChannel,
    SandboxDriver,
    SandboxManager,
    SandboxProcess,
    SandboxRunInfo,
    ToolBinding,
    ToolExecutor,
    ToolRegistryBuilder,
    ToolResult,
    ToolRoleScope,
    ToolRunContext,
    ToolServices,
    ToolSpec,
    TurnBootstrapContext,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.git.providers import GitHubProvider, GitProvider
from app.tools.git.service import GitToolService
from app.tools.hooks import (
    get_turn_context_resolver,
    registered_providers,
)
from app.tools.mcp.service import McpToolService
from app.tools.registry import TurnToolRegistry, build_registry
from app.tools.sandbox.agent_client import SandboxAgentClient
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.sandbox.git import HostGitService
from app.tools.sandbox.manager import SandboxManagerImpl

log = get_logger(__name__)

# Причина остановки песочницы при завершении хода.
REASON_TURN_FINISHED = "turn_finished"
REASON_WAITING_HUMAN = "waiting_human"

# Обнаружение тулзов MCP происходит до первого вызова: вызова тулза ещё нет.
DISCOVERY_TOOL_CALL_ID = uuid.UUID(int=0)


def sandbox_root(settings: Settings) -> Path:
    """Корень песочниц в виде абсолютного пути: от него зависят зеркала и рабочие копии."""

    return Path(settings.sandbox_root).resolve()


def core_builtin_tools() -> dict[str, BuiltinTool]:
    """Базовые реализации тулзов слоя `app.tools` (кодирование, fs, shell, git, subagent)."""

    tools: tuple[BuiltinTool, ...] = (
        ReadFileTool(),
        EditFileTool(),
        ApplyPatchTool(),
        WriteFileTool(),
        DeleteFileTool(),
        MoveFileTool(),
        GlobFilesTool(),
        GrepSearchTool(),
        FsReadTool(),
        FsListTool(),
        FsSearchTool(),
        FsWriteTool(),
        ShellExecTool(),
        GitStatusTool(),
        GitDiffTool(),
        GitLogTool(),
        GitCommitTool(),
        GitPushTool(),
        GitOpenPrTool(),
        SubagentSpawnTool(),
    )
    return {tool.name: tool for tool in tools}


class CoreToolProvider:
    """Провайдер базовых тулзов слоя `app.tools` (v2, D7)."""

    name = "core"

    def specs(self) -> Sequence[ToolSpec]:
        return CORE_BUILTIN_SPECS

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        _ = ctx
        for tool in core_builtin_tools().values():
            builder.register(tool)


def builtin_tools(ctx: TurnBootstrapContext | None = None) -> dict[str, BuiltinTool]:
    """Собирает все реализации встроенных тулзов из зарегистрированных `ToolProvider` (D7)."""

    builder = ToolRegistryBuilder()
    bootstrap_ctx = ctx or TurnBootstrapContext(
        workspace_id=uuid.UUID(int=0),
        project_id=uuid.UUID(int=0),
        session_id=uuid.UUID(int=0),
        turn_id=uuid.UUID(int=0),
    )
    providers = registered_providers()
    if not providers:
        CoreToolProvider().register_tools(builder, bootstrap_ctx)
    else:
        for provider in providers:
            provider.register_tools(builder, bootstrap_ctx)
    return builder.tools()


class _TurnSandbox:
    """Песочница корневого хода: вызовы саб-агентов идут в ту же песочницу (D9)."""

    __slots__ = ("_sandbox", "_session_id", "_turn_id")

    def __init__(
        self,
        sandbox: SandboxManager,
        *,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
    ) -> None:
        self._sandbox = sandbox
        self._session_id = session_id
        self._turn_id = turn_id

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        return await self._sandbox.ensure(self._root(ctx))

    async def agent_client(self, ctx: ToolRunContext) -> SandboxAgentClient | None:
        getter = getattr(self._sandbox, "agent_client", None)
        if callable(getter):
            client = await getter(self._root(ctx))
            if isinstance(client, SandboxAgentClient):
                return client
        return None

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        return await self._sandbox.exec(
            self._root(ctx),
            command,
            timeout_seconds=timeout_seconds,
            user=user,
            stdin=stdin,
        )

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        return await self._sandbox.spawn(self._root(ctx), command, user=user)

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        return await self._sandbox.open_channel(self._root(ctx), command, user=user)

    async def snapshot_wip(self, turn_id: uuid.UUID) -> str | None:
        fn = getattr(self._sandbox, "snapshot_wip", None)
        if callable(fn):
            result = await fn(turn_id)
            return str(result) if isinstance(result, str) else None
        return None

    async def stop(self, reason: str) -> None:
        await self._sandbox.stop(reason)

    def _root(self, ctx: ToolRunContext) -> ToolRunContext:
        if ctx.session_id == self._session_id and ctx.turn_id == self._turn_id:
            return ctx
        return replace(ctx, session_id=self._session_id, turn_id=self._turn_id)


class _TurnMcp:
    """MCP-сервис корневого хода: процессы stdio-серверов живут до конца хода (D8, D9)."""

    __slots__ = ("_mcp", "_session_id", "_turn_id")

    def __init__(
        self,
        mcp: McpService,
        *,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
    ) -> None:
        self._mcp = mcp
        self._session_id = session_id
        self._turn_id = turn_id

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        return await self._mcp.discover(session)

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        return await self._mcp.call(binding, arguments, self._root(ctx))

    async def aclose(self) -> None:
        await self._mcp.aclose()

    def _root(self, ctx: ToolRunContext) -> ToolRunContext:
        if ctx.session_id == self._session_id and ctx.turn_id == self._turn_id:
            return ctx
        return replace(ctx, session_id=self._session_id, turn_id=self._turn_id)


class _TurnExecutor(TurnToolExecutor):
    """Исполнитель хода: вместе с собой закрывает песочницу и транспорты MCP (D1, D5)."""

    def __init__(
        self,
        *,
        scope: TurnToolScope,
        services: ToolServices,
        settings: Settings,
        on_close: Callable[[], Awaitable[None]] | None,
        on_suspend: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(scope=scope, services=services, settings=settings)
        self._on_close = on_close
        self._on_suspend = on_suspend

    async def suspend_resources(self) -> None:
        """Фаза 1 durable suspend: останавливает контейнер и MCP без отмены батча/approval."""

        self.mark_suspended()
        if self._on_suspend is not None:
            await self._on_suspend()

    async def aclose(self) -> None:
        try:
            await super().aclose()
        finally:
            if self._on_close is not None:
                await self._on_close()


class TurnWiring:
    """Сборка хода: реестр тулзов, сервисы и фабрика исполнителя (D1, D3, D5, D8, D9)."""

    __slots__ = (
        "_closed",
        "_mcp",
        "_registry",
        "_role",
        "_sandbox",
        "_services",
        "_session_id",
        "_settings",
        "_system_prompt",
        "_turn_id",
    )

    def __init__(
        self,
        *,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        registry: TurnToolRegistry,
        services: ToolServices,
        sandbox: SandboxManager | None,
        mcp: McpService | None,
        settings: Settings | None = None,
        role: ToolRoleScope | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self._session_id = session_id
        self._turn_id = turn_id
        self._registry = registry
        self._services = services
        self._sandbox = sandbox
        self._mcp = mcp
        self._settings = settings if settings is not None else get_settings()
        self._role = role
        self._system_prompt = system_prompt
        self._closed = False

    @property
    def registry(self) -> TurnToolRegistry:
        return self._registry

    @property
    def services(self) -> ToolServices:
        return self._services

    @property
    def role(self) -> ToolRoleScope | None:
        return self._role

    @property
    def system_prompt(self) -> str | None:
        return self._system_prompt

    def executor_factory(self, scope: TurnToolScope) -> ToolExecutor:
        root = scope.session_id == self._session_id and scope.turn_id == self._turn_id
        return _TurnExecutor(
            scope=scope,
            services=self._services,
            settings=self._settings,
            on_close=self.aclose if root else None,
            on_suspend=self.suspend_resources if root else None,
        )

    async def suspend_resources(self) -> None:
        """Останавливает контейнер с причиной `waiting_human` и закрывает MCP-клиенты."""

        if self._closed:
            return
        self._closed = True
        if self._mcp is not None:
            try:
                await self._mcp.aclose()
            except Exception as exc:
                log.warning("wiring.mcp_close_failed", error=type(exc).__name__)
        if self._sandbox is not None:
            try:
                await self._sandbox.stop(REASON_WAITING_HUMAN)
            except Exception as exc:
                log.warning("wiring.sandbox_stop_failed", error=type(exc).__name__)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._mcp is not None:
            try:
                await self._mcp.aclose()
            except Exception as exc:
                log.warning("wiring.mcp_close_failed", error=type(exc).__name__)
        if self._sandbox is not None:
            try:
                await self._sandbox.stop(REASON_TURN_FINISHED)
            except Exception as exc:
                log.warning("wiring.sandbox_stop_failed", error=type(exc).__name__)


async def build_turn_wiring(
    *,
    turn_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    driver: SandboxDriver | None = None,
    git: HostGitService | None = None,
    provider: GitProvider | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    settings: Settings | None = None,
) -> TurnWiring | None:
    """Собирает исполнитель хода через зарегистрированные `ToolProvider` и хуки (v2, D7)."""

    config = settings if settings is not None else get_settings()
    factory = session_factory if session_factory is not None else get_session_factory()
    resolver = get_turn_context_resolver()

    async with factory() as session:
        turn = await session.get(AgentTurn, turn_id)
        agent_session = (
            await session.get(AgentSession, turn.session_id) if turn is not None else None
        )
        if turn is None or agent_session is None:
            return None
        if turn.status in FINAL_STATUSES or turn.cancel_requested:
            return None
        workspace_id = agent_session.workspace_id
        project_id = agent_session.project_id
        session_id = agent_session.id
        role_key = agent_session.role_key
        task_id = agent_session.task_id
        step_id = agent_session.step_id
        node_execution_id = agent_session.node_execution_id
        if resolver is not None:
            resolved = await resolver.resolve(session, agent_session=agent_session)
            role = resolved.role
            system_prompt = resolved.system_prompt
            in_workflow_run = resolved.in_workflow_run
            resolver_excluded = resolved.excluded_tools
            node_execution_id = resolved.node_execution_id or node_execution_id
            allowed_outcomes = resolved.allowed_outcomes
            output_schema = resolved.output_schema
        else:
            role = None
            system_prompt = None
            in_workflow_run = False
            resolver_excluded = ()
            allowed_outcomes = ()
            output_schema = None

    host_git = (
        git
        if git is not None
        else HostGitService(
            sandbox_root=sandbox_root(config),
            author_name=config.git_author_name,
            author_email=config.git_author_email,
            allow_local_repos=config.git_allow_local_repos,
        )
    )
    sandbox_driver = (
        driver
        if driver is not None
        else DockerSandboxDriver(
            output_max_bytes=config.sandbox_output_max_bytes,
            sandbox_root=config.sandbox_root,
            host_root=config.sandbox_host_root,
            daemon=sandbox_daemon(config),
        )
    )
    sandbox = SandboxManagerImpl(
        session_factory=factory,
        driver=sandbox_driver,
        git=host_git,
        settings=config,
    )
    turn_sandbox = _TurnSandbox(sandbox, session_id=session_id, turn_id=turn_id)
    git_service = GitToolService(
        session_factory=factory,
        git=host_git,
        provider=provider
        if provider is not None
        else GitHubProvider(base_url=config.git_api_base_url),
        settings=config,
    )
    discovery_ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=DISCOVERY_TOOL_CALL_ID,
        services=ToolServices(sandbox=turn_sandbox, git=git_service),
    )
    mcp = McpToolService(
        project_id=project_id,
        ctx=discovery_ctx,
        session_factory=factory,
        http_transport=http_transport,
    )
    turn_mcp = _TurnMcp(mcp, session_id=session_id, turn_id=turn_id)
    services = ToolServices(sandbox=turn_sandbox, git=git_service, mcp=turn_mcp)

    bootstrap_ctx = TurnBootstrapContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        role_key=role_key,
        task_id=task_id,
        step_id=step_id,
        node_execution_id=node_execution_id,
        in_workflow_run=in_workflow_run,
        allowed_outcomes=allowed_outcomes,
        output_schema=output_schema,
    )
    builder = ToolRegistryBuilder()
    providers = registered_providers()
    if not providers:
        CoreToolProvider().register_tools(builder, bootstrap_ctx)
    else:
        for tool_provider in providers:
            tool_provider.register_tools(builder, bootstrap_ctx)
    builtins = builder.tools()
    specs = builder.specs()
    excluded = tuple(dict.fromkeys((*resolver_excluded, *builder.excluded())))

    # Обнаружение тулзов MCP выполняется строго вне транзакции БД (D11).
    mcp_bindings: tuple[ToolBinding, ...] = ()
    if role is None or role.allow_mcp:
        mcp_bindings = await mcp.discover_detached()
    async with factory() as session:
        registry = await build_registry(
            session,
            project_id=project_id,
            builtins=builtins,
            mcp_bindings=mcp_bindings,
            specs=specs,
            role=role,
        )
        if excluded:
            registry = registry.scope(exclude=excluded)
    return TurnWiring(
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        services=services,
        sandbox=sandbox,
        mcp=mcp,
        settings=config,
        role=role,
        system_prompt=system_prompt,
    )


@asynccontextmanager
async def turn_wiring(
    *,
    turn_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    driver: SandboxDriver | None = None,
    git: HostGitService | None = None,
    provider: GitProvider | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    settings: Settings | None = None,
) -> AsyncIterator[TurnWiring | None]:
    """Сборка хода на время его исполнения: ресурсы закрываются на выходе (D1, D5)."""

    wiring = await build_turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        provider=provider,
        http_transport=http_transport,
        settings=settings,
    )
    try:
        yield wiring
    finally:
        if wiring is not None:
            await wiring.aclose()
