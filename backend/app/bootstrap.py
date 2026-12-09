"""Композиционный корень приложения `berry`: сборка `ToolProvider` и хуков (v2, D7).

Единственная точка, объединяющая `app.tools`, `app.office`, `app.workflow` и `app.coo`.
Слой `app.tools` не знает о доменных слоях и взаимодействует с ними исключительно
через контракты `ToolProvider`, `ApprovalBackend`, `TaskGitHook` и `TurnContextResolver`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.coo.tools.provider import CooToolProvider
from app.core.config import Settings
from app.office.tools.provider import (
    OfficeApprovalBackend,
    OfficeTaskGitHook,
    OfficeToolProvider,
    OfficeTurnContextResolver,
)
from app.tools.contracts import BuiltinTool, SandboxDriver, ToolSpec, TurnBootstrapContext
from app.tools.git.providers import GitProvider
from app.tools.hooks import (
    register_tool_provider,
    registered_tool_specs,
    set_approval_backend,
    set_task_git_hook,
    set_turn_context_resolver,
)
from app.tools.sandbox.git import HostGitService
from app.tools.wiring import (
    CoreToolProvider,
    TurnWiring,
    builtin_tools,
)
from app.tools.wiring import (
    build_turn_wiring as _build_turn_wiring,
)
from app.tools.wiring import (
    turn_wiring as _turn_wiring,
)
from app.workflow.tools.provider import WorkflowToolProvider, is_step_in_workflow_run

_BOOTSTRAPPED = False


def ensure_bootstrapped(*, force: bool = False) -> None:
    """Идемпотентно регистрирует провайдеры тулзов и доменные хуки приложения."""

    global _BOOTSTRAPPED
    if _BOOTSTRAPPED and not force:
        return
    register_tool_provider(CoreToolProvider())
    register_tool_provider(OfficeToolProvider())
    register_tool_provider(WorkflowToolProvider())
    register_tool_provider(CooToolProvider())
    set_approval_backend(OfficeApprovalBackend())
    set_task_git_hook(OfficeTaskGitHook())
    set_turn_context_resolver(OfficeTurnContextResolver(workflow_check=is_step_in_workflow_run))
    _BOOTSTRAPPED = True


def all_tool_specs() -> tuple[ToolSpec, ...]:
    """Полный каталог спецификаций тулзов всех зарегистрированных слоёв."""

    ensure_bootstrapped()
    return registered_tool_specs()


def all_builtin_tools(ctx: TurnBootstrapContext | None = None) -> dict[str, BuiltinTool]:
    """Все реализации встроенных тулзов всех зарегистрированных слоёв."""

    ensure_bootstrapped()
    return builtin_tools(ctx)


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
    """Собирает ход, предварительно гарантируя регистрацию всех `ToolProvider`."""

    ensure_bootstrapped()
    return await _build_turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        provider=provider,
        http_transport=http_transport,
        settings=settings,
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
    """Контекстный менеджер сборки хода с гарантированной композицией провайдеров."""

    ensure_bootstrapped()
    async with _turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        provider=provider,
        http_transport=http_transport,
        settings=settings,
    ) as wiring:
        yield wiring
