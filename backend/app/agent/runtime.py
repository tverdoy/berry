"""Исполнение хода агента в воркере: поток, отмена, таймауты и восстановление (D1, D3).

Ход исполняется вне транзакции запроса: перед записью каждого фрагмента воркер в короткой
транзакции читает строку хода, поэтому отмена пользователем видна сразу, а долгий вызов
модели не держит соединение пула. События потока пишутся в `agent_stream_events`,
доменные переходы хода — событиями event log в той же транзакции, что и состояние.

Многошаговый ход (D1): вызов модели с описаниями тулзов, сбор вызовов, исполнение по
порядку, результаты в контекст и снова вызов модели — пока модель не ответит без вызовов.
Число итераций ограничено настройкой, каждый вызов модели пишет свой расход, а итог хода
содержит суммарные токены.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import Message, TextDelta, ToolCall, Usage
from app.agent.assignments import ResolvedModel, resolve_chain
from app.agent.context import (
    CompactionError,
    Conversation,
    build_system_prompt,
    compaction_plan,
    load_conversation,
    needs_compaction,
    rebuild_conversation,
    store_summary,
    summarize_history,
    to_request_message,
)
from app.agent.errors import ProviderError
from app.agent.loop import RESULT_SUCCESS, AdapterFactory, Attempt, build_adapter, call_model
from app.agent.messages import ToolResultRecord, add_message, add_tool_result_message
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    STREAM_DELTA,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    USAGE_PURPOSE_TURN,
    AgentMessage,
    AgentSession,
    AgentTurn,
)
from app.agent.stream import append_event, collect_turn_text, turn_completed_data
from app.agent.subagents.deps import SubagentDeps, subagent_deps
from app.agent.turns import FINAL_STATUSES, cancel_turn, complete_turn, fail_turn, mark_running
from app.agent.usage import calculate_cost, record_usage
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import get_logger
from app.identity.models import Project
from app.observability.metrics import record_turn
from app.tools.contracts import (
    EMPTY_TOOL_REGISTRY,
    ApprovalExpired,
    ToolCallRequest,
    ToolCancelled,
    ToolExecutor,
    ToolExecutorFactory,
    ToolOutcome,
    ToolRegistry,
    ToolsError,
    TurnToolScope,
)
from app.tools.models import AgentToolCall

log = get_logger(__name__)

TURN_TIMEOUT_CODE = "turn_timeout"
WORKER_INTERRUPTED_CODE = "worker_interrupted"
UNEXPECTED_TOOL_CALL_CODE = "unexpected_tool_call"
COMPACTION_FAILED_CODE = "compaction_failed"
MODEL_NOT_CONFIGURED_CODE = "model_not_configured"
TOOL_ITERATION_LIMIT_CODE = "tool_iteration_limit"
APPROVAL_TIMEOUT_CODE = "approval_timeout"

# Коды исполнителя, которые означают истечение срока подтверждения: ход отказывает.
_APPROVAL_EXPIRED_CODES = frozenset({"approval_expired", APPROVAL_TIMEOUT_CODE})

# Проверка отмены: читает состояние хода в уже открытой транзакции.
CancelProbe = Callable[[AsyncSession], Awaitable[bool]]


@dataclass(slots=True)
class TurnState:
    """Накопленное состояние исполнения хода: текст, попытки, usage и модель."""

    turn_id: uuid.UUID
    session_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    text: str = ""
    # Сколько символов текста уже сохранено в сообщениях сессии.
    saved_length: int = 0
    attempts: list[Attempt] = field(default_factory=list)
    usage: Usage | None = None
    model: ResolvedModel | None = None
    served_model: str | None = None
    deadline: datetime | None = None
    tool_calls: int = 0
    iterations: int = 0
    result: str = TURN_FAILED


@dataclass(frozen=True, slots=True)
class ToolStep:
    """Итог исполнения вызовов итерации: результаты, отмена и код отказа."""

    outcomes: tuple[ToolOutcome, ...] = ()
    count: int = 0
    cancelled: bool = False
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class UsageTarget:
    """Куда пишется расход вызовов модели: сессия, ход и назначение (D9)."""

    session_id: uuid.UUID
    turn_id: uuid.UUID | None
    purpose: str = USAGE_PURPOSE_TURN
    subagent_session_id: uuid.UUID | None = None


def _session_header(state: TurnState) -> str | None:
    """Стабильный идентификатор диалога для шлюзов, которые маршрутизируют по сессии."""

    return str(state.session_id) if state.session_id is not None else None


async def execute_turn(
    *,
    turn_id: uuid.UUID,
    job_id: uuid.UUID | None = None,
    attempt: int = 1,
    registry: ToolRegistry = EMPTY_TOOL_REGISTRY,
    factory: AdapterFactory | None = None,
    executor_factory: ToolExecutorFactory | None = None,
    system_prompt: str | None = None,
) -> str:
    """Исполняет ход и возвращает его итоговое состояние.

    Отказ хода — нормальный исход: состояние и событие пишутся в БД, исключение наружу не
    поднимается. Исключение означает сбой исполнителя: задача уйдёт на повтор, а ход
    останется в `running` и будет переведён в `failed` после потери lease.

    `executor_factory` собирает исполнитель вызовов тулзов на ход: без него тулзов у
    хода нет, и неожиданный вызов тулза завершает ход отказом (D11).

    `system_prompt` — системный промпт хода: сборка хода передаёт его для сессии
    роли офиса, а без него ход берёт встроенный промпт ассистента (D1, D4).
    """

    settings = get_settings()
    state = TurnState(turn_id=turn_id)
    started = time.monotonic()
    try:
        async with asyncio.timeout(settings.agent_turn_timeout_seconds):
            await _run(
                state,
                job_id=job_id,
                attempt=attempt,
                registry=registry,
                factory=factory,
                executor_factory=executor_factory,
                system_prompt=system_prompt,
            )
    except TimeoutError:
        state.result = await _finish(state, error_code=TURN_TIMEOUT_CODE)
    except CompactionError:
        state.result = await _finish(state, error_code=COMPACTION_FAILED_CODE)
    except ProviderError as exc:
        state.result = await _finish(state, error_code=exc.code.value)
    except ApprovalExpired:
        state.result = await _finish(state, error_code=APPROVAL_TIMEOUT_CODE)
    except ToolsError as exc:
        state.result = await _finish(state, error_code=exc.code)
    duration = time.monotonic() - started
    record_turn(result=state.result, duration=duration)
    log.info(
        "agent.turn_finished",
        turn_id=str(turn_id),
        result=state.result,
        attempts=len(state.attempts),
        tool_calls=state.tool_calls,
        iterations=state.iterations,
        duration_ms=round(duration * 1000, 2),
    )
    return state.result


async def _run(
    state: TurnState,
    *,
    job_id: uuid.UUID | None,
    attempt: int,
    registry: ToolRegistry,
    factory: AdapterFactory | None,
    executor_factory: ToolExecutorFactory | None,
    system_prompt: str | None = None,
) -> None:
    if not await _begin(state, job_id=job_id, attempt=attempt):
        return
    prepared = await _prepare(state, system_prompt=system_prompt)
    if prepared is None:
        state.result = TURN_FAILED
        return
    chain, conversation, system_prompt = prepared
    if not chain:
        state.result = await _finish(state, error_code=MODEL_NOT_CONFIGURED_CODE)
        return

    conversation = await compact_conversation(
        state,
        chain=chain,
        conversation=conversation,
        system_prompt=system_prompt,
        factory=factory,
    )

    scope = _build_scope(state, registry=registry)
    executor = (
        executor_factory(scope) if executor_factory is not None and scope is not None else None
    )
    try:
        # Зависимости порождения саб-агента доступны тулзу хода (D9).
        with subagent_deps(
            SubagentDeps(
                scope=scope,
                executor_factory=executor_factory,
                adapter_factory=factory,
            )
        ):
            await run_turn_loop(
                state,
                chain=chain,
                conversation=conversation,
                system_prompt=system_prompt,
                registry=registry,
                factory=factory,
                executor=executor,
                probe=turn_cancel_probe(state.turn_id),
                usage_target=UsageTarget(session_id=state.session_id, turn_id=state.turn_id)
                if state.session_id is not None
                else UsageTarget(session_id=state.turn_id, turn_id=state.turn_id),
                max_iterations=get_settings().agent_max_tool_iterations,
            )
    finally:
        # Исполнитель закрывается в любом исходе: открытые вызовы и запросы подтверждения
        # переводятся в отмену, песочница останавливается (D1, D5).
        if executor is not None:
            await executor.aclose()


def turn_cancel_probe(turn_id: uuid.UUID) -> CancelProbe:
    """Проверка отмены хода: исполнитель и цикл спрашивают её перед шагом (D3)."""

    async def probe(session: AsyncSession) -> bool:
        turn = await session.get(AgentTurn, turn_id)
        return turn is not None and turn.cancel_requested

    return probe


def _build_scope(state: TurnState, *, registry: ToolRegistry) -> TurnToolScope | None:
    """Область хода для сборки исполнителя: реестр и дедлайн хода (D1, D4)."""

    if state.session_id is None or state.workspace_id is None or state.project_id is None:
        return None
    return TurnToolScope(
        workspace_id=state.workspace_id,
        project_id=state.project_id,
        session_id=state.session_id,
        turn_id=state.turn_id,
        registry=registry,
        deadline=state.deadline,
    )


async def run_turn_loop(
    state: TurnState,
    *,
    chain: Sequence[ResolvedModel],
    conversation: Conversation,
    system_prompt: str,
    registry: ToolRegistry,
    factory: AdapterFactory | None,
    executor: ToolExecutor | None,
    probe: CancelProbe,
    usage_target: UsageTarget,
    max_iterations: int,
) -> str:
    """Многошаговый цикл хода: модель, тулзы, снова модель (D1).

    Возвращает итоговое состояние хода. Превышение лимита итераций завершает ход отказом
    `tool_iteration_limit` с сохранением текста, истечение срока подтверждения — отказом
    `approval_timeout`.
    """

    tool_iterations = 0
    while True:
        if await _cancelled(probe):
            state.result = await _finish(state, cancelled=True)
            return state.result
        state.iterations += 1
        text, tool_calls, cancelled = await _model_step(
            state,
            chain=chain,
            conversation=conversation,
            registry=registry,
            factory=factory,
            probe=probe,
            usage_target=usage_target,
        )
        if cancelled:
            state.result = await _finish(state, cancelled=True)
            return state.result
        if not tool_calls:
            state.result = await _finish(state)
            return state.result
        if executor is None or not registry.definitions():
            # Реестр пуст: неожиданный вызов тулза завершает ход отказом (D11).
            state.result = await _finish(state, error_code=UNEXPECTED_TOOL_CALL_CODE)
            return state.result
        tool_iterations += 1
        if tool_iterations > max_iterations:
            state.result = await _finish(state, error_code=TOOL_ITERATION_LIMIT_CODE)
            return state.result
        await _save_assistant_message(state, text)
        step = await _run_tool_calls(
            probe=probe,
            executor=executor,
            tool_calls=tool_calls,
            iteration=tool_iterations,
        )
        state.tool_calls += step.count
        if step.cancelled:
            state.result = await _finish(state, cancelled=True)
            return state.result
        if step.failure_code is not None:
            state.result = await _finish(state, error_code=step.failure_code)
            return state.result
        await _save_tool_message(state, step.outcomes)
        conversation = await _reload_conversation(state, system_prompt=system_prompt)


async def _model_step(
    state: TurnState,
    *,
    chain: Sequence[ResolvedModel],
    conversation: Conversation,
    registry: ToolRegistry,
    factory: AdapterFactory | None,
    probe: CancelProbe,
    usage_target: UsageTarget,
) -> tuple[str, list[ToolCall], bool]:
    """Один вызов модели: текст итерации в поток, собранные вызовы и признак отмены."""

    parts: list[str] = []
    tool_calls: list[ToolCall] = []
    step_attempts: list[Attempt] = []
    cancelled = False

    def on_attempt(attempt: Attempt) -> None:
        state.attempts.append(attempt)
        step_attempts.append(attempt)

    try:
        async with aclosing(
            call_model(
                chain=chain,
                messages=conversation.messages,
                registry=registry,
                on_attempt=on_attempt,
                factory=factory,
                session_id=_session_header(state),
            )
        ) as events:
            async for event in events:
                if isinstance(event, TextDelta):
                    if not await _append_delta(state, event.text, probe):
                        cancelled = True
                        break
                    state.text += event.text
                    parts.append(event.text)
                elif isinstance(event, ToolCall):
                    tool_calls.append(event)
    except ProviderError:
        # Пользователь мог отменить ход, пока провайдер отказывал: отмена важнее отказа.
        if not await _cancelled(probe):
            raise
        cancelled = True
    _apply_last_attempt(state)
    await _record_usage(state, step_attempts, usage_target=usage_target)
    return "".join(parts), tool_calls, cancelled


async def _run_tool_calls(
    *,
    probe: CancelProbe,
    executor: ToolExecutor,
    tool_calls: Sequence[ToolCall],
    iteration: int,
) -> ToolStep:
    """Исполнение вызовов итерации по порядку: отмена проверяется перед каждым (D1)."""

    outcomes: list[ToolOutcome] = []
    count = 0
    for position, call in enumerate(tool_calls, start=1):
        if await _cancelled(probe):
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
        request = ToolCallRequest(
            name=call.name,
            arguments=call.arguments,
            iteration=iteration,
            position=position,
            call_id=call.id,
        )
        try:
            outcome = await executor.execute(request)
        except ApprovalExpired:
            # Срок подтверждения истёк: ход отказывает, а не ждёт дальше (D4).
            return ToolStep(
                outcomes=tuple(outcomes), count=count, failure_code=APPROVAL_TIMEOUT_CODE
            )
        except ToolCancelled:
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
        except ToolsError as exc:
            return ToolStep(outcomes=tuple(outcomes), count=count, failure_code=exc.code)
        count += 1
        if outcome.error_code in _APPROVAL_EXPIRED_CODES:
            return ToolStep(
                outcomes=tuple(outcomes), count=count, failure_code=APPROVAL_TIMEOUT_CODE
            )
        outcomes.append(outcome)
        if await _cancelled(probe):
            # Отмена пришла во время исполнения вызова: ход останавливается (D1).
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
    return ToolStep(outcomes=tuple(outcomes), count=count)


async def _save_assistant_message(state: TurnState, text: str) -> None:
    """Текст итерации сохраняется до вызовов тулзов: их `seq` идёт за сообщением."""

    if not text.strip() or state.session_id is None:
        return
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return
        await add_message(
            session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_ASSISTANT,
            content=text,
            turn_id=state.turn_id,
        )
        state.saved_length += len(text)


async def _save_tool_message(state: TurnState, outcomes: Sequence[ToolOutcome]) -> None:
    """Результаты группы вызовов сохраняются сообщением роли `tool` (D2)."""

    records = [
        ToolResultRecord(
            tool_call_id=outcome.tool_call_id,
            name=outcome.name,
            content=outcome.content,
            is_error=outcome.is_error,
            error_code=outcome.error_code,
        )
        for outcome in outcomes
    ]
    if not records or state.session_id is None:
        return
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return
        await add_tool_result_message(
            session,
            agent_session=agent_session,
            results=records,
            turn_id=state.turn_id,
        )


async def _reload_conversation(state: TurnState, *, system_prompt: str) -> Conversation:
    """Контекст следующего вызова модели: сообщения, вызовы и результаты (D2)."""

    if state.session_id is None:
        return Conversation(messages=(), history=(), summary=None)
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return Conversation(messages=(), history=(), summary=None)
        return await load_conversation(
            session, agent_session=agent_session, system_prompt=system_prompt
        )


async def _record_usage(
    state: TurnState, attempts: Sequence[Attempt], *, usage_target: UsageTarget
) -> None:
    """Расход каждого успешного вызова модели пишется своей записью (D1, D9)."""

    for attempt in attempts:
        if attempt.result != RESULT_SUCCESS or attempt.usage is None:
            continue
        state.usage = _accumulate_usage(state.usage, attempt.usage)
        async with session_scope() as session:
            agent_session = await session.get(AgentSession, usage_target.session_id)
            turn = (
                await session.get(AgentTurn, usage_target.turn_id)
                if usage_target.turn_id is not None
                else None
            )
            if agent_session is None:
                continue
            await record_usage(
                session,
                agent_session=agent_session,
                turn=turn,
                model=attempt.resolved.model,
                provider_type=attempt.resolved.provider.type,
                usage=attempt.usage,
                purpose=usage_target.purpose,
                served_model=attempt.served_model,
                subagent_session_id=usage_target.subagent_session_id,
            )


def _accumulate_usage(current: Usage | None, addition: Usage) -> Usage:
    """Суммарные токены хода: каждый вызов модели добавляет свои (D1)."""

    if current is None:
        return addition
    return Usage(
        input_tokens=current.input_tokens + addition.input_tokens,
        output_tokens=current.output_tokens + addition.output_tokens,
        cached_tokens=current.cached_tokens + addition.cached_tokens,
    )


def _apply_last_attempt(state: TurnState) -> None:
    """Модель последнего вызова: usage отказавшей модели не учитывается."""

    if not state.attempts:
        return
    last = state.attempts[-1]
    state.model = last.resolved
    state.served_model = last.served_model


async def _begin(state: TurnState, *, job_id: uuid.UUID | None, attempt: int) -> bool:
    """Переводит ход в running; False — исполнять нечего."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None:
            return False
        state.session_id = turn.session_id
        if turn.status in FINAL_STATUSES:
            state.result = turn.status
            return False
        if turn.status == TURN_RUNNING and _lease_lost(turn, job_id=job_id, attempt=attempt):
            await _fail_interrupted(session, turn=turn)
            state.result = TURN_FAILED
            return False
        if turn.cancel_requested:
            await cancel_turn(session, turn=turn)
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_CANCELLED,
                data={"turn_id": str(turn.id)},
            )
            state.result = TURN_CANCELLED
            return False
        if turn.status == TURN_QUEUED:
            await mark_running(session, turn=turn)
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_STARTED,
                data={"turn_id": str(turn.id)},
            )
        # Дедлайн хода ограничивает срок ожидания подтверждения (D4).
        state.deadline = _deadline(turn)
    return True


