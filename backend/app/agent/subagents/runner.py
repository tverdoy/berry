"""Порождение саб-агента: дочерняя сессия, свой ход и урезанный реестр тулзов (D9).

Саб-агент — дочерняя сессия агента с собственным ходом: задание приходит сообщением
пользователя, ответ — сообщением ассистента. Набор тулзов сужается до набора роли
родительской сессии без `subagent_spawn` (глубина 1) и, если модель указала
`allowed_tools`, до перечисленных. Песочница — родительского хода, а расход моделей
пишется в сессию родителя с назначением `subagent` и ссылкой на дочернюю сессию.
"""

from __future__ import annotations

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
    compact_conversation,
    run_turn_loop,
    turn_cancel_probe,
)
from app.agent.sessions import create_subagent_session
from app.agent.stream import append_event, subagent_completed_data, subagent_started_data
from app.agent.subagents.deps import SubagentDeps
from app.agent.turns import FINAL_STATUSES, fail_turn, mark_running, start_child_turn
from app.core.config import get_settings
from app.core.db import session_scope
from app.events.publisher import publish
from app.identity.models import Project
from app.observability.metrics import record_subagent
from app.tools.contracts import (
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
MAX_ALLOWED_TOOLS = 32


class _SubagentRegistry:
    """Реестр саб-агента: подмножество тулзов родителя (D9)."""

    def __init__(self, parent: ToolRegistry, names: tuple[str, ...]) -> None:
        self._parent = parent
        self._names = names

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(item for item in self._parent.definitions() if item.name in self._names)

    def get(self, name: str) -> ToolBinding | None:
        if name not in self._names:
            return None
        return self._parent.get(name)


def build_subagent_registry(
    parent: ToolRegistry, *, allowed: Sequence[str] | None = None
) -> ToolRegistry:
    """Реестр саб-агента: набор роли без `subagent_spawn` и по списку разрешённых.

    Набор тулзов роли приходит в ход через реестр родителя: сборка хода сужает реестр
    до тулзов роли сессии, поэтому саб-агент получает те же тулзы, но без порождения
    саб-агентов (D2, D9).

    Вложенное порождение запрещено: тулз `subagent_spawn` в реестр саб-агента не
    попадает, поэтому модель получает ошибку вместо второй дочерней сессии (D9).
    Тулз вне набора роли саб-агенту неизвестен: его вызов получает `tool_not_found`.
    """

    names = [name for name in _known_names(parent) if name != SUBAGENT_TOOL_NAME]
    if allowed is not None:
        wanted = set(allowed)
        names = [name for name in names if name in wanted]
    return _SubagentRegistry(parent, tuple(names))


def _known_names(parent: ToolRegistry) -> tuple[str, ...]:
    """Имена тулзов, известные реестру родителя: и предложенные, и отключённые.

    Отключённый политикой проекта тулз остаётся известным реестру: вызов получает
    `tool_disabled`, а не `tool_not_found` (D3). Реестр без списка имён (подменённый
    в тестах) даёт только те тулзы, которые предложены модели.
    """

    known = cast("Callable[[], tuple[str, ...]] | None", getattr(parent, "names", None))
    if known is not None:
        return known()
    return tuple(item.name for item in parent.definitions())


class SubagentRunner:
    """Порождает дочернюю сессию и исполняет её ход (D9)."""

    def __init__(self, deps: SubagentDeps) -> None:
        self._deps = deps

    async def spawn(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запускает саб-агента и возвращает его ответ родителю.

        Отказ саб-агента возвращается результатом тулза с ошибкой: ход родителя
        продолжается (D9). Отмена родительского хода поднимает `ToolCancelled`:
        вызов переходит в отмену, а не в ошибку тулза.
        """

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
        child_session_id, child_turn_id = await self._create_child(ctx, task)
        await self._publish_started(ctx, child_session_id=child_session_id, task=task)
        status, answer, error_code = await self._run_child(
            ctx, child_session_id=child_session_id, child_turn_id=child_turn_id, registry=registry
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
            # Отменён родительский ход: вызов переходит в отмену, а не в ошибку (D9).
            raise ToolCancelled("Родительский ход отменён во время работы саб-агента")
        return ToolResult(
            content=f"Саб-агент завершился отказом ({error_code or status})",
            is_error=True,
            error_code=error_code or "subagent_failed",
        )

    async def _create_child(self, ctx: ToolRunContext, task: str) -> tuple[uuid.UUID, uuid.UUID]:
        """Дочерняя сессия и её ход: задание становится сообщением пользователя."""

        async with session_scope() as session:
            child = await create_subagent_session(
                session,
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                parent_session_id=ctx.session_id,
                parent_turn_id=ctx.turn_id,
                title=SUBAGENT_TITLE,
            )
            turn = await start_child_turn(session, agent_session=child, content=task)
            await mark_running(session, turn=turn)
            await _link_tool_call(session, tool_call_id=ctx.tool_call_id, child_session_id=child.id)
            return child.id, turn.id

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
        registry: ToolRegistry,
    ) -> tuple[str, str, str | None]:
        """Ход саб-агента: тот же цикл, что у хода родителя (D1).

        Расход пишется в сессию родителя с назначением `subagent`, а отмена родительского
        хода останавливает саб-агента (D9).
        """

        settings = get_settings()
        async with session_scope() as session:
            child = await session.get(AgentSession, child_session_id)
            if child is None:
                return TURN_FAILED, "", "child_session_missing"
            chain = await resolve_chain(
                session, workspace_id=ctx.workspace_id, project_id=ctx.project_id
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
            # Песочница и одобрения — родительского хода: у дочернего хода своя сессия,
            # но тот же контейнер и тот же родительский ход в учёте (D9).
            scope = TurnToolScope(
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                session_id=child_session_id,
                turn_id=ctx.turn_id,
                registry=registry,
                deadline=ctx.deadline,
            )
            executor = self._deps.executor_factory(scope)
        try:
            conversation = await compact_conversation(
                state,
                chain=chain,
                conversation=conversation,
                system_prompt=system_prompt,
                factory=self._deps.adapter_factory,
            )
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
            )
        except ProviderError as exc:
            # Отказ модели саб-агента — результат тулза с ошибкой, а не отказ хода
            # родителя: родитель продолжает работу (D9).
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
        answer = await _child_answer(child_session_id)
        error_code = None if status == TURN_SUCCEEDED else await _child_error_code(child_turn_id)
        return status, answer, error_code

    async def _fail_child(self, child_turn_id: uuid.UUID, error_code: str) -> None:
        """Отказ дочернего хода: модель не назначена или сессия недоступна."""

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


async def _child_answer(session_id: uuid.UUID) -> str:
    """Ответ саб-агента: последнее сообщение ассистента дочерней сессии."""

    async with session_scope() as session:
        result = await session.execute(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role == MESSAGE_ROLE_ASSISTANT,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(1)
        )
        message = result.scalar_one_or_none()
        return message.content if message is not None else ""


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
