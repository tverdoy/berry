"""Исполнение хода агента в воркере: поток, отмена, таймауты и восстановление (D1, D3).

Ход исполняется вне транзакции запроса: перед записью каждого фрагмента воркер в короткой
транзакции читает строку хода, поэтому отмена пользователем видна сразу, а долгий вызов
модели не держит соединение пула. События потока пишутся в `agent_stream_events`,
доменные переходы хода — событиями event log в той же транзакции, что и состояние.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import TextDelta, ToolCall, Usage
from app.agent.assignments import ResolvedModel, resolve_chain
from app.agent.context import (
    CompactionError,
    Conversation,
    build_system_prompt,
    load_conversation,
    messages_to_compact,
    needs_compaction,
    rebuild_conversation,
    store_summary,
    summarize_history,
    to_request_message,
)
from app.agent.errors import ProviderError
from app.agent.loop import RESULT_SUCCESS, AdapterFactory, Attempt, build_adapter, call_model
from app.agent.messages import add_message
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
    AgentSession,
    AgentTurn,
)
from app.agent.stream import append_event, collect_turn_text
from app.agent.tools import EMPTY_TOOL_REGISTRY, ToolRegistry
from app.agent.turns import FINAL_STATUSES, cancel_turn, complete_turn, fail_turn, mark_running
from app.agent.usage import calculate_cost, record_usage
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import get_logger
from app.identity.models import Project
from app.observability.metrics import record_turn

log = get_logger(__name__)

TURN_TIMEOUT_CODE = "turn_timeout"
WORKER_INTERRUPTED_CODE = "worker_interrupted"
UNEXPECTED_TOOL_CALL_CODE = "unexpected_tool_call"
COMPACTION_FAILED_CODE = "compaction_failed"
MODEL_NOT_CONFIGURED_CODE = "model_not_configured"


@dataclass(slots=True)
class TurnState:
    """Накопленное состояние исполнения хода: текст, попытки, usage и модель."""

    turn_id: uuid.UUID
    session_id: uuid.UUID | None = None
    text: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    usage: Usage | None = None
    model: ResolvedModel | None = None
    served_model: str | None = None
    result: str = TURN_FAILED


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
) -> str:
    """Исполняет ход и возвращает его итоговое состояние.

    Отказ хода — нормальный исход: состояние и событие пишутся в БД, исключение наружу не
    поднимается. Исключение означает сбой исполнителя: задача уйдёт на повтор, а ход
    останется в `running` и будет переведён в `failed` после потери lease.
    """

    settings = get_settings()
    state = TurnState(turn_id=turn_id)
    started = time.monotonic()
    try:
        async with asyncio.timeout(settings.agent_turn_timeout_seconds):
            await _run(state, job_id=job_id, attempt=attempt, registry=registry, factory=factory)
    except TimeoutError:
        state.result = await _finish(state, error_code=TURN_TIMEOUT_CODE)
    except CompactionError:
        state.result = await _finish(state, error_code=COMPACTION_FAILED_CODE)
    except ProviderError as exc:
        state.result = await _finish(state, error_code=exc.code.value)
    duration = time.monotonic() - started
    record_turn(result=state.result, duration=duration)
    log.info(
        "agent.turn_finished",
        turn_id=str(turn_id),
        result=state.result,
        attempts=len(state.attempts),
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
) -> None:
    if not await _begin(state, job_id=job_id, attempt=attempt):
        return
    prepared = await _prepare(state)
    if prepared is None:
        state.result = TURN_FAILED
        return
    chain, conversation, system_prompt = prepared
    if not chain:
        state.result = await _finish(state, error_code=MODEL_NOT_CONFIGURED_CODE)
        return

    conversation = await _compact_if_needed(
        state,
        chain=chain,
        conversation=conversation,
        system_prompt=system_prompt,
        factory=factory,
    )

    cancelled = False
    tool_calls = 0
    try:
        async with aclosing(
            call_model(
                chain=chain,
                messages=conversation.messages,
                registry=registry,
                on_attempt=state.attempts.append,
                factory=factory,
                session_id=_session_header(state),
            )
        ) as events:
            async for event in events:
                if isinstance(event, TextDelta):
                    if not await _append_delta(state, event.text):
                        cancelled = True
                        break
                    state.text += event.text
                elif isinstance(event, ToolCall):
                    tool_calls += 1
    except ProviderError as exc:
        # Пользователь мог отменить ход, пока провайдер отказывал: отмена важнее отказа.
        if await _cancel_requested(state.turn_id):
            cancelled = True
        else:
            state.result = await _finish(state, error_code=exc.code.value)
            return

    _apply_last_attempt(state)
    if cancelled:
        state.result = await _finish(state, cancelled=True)
    elif tool_calls:
        # Реестр тулзов пуст: вызов тулза завершает ход отказом, текст сохраняется (D11).
        state.result = await _finish(state, error_code=UNEXPECTED_TOOL_CALL_CODE)
    else:
        state.result = await _finish(state)


def _apply_last_attempt(state: TurnState) -> None:
    """Модель и usage последней попытки: usage отказавшей модели не учитывается."""

    if not state.attempts:
        return
    last = state.attempts[-1]
    state.model = last.resolved
    state.served_model = last.served_model
    if last.result == RESULT_SUCCESS:
        state.usage = last.usage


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
    return True


def _lease_lost(turn: AgentTurn, *, job_id: uuid.UUID | None, attempt: int) -> bool:
    """Задача взята повторно после потери lease или ход исполняет чужая задача."""

    if attempt > 1:
        return True
    return job_id is not None and turn.job_id is not None and turn.job_id != job_id


async def _fail_interrupted(session: AsyncSession, *, turn: AgentTurn) -> None:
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


async def _prepare(
    state: TurnState,
) -> tuple[list[ResolvedModel], Conversation, str] | None:
    """Цепочка моделей и контекст хода: воркер разрешает модель заново перед вызовом (D6)."""

    if state.session_id is None:
        return None
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return None
        chain = await resolve_chain(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
        )
        project = await session.get(Project, agent_session.project_id)
        project_name = project.name if project is not None else "проект"
        system_prompt = build_system_prompt(project_name)
        conversation = await load_conversation(
            session, agent_session=agent_session, system_prompt=system_prompt
        )
    return chain, conversation, system_prompt


async def _compact_if_needed(
    state: TurnState,
    *,
    chain: Sequence[ResolvedModel],
    conversation: Conversation,
    system_prompt: str,
    factory: AdapterFactory | None,
) -> Conversation:
    """Сжимает историю в summary, если оценка контекста превышает порог от окна модели (D7)."""

    first = chain[0]
    if not needs_compaction(conversation, context_window=first.model.context_window):
        return conversation
    old = messages_to_compact(conversation)
    if not old:
        # Сжимать нечего: окно превышено самими последними сообщениями.
        return conversation
    adapter = build_adapter(first, factory=factory)
    text, usage, served_model = await summarize_history(
        adapter=adapter,
        model=first.model,
        messages=[to_request_message(item) for item in old],
        session_id=_session_header(state),
    )
    kept = conversation.history[len(old) :]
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
            covers_through_seq=old[-1].seq,
            kept_messages=len(kept),
            usage=usage,
            served_model=served_model,
        )
    return rebuild_conversation(system_prompt=system_prompt, summary=summary, history=kept)


async def _append_delta(state: TurnState, text: str) -> bool:
    """Записывает фрагмент потока; False — ход отменён или уже завершён."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None or turn.status in FINAL_STATUSES or turn.cancel_requested:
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


async def _finish(
    state: TurnState, *, error_code: str | None = None, cancelled: bool = False
) -> str:
    """Завершает ход одной транзакцией: сообщение, usage, переход и событие потока."""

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
        if state.text.strip():
            added = await add_message(
                session,
                agent_session=agent_session,
                role=MESSAGE_ROLE_ASSISTANT,
                content=state.text,
                turn_id=turn.id,
            )
            message_id = added.message.id
        if state.usage is not None and state.model is not None:
            await record_usage(
                session,
                agent_session=agent_session,
                turn=turn,
                model=state.model.model,
                provider_type=state.model.provider.type,
                usage=state.usage,
                served_model=state.served_model,
            )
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
            data={**payload, **_usage_payload(state)},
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
