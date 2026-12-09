"""Сборка исполнителя хода: реализации тулзов, сервисы и реестр по политике проекта.

Модуль — единственное место, где ход получает настоящие сервисы слоя тулзов:
песочницу, git, MCP и реестр по политике проекта. Рантайм хода (`app.agent.runtime`)
знает только контракты, поэтому сборка живёт в слое тулзов, а воркер подключает её
одним вызовом (D1, D3).

Песочница и транспорты MCP принадлежат ходу и закрываются в любом исходе: успех,
отказ, отмена, таймаут (D1, D5). Саб-агенты работают в песочнице родителя и получают
те же сервисы, но закрывает их только корневой исполнитель хода (D9).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import AgentSession, AgentTurn
from app.agent.turns import FINAL_STATUSES
from app.coo.tools.imp_create import ImpCreateTool
from app.core.config import Settings, get_settings
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.office.contracts import RoleContext
from app.office.roles import OFFICE_TOOL_REQUEST_ACCEPTANCE, ROLE_CEO, get_role
from app.office.runner import turn_system_prompt
from app.office.tools.artifacts import ArtifactCreateTool, ArtifactListTool
from app.office.tools.ask_human import AskHumanTool
from app.office.tools.open_surface import OpenSurfaceTool
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.office.tools.tasks import HandoffTool, TaskCommentTool, TaskCreateTool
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
    ToolResult,
    ToolRunContext,
    ToolServices,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.git.providers import GitHubProvider, GitProvider
from app.tools.git.service import GitToolService
from app.tools.mcp.service import McpToolService
from app.tools.registry import TurnToolRegistry, build_registry
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.sandbox.git import HostGitService
from app.tools.sandbox.manager import SandboxManagerImpl
from app.workflow.contracts import ATTEMPT_ACTIVE_STATUSES
from app.workflow.models import NodeAttempt
from app.workflow.tools.handoff import WorkflowHandoffTool
from app.workflow.tools.plan import WorkflowPlanTool

log = get_logger(__name__)

# Причина остановки песочницы при завершении хода.
REASON_TURN_FINISHED = "turn_finished"

# Обнаружение тулзов MCP происходит до первого вызова: вызова тулза ещё нет.
DISCOVERY_TOOL_CALL_ID = uuid.UUID(int=0)


def sandbox_root(settings: Settings) -> Path:
    """Корень песочниц в виде абсолютного пути: от него зависят зеркала и рабочие копии."""

    return Path(settings.sandbox_root).resolve()


def builtin_tools() -> dict[str, BuiltinTool]:
    """Реализации встроенных тулзов каталога по именам (D3)."""

    tools: tuple[BuiltinTool, ...] = (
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
        # Тулзы офиса: реестр сужает их по набору роли (D2, D7).
        TaskCreateTool(),
        TaskCommentTool(),
        HandoffTool(),
        AskHumanTool(),
        RequestAcceptanceTool(),
        ArtifactCreateTool(),
        ArtifactListTool(),
        OpenSurfaceTool(),
        # Тулз планирования движка: он доступен только роли с правом планирования (D2, D6).
        WorkflowPlanTool(),
        # Тулз слоя COO: реестр сужает его до набора роли `coo` (D12, D13).
        ImpCreateTool(),
    )
    return {tool.name: tool for tool in tools}


def _turn_role(agent_session: AgentSession) -> RoleContext | None:
    """Контекст роли сессии хода: None — у сессии нет роли (D1, D4).

    Каталог ролей живёт в слое офиса, а слой тулзов берёт его по ключу сессии:
    неизвестный ключ означает обычную сессию без набора тулзов (D2).

    Основная сессия проекта — сессия ассистента: она исполняется в роли `ceo` с набором
    тулзов CEO (D4, «Роль ассистента»). Системный промпт хода собирает офис
    (`app.office.runner.turn_system_prompt`): он же решает, входит ли в промпт блок задачи.
    """

    if agent_session.role_key is None:
        assistant = get_role(ROLE_CEO)
        return assistant.to_context() if assistant is not None else None
    definition = get_role(agent_session.role_key)
    if definition is None:
        log.warning("wiring.role_unknown", role_key=agent_session.role_key)
        return None
    return definition.to_context()


async def _step_in_workflow_run(session: AsyncSession, *, step_id: uuid.UUID | None) -> bool:
    """Шаг принадлежит активной попытке прогона: в прогоне приёмка идёт через ноду (D6).

    Признак — попытка прогона со ссылкой на шаг и активным статусом: прогоны ведёт
    движок, а слой тулзов только спрашивает его о шаге сессии (D1).
    """

    if step_id is None:
        return False
    attempt_id = (
        await session.execute(
            select(NodeAttempt.id)
            .where(
                NodeAttempt.step_id == step_id,
                NodeAttempt.status.in_(ATTEMPT_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return attempt_id is not None


class _TurnSandbox:
    """Песочница корневого хода: вызовы саб-агентов идут в ту же песочницу (D9).

    Менеджер песочницы один на ход, а идентификаторы хода и сессии в его записях
    всегда принадлежат корневому ходу: ветка песочницы и запись `sandbox_runs` не зависят
    от того, кто обратился первым — родитель или его саб-агент.
    """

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
        """Создаёт песочницу при первом обращении и возвращает её состояние."""

        return await self._sandbox.ensure(self._root(ctx))

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в песочнице хода, создавая её при необходимости."""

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
        """Запускает долгоживущий процесс в песочнице хода."""

        return await self._sandbox.spawn(self._root(ctx), command, user=user)

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        """Открывает построчный канал к процессу в песочнице хода (D8)."""

        return await self._sandbox.open_channel(self._root(ctx), command, user=user)

    async def stop(self, reason: str) -> None:
        """Останавливает песочницу с указанием причины."""

        await self._sandbox.stop(reason)

    def _root(self, ctx: ToolRunContext) -> ToolRunContext:
        """Контекст корневого хода: песочница принадлежит ходу родителя (D9)."""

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
        """Тулзы MCP-серверов проекта; недоступный сервер пропускается."""

        return await self._mcp.discover(session)

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        """Вызывает тулз MCP-сервера в контексте корневого хода."""

        return await self._mcp.call(binding, arguments, self._root(ctx))

    async def aclose(self) -> None:
        """Закрывает транспорты клиента."""

        await self._mcp.aclose()

    def _root(self, ctx: ToolRunContext) -> ToolRunContext:
        """Контекст корневого хода: stdio-сервер запускается в песочнице родителя (D9)."""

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
    ) -> None:
        super().__init__(scope=scope, services=services, settings=settings)
        self._on_close = on_close

    async def aclose(self) -> None:
        """Освобождает ресурсы исполнителя и, для корневого хода, ресурсы сборки."""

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
        role: RoleContext | None = None,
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
        """Реестр тулзов хода: описания для модели и привязки по имени (D3)."""

        return self._registry

    @property
    def services(self) -> ToolServices:
        """Сервисы хода: песочница, git и MCP; саб-агент берётся из зависимостей хода (D9)."""

        return self._services

    @property
    def role(self) -> RoleContext | None:
        """Контекст роли сессии хода: у основной сессии — `ceo`, None — роль неизвестна (D1, D4)."""

        return self._role

    @property
    def system_prompt(self) -> str | None:
        """Системный промпт хода: промпт роли или None у сессии с неизвестной ролью (D4)."""

        return self._system_prompt

    def executor_factory(self, scope: TurnToolScope) -> ToolExecutor:
        """Исполнитель хода или саб-агента на общих сервисах (D1, D9).

        Ресурсы сборки закрывает только исполнитель корневого хода: завершение
        саб-агента не должно останавливать песочницу родителя.
        """

        root = scope.session_id == self._session_id and scope.turn_id == self._turn_id
        return _TurnExecutor(
            scope=scope,
            services=self._services,
            settings=self._settings,
            on_close=self.aclose if root else None,
        )

    async def aclose(self) -> None:
        """Закрывает транспорты MCP и останавливает песочницу: один раз, в любом исходе (D1, D5).

        Отказ закрытия не меняет итог уже завершённого хода: песочница, которую не
        удалось остановить, убирается периодической задачей `sandbox.cleanup` (D17).
        """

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
    """Собирает исполнитель хода: реестр, сервисы песочницы, git и MCP (D1, D3, D5, D8).

    None — ход не исполняется: его нет, он завершён или отменён до начала. Обнаружение
    тулзов MCP происходит в начале хода; недоступный сервер пропускается (D8).

    Сессия роли офиса задаёт набор тулзов реестра и системный промпт роли. Основная
    сессия проекта — сессия ассистента: она исполняется в роли `ceo` (D2, D4). Ход с
    неизвестной ролью получает весь каталог и встроенный промпт ассистента.
    """

    config = settings if settings is not None else get_settings()
    factory = session_factory if session_factory is not None else get_session_factory()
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
        # Роль сессии задаёт реестр хода, а промпт с контекстом шага собирает офис (D2, D4).
        role = _turn_role(agent_session)
        system_prompt = await turn_system_prompt(session, agent_session=agent_session)
        in_workflow_run = await _step_in_workflow_run(session, step_id=agent_session.step_id)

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
    # Контекст обнаружения: stdio-сервер запускается в песочнице хода, а вызова тулза
    # в этот момент ещё нет. Из сервисов ему нужна только песочница (D8).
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
    builtins = builtin_tools()
    if in_workflow_run:
        # В прогоне handoff выбирает ребро плана и пишет исход в попытку (D5).
        builtins = {**builtins, WorkflowHandoffTool.name: WorkflowHandoffTool()}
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
            role=role,
        )
        if in_workflow_run:
            # В прогоне приёмка приходит через ноду human_approval: тулз скрыт из реестра,
            # и его вызов даёт модели tool_not_found (D6).
            registry = registry.scope(exclude=(OFFICE_TOOL_REQUEST_ACCEPTANCE,))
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
