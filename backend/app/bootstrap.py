"""Композиционный корень приложения `berry`: сборка `ToolProvider` и хуков v2 (D1, D3, D7).

Единственная точка, объединяющая `app.agent`, `app.tools`, `app.office`, `app.workflow`
и `app.coo`. Нижние слои не импортируют верхние и взаимодействуют исключительно через
зарегистрированные контракты и колбэки.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import AgentSession, AgentTurn, AgentUsage
from app.agent.runtime import register_role_alias_resolver, register_steering_loader
from app.agent.usage import register_usage_hook
from app.coo.tools.provider import CooToolProvider
from app.core.config import Settings
from app.office.contracts import ERROR_TASK_BUSY, TASK_FINAL_STATUSES
from app.office.models import Task
from app.office.profiles import known_profile_keys, resolve_profile
from app.office.roles import ROLE_CEO, ROLE_COORDINATOR, role_alias_candidates
from app.office.tasks import OfficeConflictError, OfficeValidationError
from app.office.tools.base import ERROR_INVALID_ARGUMENTS
from app.office.tools.provider import (
    OfficeApprovalBackend,
    OfficeTaskGitHook,
    OfficeToolProvider,
    OfficeTurnContextResolver,
)
from app.office.tools.tasks import StartedTaskExecution, set_task_execution_starter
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
from app.workflow.attempts import mark_waiting_human
from app.workflow.budgets import increment_run_spend_for_turn
from app.workflow.contracts import ATTEMPT_ACTIVE_STATUSES, ATTEMPT_RUNNING, RUN_ACTIVE_STATUSES
from app.workflow.models import ExecutionRun, NodeExecution
from app.workflow.plans import save_version
from app.workflow.playbooks import resolve_playbook, single_role_plan_definition
from app.workflow.runs import create_run, recompute_run_and_task_status
from app.workflow.steering import pop_pending_steering_notes_for_turn
from app.workflow.tools.provider import WorkflowToolProvider, resolve_active_node_context

_BOOTSTRAPPED = False


def _resolve_role_aliases(role_key: str | None) -> tuple[str | None, tuple[str, ...]]:
    """Возвращает целевой ключ профиля и резервные алиасы для `resolve_chain`."""

    if role_key is None:
        return ROLE_COORDINATOR, (ROLE_CEO,)
    candidates = role_alias_candidates(role_key)
    primary = candidates[0] if candidates else role_key
    fallbacks = tuple(item for item in candidates[1:] if item != primary)
    return primary, fallbacks


async def _on_usage_recorded(
    session: AsyncSession,
    _agent_session: AgentSession,
    turn: AgentTurn | None,
    usage_row: AgentUsage,
) -> None:
    """Атомарно обновляет `ExecutionRun.spent_cost_usd`/`spent_tokens` при каждой записи usage."""

    if turn is None:
        return
    tokens = int(usage_row.input_tokens or 0) + int(usage_row.output_tokens or 0)
    await increment_run_spend_for_turn(
        session,
        turn_id=turn.id,
        cost_usd=usage_row.cost if usage_row.currency in (None, "USD") else None,
        tokens=tokens,
    )


async def _on_turn_waiting_human(
    session: AsyncSession, turn_id: uuid.UUID, _wait_kind: str
) -> None:
    """Переводит `NodeExecution` в `waiting_human` и пересчитывает `ExecutionRun`/`Task`."""

    execution = (
        await session.execute(
            select(NodeExecution)
            .where(
                NodeExecution.turn_id == turn_id,
                NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if execution is None:
        return
    await mark_waiting_human(session, attempt=execution)
    run = await session.get(ExecutionRun, execution.run_id)
    if run is not None:
        await recompute_run_and_task_status(session, run=run)


async def _on_turn_resumed(session: AsyncSession, turn_id: uuid.UUID) -> None:
    """Возвращает `NodeExecution` из `waiting_human` в `running` при возобновлении хода."""

    execution = (
        await session.execute(
            select(NodeExecution)
            .where(
                NodeExecution.turn_id == turn_id,
                NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if execution is None:
        return
    if execution.status != ATTEMPT_RUNNING:
        execution.status = ATTEMPT_RUNNING
        await session.flush()
    run = await session.get(ExecutionRun, execution.run_id)
    if run is not None:
        await recompute_run_and_task_status(session, run=run)


async def _load_steering_for_turn(session: AsyncSession, turn_id: uuid.UUID) -> list[str]:
    return await pop_pending_steering_notes_for_turn(session, turn_id=turn_id)


async def _start_task_execution(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    playbook_slug: str | None = None,
    to_role: str | None = None,
    from_role: str | None = None,
    input_payload: dict[str, Any] | None = None,
) -> StartedTaskExecution:
    """Единая точка старта `ExecutionRun` по плейбуку или одному профилю (из тулзов офиса)."""

    if task.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(
            "Завершённую или отменённую задачу нельзя запустить повторно",
            office_code=ERROR_TASK_BUSY,
        )
    active_run = (
        await session.execute(
            select(ExecutionRun.id)
            .where(
                ExecutionRun.task_id == task.id,
                ExecutionRun.status.in_(RUN_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if active_run is not None:
        raise OfficeConflictError(
            "У задачи уже есть активный прогон",
            office_code=ERROR_TASK_BUSY,
        )

    known_roles = await known_profile_keys(
        session, workspace_id=workspace_id, project_id=task.project_id
    )
    resolved_slug: str | None = None
    resolved_role: str | None = None

    if playbook_slug is not None:
        playbook = await resolve_playbook(
            session,
            workspace_id=workspace_id,
            project_id=task.project_id,
            slug=playbook_slug,
        )
        if playbook is None or not playbook.enabled:
            raise OfficeValidationError(
                f"Плейбук `{playbook_slug}` не найден или отключён",
                office_code=ERROR_INVALID_ARGUMENTS,
            )
        definition = dict(playbook.definition)
        resolved_slug = playbook.slug
    elif to_role is not None:
        profile = await resolve_profile(
            session,
            workspace_id=workspace_id,
            project_id=task.project_id,
            role_key=to_role,
        )
        if profile is None:
            raise OfficeValidationError(
                f"Профиль `{to_role}` не найден в проекте",
                office_code=ERROR_INVALID_ARGUMENTS,
            )
        resolved_role = profile.role_key
        definition = single_role_plan_definition(role_key=resolved_role, title=profile.name)
    else:
        raise OfficeValidationError(
            "Укажите playbook_slug или to_role",
            office_code=ERROR_INVALID_ARGUMENTS,
        )

    version = await save_version(
        session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=definition,
        known_roles=known_roles,
    )
    run = await create_run(
        session,
        workspace_id=workspace_id,
        task_id=task.id,
        version_id=version.id,
        playbook_slug=resolved_slug,
        initial_payload=input_payload,
        from_role=from_role,
    )
    return StartedTaskExecution(
        run_id=run.id,
        version_id=version.id,
        playbook_slug=resolved_slug,
        start_node_key=str(version.definition.get("start", "")),
        to_role=resolved_role,
    )


def ensure_bootstrapped(*, force: bool = False) -> None:
    """Идемпотентно регистрирует провайдеры тулзов и доменные хуки приложения."""

    global _BOOTSTRAPPED
    if _BOOTSTRAPPED and not force:
        return
    register_tool_provider(CoreToolProvider())
    register_tool_provider(OfficeToolProvider())
    register_tool_provider(WorkflowToolProvider())
    register_tool_provider(CooToolProvider())
    set_approval_backend(
        OfficeApprovalBackend(
            on_waiting_human=_on_turn_waiting_human,
            on_resumed=_on_turn_resumed,
        )
    )
    set_task_git_hook(OfficeTaskGitHook())
    set_turn_context_resolver(
        OfficeTurnContextResolver(workflow_resolver=resolve_active_node_context)
    )
    set_task_execution_starter(_start_task_execution)
    register_usage_hook(_on_usage_recorded)
    register_steering_loader(_load_steering_for_turn)
    register_role_alias_resolver(_resolve_role_aliases)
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