def _deadline(turn: AgentTurn) -> datetime | None:
    """Дедлайн хода: начало хода плюс предел длительности."""

    if turn.started_at is None:
        return None
    return turn.started_at + timedelta(seconds=get_settings().agent_turn_timeout_seconds)


def _lease_lost(turn: AgentTurn, *, job_id: uuid.UUID | None, attempt: int) -> bool:
    """Задача взята повторно после потери lease или ход исполняет чужая задача."""

    if attempt > 1:
        return True
    return job_id is not None and turn.job_id is not None and turn.job_id != job_id


async def fail_interrupted_turn(session: AsyncSession, *, turn: AgentTurn) -> None:
    """Прежний исполнитель потерял lease: сохраняем полученный им текст и завершаем ход."""

    text = await collect_turn_text(session, turn_id=turn.id)
    agent_session = await session.get(AgentSession, turn.session_id)
    message_id: uuid.UUID | None = None
    if agent_session is not None and text.strip():
        added = await add_message(
            session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_ASSISTANT,
            content=text,
            turn_id=turn.id,
        )
        message_id = added.message.id
    await fail_turn(
        session,
        turn=turn,
        error_code=WORKER_INTERRUPTED_CODE,
        error_message="Исполнитель хода потерял lease",
        content_length=len(text),
    )
    await append_event(
        session,
        session_id=turn.session_id,
        turn_id=turn.id,
        type=STREAM_TURN_FAILED,
        data={
            "turn_id": str(turn.id),
            "error_code": WORKER_INTERRUPTED_CODE,
            "message_id": str(message_id) if message_id is not None else None,
        },
    )


