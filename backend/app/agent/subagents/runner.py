"""Порождение саб-агента v2: `child_turn_id`, наследование роли/цепочки и таймаут (D8, D9).

Ключевые исправления v2:
- `TurnToolScope` дочернего хода получает `turn_id=child_turn_id` и `is_subagent=True`:
  очистка при завершении саб-агента затрагивает ТОЛЬКО дочерний ход и никогда не отменяет
  открытые вызовы/подтверждения родителя.
- Дочерняя сессия наследует `role_key` и цепочку моделей родителя.
- Исполнение саб-агента ограничено отдельным таймаутом `BERRY_AGENT_SUBAGENT_TIMEOUT_SECONDS`.
- Возвращается полный структурированный итог работы саб-агента, а расход агрегируется в
  родительском ходе (`STREAM_TURN_COMPLETED` / `GET .../usage`).
- Интерактивное подтверждение в саб-агенте запрещено: `approval_required` тулзы скрываются
  из `definitions()`, а при явном вызове получают `subagent_approval_not_supported`.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import ToolDefinition
from app.agent.assignments import resolve_chain
from app.agent.context import CompactionError, build_system_prompt, load_conversation
from app.agent.errors import ProviderError
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_SUBAGENT_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_SUCCEEDED,
    USAGE_PURPOSE_SUBAGENT,
    AgentMessage,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import (
    COMPACTION_FAILED_CODE,
    MODEL_NOT_CONFIGURED_CODE,
    TurnState,
    UsageTarget,
    run_turn_loop,
    turn_cancel_probe,
)
from app.agent.sessions import create_subagent_session
from app.agent.stream import append_event, subagent_completed_data, subagent_started_data
from app.agent.subagents.deps import SubagentDeps
from app.agent.turns import FINAL_STATUSES, cancel_turn, fail_turn, mark_running, start_child_turn
from app.core.config import get_settings
from app.core.db import session_scope
from app.events.publisher import publish
from app.identity.models import Project
from app.observability.metrics import record_subagent
from app.tools.contracts import (
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolBinding,
    ToolCancelled,
    ToolRegistry,
    ToolResult,
    ToolRunContext,
    ToolsError,
    TurnToolScope,
)
from app.tools.events import SUBAGENT_COMPLETED, SUBAGENT_STARTED
from app.tools.models import AgentToolCall

SUBAGENT_TOOL_NAME = "subagent_spawn"
SUBAGENT_TITLE = "Саб-агент"
SUBAGENT_EMPTY_ANSWER = "Саб-агент не ответил"
SUBAGENT_TIMEOUT_CODE = "subagent_timeout"
MAX_ALLOWED_TOOLS = 32
MAX_SUMMARY_CHARS = 16_000


class _SubagentRegistry:
    """Реестр саб-агента: тулзы родителя без `subagent_spawn` и `approval_required`."""

    def __init__(self, parent: ToolRegistry, names: tuple[str, ...]) -> None:
        self._parent = parent
        self._names = names

    def definitions(self) -> tuple[ToolDefinition, ...]:
        mode_fn = cast("Callable[[str], str | None] | None", getattr(self._parent, "mode", None))
        result: list[ToolDefinition] = []
        for item in self._parent.definitions():
            if item.name not in self._names:
                continue
            # Скрываем из описаний модели тулзы, требующие интерактивного подтверждения.
            if mode_fn is not None and mode_fn(item.name) == TOOL_MODE_APPROVAL_REQUIRED:
                continue
            result.append(item)
        return tuple(result)

    def get(self, name: str) -> ToolBinding | None:
        if name not in self._names:
            return None
        return self._parent.get(name)

    def mode(self, name: str) -> str | None:
        mode_fn = cast("Callable[[str], str | None] | None", getattr(self._parent, "mode", None))
        return mode_fn(name) if mode_fn is not None else None

    def command_rules(self, name: str) -> Any:
        rules_fn = cast("Callable[[str], Any] | None", getattr(self._parent, "command_rules", None))
        return rules_fn(name) if rules_fn is not None else None


def build_subagent_registry(
    parent: ToolRegistry, *, allowed: Sequence[str] | None = None
) -> ToolRegistry:
    """Реестр саб-агента: набор роли без `subagent_spawn` и по списку разрешённых (D9)."""

    names = [name for name in _known_names(parent) if name != SUBAGENT_TOOL_NAME]
    if allowed is not None:
        wanted = set(allowed)
        names = [name for name in names if name in wanted]
    return _SubagentRegistry(parent, tuple(names))


def _known_names(parent: ToolRegistry) -> tuple[str, ...]:
    """Имена тулзов, известные реестру родителя: и предложенные, и отключённые."""

    known = cast("Callable[[], tuple[str, ...]] | None", getattr(parent, "names", None))
    if known is not None:
        return known()
    return tuple(item.name for item in parent.definitions())


class SubagentRunner:
    """Порождает дочернюю сессию и исполняет её ход с изоляцией `child_turn_id` (D8, D9)."""

    def __init__(self, deps: SubagentDeps) -> None:
        self._deps = deps

    async def spawn(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запускает саб-агента и возвращает его структурированный итог родителю."""

        task = _task_text(arguments)
        if not task:
            return ToolResult(
                content="Задание саб-агента не задано",
                is_error=True,
                error_code="invalid_arguments",
            )
        if self._deps.scope is None:
            return ToolResult(
                content="Порождение саб-агента недоступно в этом ходе",
                is_error=True,
                error_code="subagent_unavailable",
            )
        allowed = _allowed_tools(arguments)
        registry = build_subagent_registry(self._deps.scope.registry, allowed=allowed)
        started = time.monotonic()
        child_session_id, child_turn_id, parent_role_key = await self._create_child(ctx, task)
        await self._publish_started(ctx, child_session_id=child_session_id, task=task)
        status, answer, error_code = await self._run_child(
            ctx,
            child_session_id=child_session_id,
            child_turn_id=child_turn_id,
            parent_role_key=parent_role_key,
            registry=registry,
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        await self._publish_completed(
            ctx,
            child_session_id=child_session_id,
            status=status,
            duration_ms=duration_ms,
            result_length=len(answer),
            error_code=error_code,
        )
        record_subagent(result=status)
        if status == TURN_SUCCEEDED:
            return ToolResult(content=answer or SUBAGENT_EMPTY_ANSWER)
        if status == TURN_CANCELLED:
            raise ToolCancelled("Родительский ход отменён во время работы саб-агента")
        return ToolResult(
            content=f"Саб-агент завершился отказом ({error_code or status})",
            is_error=True,
            error_code=error_code or "subagent_failed",
        )

    async def _create_child(
        self, ctx: ToolRunContext, task: str
    ) -> tuple[uuid.UUID, uuid.UUID, str | None]:
        """Дочерняя сессия (наследует `role_key` родителя) и её ход."""

        async with session_scope() as session:
            parent_session = await session.get(AgentSession, ctx.session_id)
            parent_role_key = parent_session.role_key if parent_session is not None else None
            child = await create_subagent_session(
                session,
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                parent_session_id=ctx.session_id,
                parent_turn_id=ctx.turn_id,
                title=SUBAGENT_TITLE,
            )
            if parent_role_key is not None:
                child.role_key = parent_role_key
                await session.flush()
            turn = await start_child_turn(session, agent_session=child, content=task)
            await mark_running(session, turn=turn)
            await _link_tool_call(session, tool_call_id=ctx.tool_call_id, child_session_id=child.id)
            return child.id, turn.id, parent_role_key

    async def _publish_started(
        self, ctx: ToolRunContext, *, child_session_id: uuid.UUID, task: str
    ) -> None:
        """Событие event log и событие потока родителя о запуске саб-агента."""

        async with session_scope() as session:
            await publish(
                session,
                event_type=SUBAGENT_STARTED,
                payload={
                    "entity_id": str(child_session_id),
                    "session_id": str(ctx.session_id),
                    "turn_id": str(ctx.turn_id),
                    "task_length": len(task),
                },
                idempotency_key=f"subagent:{child_session_id}:started",
                workspace_id=ctx.workspace_id,
            )
            await append_event(
                session,
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                type=STREAM_SUBAGENT_STARTED,
                data=dict(
                    subagent_started_data(
                        subagent_session_id=child_session_id,
                        tool_call_id=ctx.tool_call_id,
                        turn_id=ctx.turn_id,
                        name=SUBAGENT_TITLE,
                    )
                ),
            )

    async def _publish_completed(
        self,
        ctx: ToolRunContext,
        *,
        child_session_id: uuid.UUID,
        status: str,
        duration_ms: int,
        result_length: int,
        error_code: str | None,
    ) -> None:
        """Событие event log и событие потока родителя о завершении саб-агента."""

        async with session_scope() as session:
            await publish(
                session,
                event_type=SUBAGENT_COMPLETED,
                payload={
                    "entity_id": str(child_session_id),
                    "session_id": str(ctx.session_id),
                    "turn_id": str(ctx.turn_id),
                    "status": status,
                    "duration_ms": duration_ms,
                    "result_length": result_length,
                    "error_code": error_code,
                },
                idempotency_key=f"subagent:{child_session_id}:completed",
                workspace_id=ctx.workspace_id,
            )
            await append_event(
                session,
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                type=STREAM_SUBAGENT_COMPLETED,
                data=dict(
                    subagent_completed_data(
                        subagent_session_id=child_session_id,
                        tool_call_id=ctx.tool_call_id,
                        turn_id=ctx.turn_id,
                        name=SUBAGENT_TITLE,
                        status=status,
                        duration_ms=duration_ms,
                        result_length=result_length,
                    )
                ),
            )

    async def _run_child(
        self,
        ctx: ToolRunContext,
        *,
        child_session_id: uuid.UUID,
        child_turn_id: uuid.UUID,
        parent_role_key: str | None,
        registry: ToolRegistry,
    ) -> tuple[str, str, str | None]:
        """Ход саб-агента с собственным `child_turn_id`, наследованием роли и таймаутом."""

        settings = get_settings()
        async with session_scope() as session:
            child = await session.get(AgentSession, child_session_id)
            if child is None:
                return TURN_FAILED, "", "child_session_missing"
            # Наследуем цепочку моделей родительского профиля/роли (D8).
            chain = await resolve_chain(
                session,
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                role_key=parent_role_key,
            )
            project = await session.get(Project, ctx.project_id)
            system_prompt = build_system_prompt(project.name if project is not None else "проект")
            conversation = await load_conversation(
                session, agent_session=child, system_prompt=system_prompt
            )
        if not chain:
            await self._fail_child(child_turn_id, MODEL_NOT_CONFIGURED_CODE)
            return TURN_FAILED, "", MODEL_NOT_CONFIGURED_CODE

        state = TurnState(
            turn_id=child_turn_id,
            session_id=child_session_id,
            workspace_id=ctx.workspace_id,
            project_id=ctx.project_id,
        )
        executor = None
        if self._deps.executor_factory is not None:
            # Привязываем исполнитель к `child_turn_id` и `is_subagent=True`:
            # `executor.aclose()` очистит ТОЛЬКО дочерний ход, а не родительский!
            scope = TurnToolScope(
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                session_id=child_session_id,
                turn_id=child_turn_id,
                registry=registry,
                deadline=ctx.deadline,
                is_subagent=True,
            )
            executor = self._deps.executor_factory(scope)
        try:
            async with asyncio.timeout(settings.agent_subagent_timeout_seconds):
                status = await run_turn_loop(
                    state,
                    chain=chain,
                    conversation=conversation,
                    system_prompt=system_prompt,
                    registry=registry,
                    factory=self._deps.adapter_factory,
                    executor=executor,
                    probe=turn_cancel_probe(ctx.turn_id),
                    usage_target=UsageTarget(
                        session_id=ctx.session_id,
                        turn_id=ctx.turn_id,
                        purpose=USAGE_PURPOSE_SUBAGENT,
                        subagent_session_id=child_session_id,
                    ),
                    max_iterations=settings.agent_subagent_max_iterations,
                    allow_durable_suspend=False,
                )
        except asyncio.CancelledError:
            await self._cancel_child(child_turn_id)
            raise
        except TimeoutError:
            await self._fail_child(child_turn_id, SUBAGENT_TIMEOUT_CODE)
            return TURN_FAILED, "", SUBAGENT_TIMEOUT_CODE
        except ProviderError as exc:
            await self._fail_child(child_turn_id, exc.code.value)
            return TURN_FAILED, "", exc.code.value
        except CompactionError:
            await self._fail_child(child_turn_id, COMPACTION_FAILED_CODE)
            return TURN_FAILED, "", COMPACTION_FAILED_CODE
        except ToolsError as exc:
            await self._fail_child(child_turn_id, exc.code)
            return TURN_FAILED, "", exc.code
        finally:
            if executor is not None:
                await executor.aclose()
        answer = await _child_summary(child_session_id)
        error_code = None if status == TURN_SUCCEEDED else await _child_error_code(child_turn_id)
        return status, answer, error_code

    async def _cancel_child(self, child_turn_id: uuid.UUID) -> None:
        """Отмена дочернего хода при немедленной отмене родителя через `CancelledError`."""

        async with session_scope() as session:
            turn = await session.get(AgentTurn, child_turn_id)
            if turn is None or turn.status in FINAL_STATUSES:
                return
            await cancel_turn(session, turn=turn)

    async def _fail_child(self, child_turn_id: uuid.UUID, error_code: str) -> None:
        """Отказ дочернего хода: модель не назначена или таймаут/сбой провайдера."""

        async with session_scope() as session:
            turn = await session.get(AgentTurn, child_turn_id)
            if turn is None or turn.status in FINAL_STATUSES:
                return
            await fail_turn(session, turn=turn, error_code=error_code)


async def _link_tool_call(
    session: AsyncSession, *, tool_call_id: uuid.UUID, child_session_id: uuid.UUID
) -> None:
    """Связывает вызов тулза с дочерней сессией: API показывает саб-агента (D14)."""

    call = await session.get(AgentToolCall, tool_call_id)
    if call is None:
        return
    call.subagent_session_id = child_session_id
    await session.flush()


async def _child_summary(session_id: uuid.UUID) -> str:
    """Полный структурированный итог саб-агента по всем его текстовым ответам (D8)."""

    async with session_scope() as session:
        result = await session.execute(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role == MESSAGE_ROLE_ASSISTANT,
            )
            .order_by(AgentMessage.seq)
        )
        messages = list(result.scalars().all())
        parts = [msg.content.strip() for msg in messages if msg.content and msg.content.strip()]
        if not parts:
            return ""
        combined = "\n\n".join(parts)
        if len(combined) > MAX_SUMMARY_CHARS:
            return combined[:MAX_SUMMARY_CHARS] + "\n[... truncated ...]"
        return combined


async def _child_error_code(child_turn_id: uuid.UUID) -> str | None:
    """Код отказа дочернего хода."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, child_turn_id)
        return turn.error_code if turn is not None else None


def _task_text(arguments: dict[str, Any]) -> str:
    """Задание саб-агента из аргументов тулза."""

    value = arguments.get("task")
    return value.strip() if isinstance(value, str) else ""


def _allowed_tools(arguments: dict[str, Any]) -> list[str] | None:
    """Список разрешённых тулзов: None — берутся тулзы родителя."""

    value = arguments.get("allowed_tools")
    if value is None:
        return None
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()][
        :MAX_ALLOWED_TOOLS
    ]