_fail_interrupted = fail_interrupted_turn


async def _prepare(
    state: TurnState, *, system_prompt: str | None = None
) -> tuple[list[ResolvedModel], Conversation, str] | None:
    """Цепочка моделей и контекст хода: воркер разрешает модель заново перед вызовом (D6).

    Системный промпт приходит из сборки хода: у сессии роли офиса он свой, а у
    остальных сессий — встроенный промпт ассистента (D1, D4).
    """

    if state.session_id is None:
        return None
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return None
        state.workspace_id = agent_session.workspace_id
        state.project_id = agent_session.project_id
        # Сессия роли офиса исполняется на назначении роли, остальные — проекта (D8).
        chain = await resolve_chain(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
            role_key=agent_session.role_key,
        )
        prompt = system_prompt
        if prompt is None:
            project = await session.get(Project, agent_session.project_id)
            project_name = project.name if project is not None else "проект"
            prompt = build_system_prompt(project_name)
        conversation = await load_conversation(
            session, agent_session=agent_session, system_prompt=prompt
        )
    return chain, conversation, prompt


async def compact_conversation(
    state: TurnState,
    *,
    chain: Sequence[ResolvedModel],
    conversation: Conversation,
    system_prompt: str,
    factory: AdapterFactory | None,
) -> Conversation:
    """Сжимает историю в summary, если оценка контекста превышает порог от окна модели (D7).

    Граница сжатия покрывает сообщения, вызовы тулзов и их результаты: после границы
    порядок контекста сохраняется (D2).
    """

    first = chain[0]
    if not needs_compaction(conversation, context_window=first.model.context_window):
        return conversation
    plan = compaction_plan(conversation)
    if not plan.messages:
        # Сжимать нечего: окно превышено самими последними сообщениями.
        return conversation
    adapter = build_adapter(first, factory=factory)
    text, usage, served_model = await summarize_history(
        adapter=adapter,
        model=first.model,
        messages=_summary_input(plan.messages, plan.tool_calls),
        session_id=_session_header(state),
    )
    kept = conversation.history[len(plan.messages) :]
    kept_calls = tuple(
        item for item in conversation.tool_calls if item.seq > plan.covers_through_seq
    )
    if state.session_id is None:
        return conversation
    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        agent_session = await session.get(AgentSession, state.session_id)
        if turn is None or agent_session is None:
            return conversation
        summary = await store_summary(
            session,
            agent_session=agent_session,
            turn=turn,
            model=first.model,
            provider_type=first.provider.type,
            text=text,
            covers_through_seq=plan.covers_through_seq,
            kept_messages=plan.kept_messages,
            usage=usage,
            served_model=served_model,
        )
    return rebuild_conversation(
        system_prompt=system_prompt, summary=summary, history=kept, tool_calls=kept_calls
    )


def _summary_input(
    messages: Sequence[AgentMessage], tool_calls: Sequence[AgentToolCall]
) -> list[Message]:
    """Сообщения и вызовы для сводки в общем порядке сессии (D2)."""

    items: list[tuple[int, Message]] = [(item.seq, to_request_message(item)) for item in messages]
    items.extend((item.seq, _tool_call_text(item)) for item in tool_calls)
    items.sort(key=lambda entry: entry[0])
    return [message for _seq, message in items]


def _tool_call_text(call: AgentToolCall) -> Message:
    """Вызов тулза как текст сводки: имя и аргументы."""

    arguments = json.dumps(call.arguments, ensure_ascii=False)
    return Message.text("user", f"Вызов тулза {call.name}: {arguments}")


async def _append_delta(state: TurnState, text: str, probe: CancelProbe) -> bool:
    """Записывает фрагмент потока; False — ход отменён или уже завершён."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None or turn.status in FINAL_STATUSES:
            return False
        if await probe(session):
            return False
        await append_event(
            session,
            session_id=turn.session_id,
            turn_id=turn.id,
            type=STREAM_DELTA,
            data={"text": text},
        )
    return True


async def _cancel_requested(turn_id: uuid.UUID) -> bool:
    async with session_scope() as session:
        turn = await session.get(AgentTurn, turn_id)
        return turn is not None and turn.cancel_requested


async def _cancelled(probe: CancelProbe) -> bool:
    """Проверка отмены в своей транзакции: перед фрагментом и перед вызовом тулза."""

    async with session_scope() as session:
        return await probe(session)


async def _finish(
    state: TurnState, *, error_code: str | None = None, cancelled: bool = False
) -> str:
    """Завершает ход одной транзакцией: сообщение, переход и событие потока."""

    if state.session_id is None:
        return TURN_FAILED
    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        agent_session = await session.get(AgentSession, state.session_id)
        if turn is None or agent_session is None:
            return TURN_FAILED
        if turn.status in FINAL_STATUSES:
            return turn.status
        turn.attempts = [attempt.as_dict() for attempt in state.attempts]
        turn.model_id = state.model.model.id if state.model is not None else None
        turn.served_model = state.served_model
        message_id: uuid.UUID | None = None
        content_length = len(state.text)
        # Текст, который ещё не сохранён в сообщениях сессии: хвост последней итерации.
        remaining = state.text[state.saved_length :]
        if remaining.strip():
            added = await add_message(
                session,
                agent_session=agent_session,
                role=MESSAGE_ROLE_ASSISTANT,
                content=remaining,
                turn_id=turn.id,
            )
            message_id = added.message.id
            state.saved_length = len(state.text)
        payload: dict[str, Any] = {
            "turn_id": str(turn.id),
            "message_id": str(message_id) if message_id is not None else None,
        }
        if cancelled:
            await cancel_turn(
                session, turn=turn, message_id=message_id, content_length=content_length
            )
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_CANCELLED,
                data=payload,
            )
            return TURN_CANCELLED
        if error_code is not None:
            await fail_turn(
                session, turn=turn, error_code=error_code, content_length=content_length
            )
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_FAILED,
                data={**payload, "error_code": error_code},
            )
            return TURN_FAILED
        await complete_turn(
            session, turn=turn, message_id=message_id, content_length=content_length
        )
        await append_event(
            session,
            session_id=turn.session_id,
            turn_id=turn.id,
            type=STREAM_TURN_COMPLETED,
            data={
                **payload,
                **_usage_payload(state),
                **dict(
                    turn_completed_data(tool_calls=state.tool_calls, iterations=state.iterations)
                ),
            },
        )
        return TURN_SUCCEEDED


def _usage_payload(state: TurnState) -> dict[str, Any]:
    """Модель, токены и стоимость для события потока: без текста сообщений."""

    if state.usage is None or state.model is None:
        return {}
    cost = calculate_cost(state.model.model, state.usage)
    return {
        "model_identifier": state.model.model.model_id,
        "served_model": state.served_model,
        "provider_type": state.model.provider.type,
        "input_tokens": state.usage.input_tokens,
        "output_tokens": state.usage.output_tokens,
        "cached_tokens": state.usage.cached_tokens,
        "cost": str(cost.amount) if cost is not None else None,
        "currency": cost.currency if cost is not None else None,
    }
