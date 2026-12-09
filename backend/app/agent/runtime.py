"""Исполнение хода агента v2: батчинг потока, mid-turn compaction, suspend/resume (D2, D8).

Ключевые гарантии v2:
- Батчинг потоковых дельт (50–100 мс) для `STREAM_DELTA` и `STREAM_THINKING_DELTA`.
- Сохранение структурированных `blocks` JSONB и точный трекинг `unsaved_text` без сдвига буфера.
- Атомарный захват и восстановление по lease (`status = 'queued' OR status = 'waiting_human'
  OR (status = 'running' AND lease_expires_at < now())`).
- Многоуровневая mid-turn компактизация перед КАЖДОЙ итерацией (Слой 1 $0 collapse + Слой 2
  rolling LLM summary через всю fallback-цепочку с чанкингом и перепроверкой при fallback).
- Параллельное исполнение смежных `read_only=True` и `allowed` вызовов через `asyncio.TaskGroup`.
- Двухфазный атомарный durable suspend (`refs/berry/wip/<turn_id>` + остановка контейнера ->
  одна транзакция создания `Approval` + `waiting_human`) и resume с продолжением батча с `k`.
- Мгновенная отмена через `LISTEN turn_cancel` с убийством HTTP-потока и подпроцессов.
- Независимость `active_elapsed_ms` от времени в `waiting_human` и точная пошаговая
  тарификация в `Decimal` (включая `cache_creation`, `reasoning` и саб-агентов).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import (
    Message,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    Usage,
)
from app.agent.adapters.base import ContentBlock
from app.agent.assignments import ResolvedModel, resolve_chain
from app.agent.context import (
    CompactionError,
    Conversation,
    build_summary_input,
    build_system_prompt,
    collapse_old_tool_results,
    compaction_plan,
    load_conversation,
    needs_compaction,
    rebuild_conversation,
    store_summary,
    summarize_with_fallback,
)
from app.agent.errors import ProviderError
from app.agent.events import AGENT_TURN_STARTED
from app.agent.loop import RESULT_SUCCESS, AdapterFactory, Attempt, build_adapter, call_model
from app.agent.messages import ToolResultRecord, add_message, add_tool_result_message
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER,
    STREAM_DELTA,
    STREAM_THINKING_DELTA,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_STARTED,
    STREAM_TURN_WAITING_HUMAN,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
    USAGE_PURPOSE_TURN,
    AgentSession,
    AgentTurn,
)
from app.agent.stream import (
    append_event,
    collect_turn_text,
    tool_call_started_data,
    turn_completed_data,
)
from app.agent.subagents.deps import SubagentDeps, subagent_deps
from app.agent.transcript import serialize_blocks
from app.agent.turns import (
    FINAL_STATUSES,
    TURN_CANCEL_CHANNEL,
    cancel_turn,
    complete_turn,
    fail_turn,
    suspend_turn,
)
from app.agent.usage import record_usage, turn_usage_totals
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import get_logger
from app.events.publisher import publish
from app.identity.models import Project
from app.observability.metrics import record_turn
from app.tools.contracts import (
    EMPTY_TOOL_REGISTRY,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_QUEUED,
    TOOL_CALL_SUCCEEDED,
    ApprovalExpired,
    PreparedToolCall,
    ToolCallRequest,
    ToolCancelled,
    ToolExecutor,
    ToolExecutorFactory,
    ToolOutcome,
    ToolRegistry,
    ToolsError,
    TurnSuspendRequested,
    TurnToolScope,
)
from app.tools.events import TOOL_CALL_STARTED
from app.tools.executor import TurnToolExecutor, cancel_open_tool_calls
from app.tools.hooks import get_approval_backend
from app.tools.models import AgentToolCall
from app.tools.sandbox.manager import cleanup_turn_wip_snapshot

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
_TERMINAL_CALL_STATUSES = frozenset(
    {TOOL_CALL_SUCCEEDED, TOOL_CALL_FAILED, TOOL_CALL_DENIED, TOOL_CALL_CANCELLED}
)
# Порог детектора зацикливания на идентичном падающем вызове тулза.
_MAX_IDENTICAL_FAILING_CALLS = 3
# Интервал страховочного опроса отмены при потере LISTEN-соединения.
_CANCEL_FALLBACK_POLL_SECONDS = 0.5
# Максимальный размер одного буфера батча потоковой дельты.
_MAX_DELTA_BATCH_CHARS = 4096

# Проверка отмены: читает состояние хода в уже открытой транзакции.
CancelProbe = Callable[[AsyncSession], Awaitable[bool]]
# Загрузчик направляющих заметок (`steering`) для активной сессии/узла без импорта `app.workflow`.
SteeringLoader = Callable[[AsyncSession, uuid.UUID], Awaitable[list[str]]]
# Резолвер алиасов ролей для fallback-поиска назначений моделей (`coordinator` <-> `ceo` и др.).
RoleAliasResolver = Callable[[str | None], tuple[str | None, tuple[str, ...]]]

_steering_loader: SteeringLoader | None = None
_role_alias_resolver: RoleAliasResolver | None = None


def register_steering_loader(loader: SteeringLoader | None) -> None:
    """Регистрирует загрузчик pending steering-заметок, вызываемый перед каждой итерацией хода."""

    global _steering_loader
    _steering_loader = loader


def register_role_alias_resolver(resolver: RoleAliasResolver | None) -> None:
    """Регистрирует резолвер алиасов ролей для `resolve_chain` без импорта `app.office`."""

    global _role_alias_resolver
    _role_alias_resolver = resolver


@dataclass(slots=True)
class TurnState:
    """Накопленное состояние исполнения хода: текст, попытки, usage, прогресс и таймер."""

    turn_id: uuid.UUID
    session_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    text: str = ""
    # Несохранённый текст и thinking текущей итерации (исключает сдвиг буфера saved_length).
    unsaved_text: str = ""
    unsaved_thinking: str = ""
    unsaved_thinking_signature: str | None = None
    saved_length: int = 0
    attempts: list[Attempt] = field(default_factory=list)
    usage: Usage | None = None
    last_input_tokens: int | None = None
    model: ResolvedModel | None = None
    served_model: str | None = None
    deadline: datetime | None = None
    tool_calls: int = 0
    iterations: int = 0
    current_iteration: int = 0
    prior_active_elapsed_ms: int = 0
    run_started_monotonic: float = field(default_factory=time.monotonic)
    resumed_from_waiting: bool = False
    lease_owner: str | None = None
    result: str = TURN_FAILED
    last_failure_sig: tuple[str, str, str] | None = None
    consecutive_failures: int = 0


@dataclass(frozen=True, slots=True)
class ToolStep:
    """Итог исполнения вызовов итерации: результаты, приостановка, отмена и код отказа."""

    outcomes: tuple[ToolOutcome, ...] = ()
    count: int = 0
    cancelled: bool = False
    suspended: bool = False
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class UsageTarget:
    """Куда пишется расход вызовов модели: сессия, ход и назначение (D9)."""

    session_id: uuid.UUID
    turn_id: uuid.UUID | None
    purpose: str = USAGE_PURPOSE_TURN
    subagent_session_id: uuid.UUID | None = None


class _StreamDeltaBatcher:
    """Объединяет потоковые фрагменты `text`/`thinking` в батчи по 50–100 мс (D8)."""

    def __init__(
        self,
        *,
        state: TurnState,
        probe: CancelProbe,
        batch_ms: int,
    ) -> None:
        self._state = state
        self._probe = probe
        self._window = max(batch_ms, 10) / 1000.0
        self._kind: str | None = None
        self._parts: list[str] = []
        self._chars = 0
        self._started_at: float | None = None

    async def push(self, kind: str, chunk: str) -> bool:
        """Добавляет фрагмент в буфер; при достижении окна/лимита сбрасывает в БД."""

        if not chunk:
            return True
        if self._kind is not None and self._kind != kind:
            if not await self.flush():
                return False
        if self._kind is None:
            self._kind = kind
            self._started_at = time.monotonic()
        self._parts.append(chunk)
        self._chars += len(chunk)
        elapsed = time.monotonic() - (self._started_at or time.monotonic())
        if elapsed >= self._window or self._chars >= _MAX_DELTA_BATCH_CHARS:
            return await self.flush()
        return True

    async def flush(self, *, ignore_cancel: bool = False) -> bool:
        """Записывает накопленный батч одной короткой транзакцией; False — ход отменён."""

        if not self._parts or self._kind is None:
            return True
        event_type = self._kind
        payload_text = "".join(self._parts)
        self._kind = None
        self._parts = []
        self._chars = 0
        self._started_at = None
        return await _append_stream_chunk(
            self._state, event_type, payload_text, self._probe, ignore_cancel=ignore_cancel
        )


def _session_header(state: TurnState) -> str | None:
    """Стабильный идентификатор диалога для шлюзов, которые маршрутизируют по сессии."""

    return str(state.session_id) if state.session_id is not None else None


def _current_active_ms(state: TurnState) -> int:
    """Накопленное активное время хода в мс (без времени простоя в `waiting_human`)."""

    delta_ms = int(max(time.monotonic() - state.run_started_monotonic, 0.0) * 1000)
    return state.prior_active_elapsed_ms + delta_ms


def _asyncpg_dsn(database_url: str) -> str:
    if database_url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + database_url[len("postgresql+asyncpg://") :]
    return database_url


async def _watch_turn_cancel(
    turn_id: uuid.UUID,
    run_task: asyncio.Task[None],
    cancel_triggered: asyncio.Event,
    stop_watcher: asyncio.Event,
) -> None:
    """Мгновенная доставка отмены хода через Postgres `LISTEN turn_cancel` (+ fallback poll)."""

    target = str(turn_id)
    conn: asyncpg.Connection[Any] | None = None
    try:
        dsn = _asyncpg_dsn(get_settings().database_url)
        if dsn.startswith(("postgresql://", "postgres://")):
            try:
                conn = await asyncpg.connect(dsn, timeout=5.0)

                def _on_notify(_connection: Any, _pid: int, _channel: str, payload: str) -> None:
                    if payload == target:
                        cancel_triggered.set()
                        if not run_task.done():
                            run_task.cancel()

                await conn.add_listener(TURN_CANCEL_CHANNEL, _on_notify)
            except Exception as exc:
                log.debug("turn.cancel_listener_fallback", error=type(exc).__name__)
                conn = None

        while not stop_watcher.is_set() and not run_task.done():
            try:
                await asyncio.wait_for(stop_watcher.wait(), timeout=_CANCEL_FALLBACK_POLL_SECONDS)
                break
            except TimeoutError:
                pass
            if run_task.done():
                break
            if await _cancel_requested(turn_id):
                cancel_triggered.set()
                if not run_task.done():
                    run_task.cancel()
                break
    except asyncio.CancelledError:
        pass
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()


async def execute_turn(
    *,
    turn_id: uuid.UUID,
    job_id: uuid.UUID | None = None,
    attempt: int = 1,
    worker_id: str | None = None,
    registry: ToolRegistry = EMPTY_TOOL_REGISTRY,
    factory: AdapterFactory | None = None,
    executor_factory: ToolExecutorFactory | None = None,
    system_prompt: str | None = None,
) -> str:
    """Исполняет или возобновляет ход и возвращает его итоговое состояние (v2, D2, D8)."""

    settings = get_settings()
    state = TurnState(turn_id=turn_id)
    started = time.monotonic()

    if not await _begin(state, job_id=job_id, attempt=attempt, worker_id=worker_id):
        duration = time.monotonic() - started
        record_turn(result=state.result, duration=duration)
        return state.result

    # Активный бюджет времени: вычитаем уже потраченное активное время до приостановок.
    remaining_seconds = max(
        settings.agent_turn_timeout_seconds - (state.prior_active_elapsed_ms / 1000.0),
        0.1,
    )
    state.deadline = datetime.now(UTC) + timedelta(seconds=remaining_seconds)

    cancel_triggered = asyncio.Event()
    stop_watcher = asyncio.Event()

    async def _guarded_run() -> None:
        async with asyncio.timeout(remaining_seconds):
            await _run(
                state,
                registry=registry,
                factory=factory,
                executor_factory=executor_factory,
                system_prompt=system_prompt,
            )

    run_task = asyncio.create_task(_guarded_run())
    watcher_task = asyncio.create_task(
        _watch_turn_cancel(turn_id, run_task, cancel_triggered, stop_watcher)
    )
    try:
        await run_task
    except asyncio.CancelledError:
        if cancel_triggered.is_set():
            state.result = await _finish(state, cancelled=True)
        else:
            # Внешняя отмена (например, graceful drain воркера): пробрасываем наружу.
            raise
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
    finally:
        stop_watcher.set()
        if not watcher_task.done():
            watcher_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watcher_task

    duration = time.monotonic() - started
    record_turn(result=state.result, duration=duration)
    log.info(
        "agent.turn_finished",
        turn_id=str(turn_id),
        result=state.result,
        attempts=len(state.attempts),
        tool_calls=state.tool_calls,
        iterations=state.iterations,
        active_elapsed_ms=_current_active_ms(state),
        duration_ms=round(duration * 1000, 2),
    )
    return state.result


async def _run(
    state: TurnState,
    *,
    registry: ToolRegistry,
    factory: AdapterFactory | None,
    executor_factory: ToolExecutorFactory | None,
    system_prompt: str | None = None,
) -> None:
    prepared = await _prepare(state, system_prompt=system_prompt)
    if prepared is None:
        state.result = TURN_FAILED
        return
    chain, conversation, system_prompt = prepared
    if not chain:
        state.result = await _finish(state, error_code=MODEL_NOT_CONFIGURED_CODE)
        return

    scope = _build_scope(state, registry=registry)
    executor = (
        executor_factory(scope) if executor_factory is not None and scope is not None else None
    )
    suspended = False
    try:
        # Зависимости порождения саб-агента доступны тулзу хода (D9).
        with subagent_deps(
            SubagentDeps(
                scope=scope,
                executor_factory=executor_factory,
                adapter_factory=factory,
            )
        ):
            result = await run_turn_loop(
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
                allow_durable_suspend=True,
            )
            suspended = result == TURN_WAITING_HUMAN
    finally:
        # При durable suspend ресурсы уже остановлены в Фазе 1, а БД-записи approval сохраняются.
        if executor is not None and not suspended:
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
    allow_durable_suspend: bool = False,
) -> str:
    """Многошаговый цикл хода v2: resume батча, mid-turn compaction, модель, тулзы (D2, D8)."""

    tool_iterations = state.current_iteration

    # Если ход возобновлён из `waiting_human`, доигрываем приостановленный батч с позиции k.
    if state.resumed_from_waiting:
        state.resumed_from_waiting = False
        if executor is None or not isinstance(executor, TurnToolExecutor):
            state.result = await _finish(state, error_code=UNEXPECTED_TOOL_CALL_CODE)
            return state.result
        resumed_step = await _resume_suspended_batch(
            state,
            executor=executor,
            probe=probe,
            allow_durable_suspend=allow_durable_suspend,
        )
        state.tool_calls += resumed_step.count
        if resumed_step.suspended:
            state.result = TURN_WAITING_HUMAN
            return state.result
        if resumed_step.cancelled:
            state.result = await _finish(state, cancelled=True)
            return state.result
        if resumed_step.failure_code is not None:
            state.result = await _finish(state, error_code=resumed_step.failure_code)
            return state.result
        if _detect_failure_loop(state, resumed_step.outcomes):
            state.result = await _finish(state, error_code=TOOL_ITERATION_LIMIT_CODE)
            return state.result
        await _save_tool_message(state, resumed_step.outcomes)
        conversation = await _reload_conversation(state, system_prompt=system_prompt)

    while True:
        if await _cancelled(probe):
            state.result = await _finish(state, cancelled=True)
            return state.result

        # Доставка live steering-заметок от участника перед следующей итерацией модели (v2, D3).
        conversation = await _deliver_steering_notes(
            state, conversation=conversation, system_prompt=system_prompt
        )

        # Mid-turn compaction проверяется перед КАЖДОЙ итерацией (Слой 1 + Слой 2).
        conversation = await compact_conversation(
            state,
            chain=chain,
            conversation=conversation,
            system_prompt=system_prompt,
            tools=registry.definitions(),
            factory=factory,
            last_input_tokens=state.last_input_tokens,
        )

        state.iterations += 1
        text, thinking, thinking_sig, tool_calls, cancelled = await _model_step(
            state,
            chain=chain,
            conversation=conversation,
            system_prompt=system_prompt,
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
            state.result = await _finish(state, error_code=UNEXPECTED_TOOL_CALL_CODE)
            return state.result

        tool_iterations += 1
        state.current_iteration = tool_iterations
        if tool_iterations > max_iterations:
            state.result = await _finish(state, error_code=TOOL_ITERATION_LIMIT_CODE)
            return state.result

        # Сохраняем структурированное сообщение ассистента ДО исполнения тулзов (blocks JSONB).
        await _save_assistant_tool_turn_message(
            state,
            text=text,
            thinking=thinking,
            thinking_signature=thinking_sig,
            tool_calls=tool_calls,
        )

        step = await _run_tool_calls(
            state=state,
            probe=probe,
            executor=executor,
            tool_calls=tool_calls,
            iteration=tool_iterations,
            allow_durable_suspend=allow_durable_suspend,
        )
        state.tool_calls += step.count
        if step.suspended:
            state.result = TURN_WAITING_HUMAN
            return state.result
        if step.cancelled:
            state.result = await _finish(state, cancelled=True)
            return state.result
        if step.failure_code is not None:
            state.result = await _finish(state, error_code=step.failure_code)
            return state.result
        if _detect_failure_loop(state, step.outcomes):
            state.result = await _finish(state, error_code=TOOL_ITERATION_LIMIT_CODE)
            return state.result

        await _save_tool_message(state, step.outcomes)
        conversation = await _reload_conversation(state, system_prompt=system_prompt)


def _detect_failure_loop(state: TurnState, outcomes: Sequence[ToolOutcome]) -> bool:
    """Детектор зацикливания: 3 одинаковых подряд падающих вызова завершают ход лимитом."""

    if not outcomes:
        return False
    if all(not item.is_error for item in outcomes):
        state.last_failure_sig = None
        state.consecutive_failures = 0
        return False
    if len(outcomes) == 1 and outcomes[0].is_error:
        item = outcomes[0]
        sig = (item.name, item.error_code or "error", item.content[:120])
        if sig == state.last_failure_sig:
            state.consecutive_failures += 1
        else:
            state.last_failure_sig = sig
            state.consecutive_failures = 1
        return state.consecutive_failures >= _MAX_IDENTICAL_FAILING_CALLS
    state.last_failure_sig = None
    state.consecutive_failures = 0
    return False


async def _model_step(
    state: TurnState,
    *,
    chain: Sequence[ResolvedModel],
    conversation: Conversation,
    system_prompt: str,
    registry: ToolRegistry,
    factory: AdapterFactory | None,
    probe: CancelProbe,
    usage_target: UsageTarget,
) -> tuple[str, str, str | None, list[ToolCall], bool]:
    """Один вызов модели с батчингом дельт `text`/`thinking` и перепроверкой окна на fallback."""

    parts: list[str] = []
    thinking_parts: list[str] = []
    thinking_signature: str | None = None
    tool_calls: list[ToolCall] = []
    step_attempts: list[Attempt] = []
    cancelled = False
    batcher = _StreamDeltaBatcher(
        state=state, probe=probe, batch_ms=get_settings().agent_stream_batch_ms
    )
    current_conv = conversation

    async def _prepare_for_fallback(
        resolved: ResolvedModel, _messages: tuple[Message, ...]
    ) -> tuple[Message, ...]:
        nonlocal current_conv
        # Перепроверяем компактизацию под окно контекста fallback-модели.
        recompacted = await compact_conversation(
            state,
            chain=(resolved,),
            conversation=current_conv,
            system_prompt=system_prompt,
            tools=registry.definitions(),
            factory=factory,
            last_input_tokens=state.last_input_tokens,
        )
        current_conv = recompacted
        return recompacted.messages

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
                prepare_messages=_prepare_for_fallback,
            )
        ) as events:
            async for event in events:
                if isinstance(event, ThinkingDelta):
                    if event.signature:
                        thinking_signature = event.signature
                    if event.thinking:
                        if not await batcher.push(STREAM_THINKING_DELTA, event.thinking):
                            cancelled = True
                            break
                        thinking_parts.append(event.thinking)
                        state.unsaved_thinking += event.thinking
                    if thinking_signature:
                        state.unsaved_thinking_signature = thinking_signature
                elif isinstance(event, TextDelta):
                    if not await batcher.push(STREAM_DELTA, event.text):
                        cancelled = True
                        break
                    state.text += event.text
                    state.unsaved_text += event.text
                    parts.append(event.text)
                elif isinstance(event, ToolCall):
                    tool_calls.append(event)
        if not cancelled:
            if not await batcher.flush():
                cancelled = True
    except ProviderError:
        with contextlib.suppress(Exception):
            await batcher.flush(ignore_cancel=True)
        if not await _cancelled(probe):
            raise
        cancelled = True
    except asyncio.CancelledError:
        # Уже полученные до отмены символы сбрасываются в поток, чтобы SSE совпал с историей.
        with contextlib.suppress(Exception):
            await asyncio.shield(batcher.flush(ignore_cancel=True))
        raise

    _apply_last_attempt(state)
    await _record_usage(state, step_attempts, usage_target=usage_target)
    return "".join(parts), "".join(thinking_parts), thinking_signature, tool_calls, cancelled


async def _run_tool_calls(
    *,
    state: TurnState,
    probe: CancelProbe,
    executor: ToolExecutor,
    tool_calls: Sequence[ToolCall],
    iteration: int,
    allow_durable_suspend: bool,
) -> ToolStep:
    """Исполняет батч: предзапись `queued`, параллельные read-only слайсы и durable suspend."""

    if not isinstance(executor, TurnToolExecutor):
        # Совместимость со сценарными фейковыми `ToolExecutor` в тестах.
        return await _run_legacy_tool_calls(
            probe=probe, executor=executor, tool_calls=tool_calls, iteration=iteration
        )

    requests = [
        ToolCallRequest(
            name=call.name,
            arguments=call.arguments,
            iteration=iteration,
            position=position,
            call_id=call.id,
            arguments_error=call.arguments_error,
        )
        for position, call in enumerate(tool_calls, start=1)
    ]
    prepared_batch = await executor.prepare_batch(requests)
    return await _execute_prepared_sequence(
        state=state,
        executor=executor,
        items=prepared_batch,
        prior_outcomes=[],
        probe=probe,
        iteration=iteration,
        allow_durable_suspend=allow_durable_suspend,
    )


async def _resume_suspended_batch(
    state: TurnState,
    *,
    executor: TurnToolExecutor,
    probe: CancelProbe,
    allow_durable_suspend: bool,
) -> ToolStep:
    """Возобновляет приостановленный батч `(turn_id, current_iteration)` строго с позиции `k`."""

    iteration = state.current_iteration
    async with session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(AgentToolCall)
                    .where(
                        AgentToolCall.turn_id == state.turn_id,
                        AgentToolCall.iteration == iteration,
                    )
                    .order_by(AgentToolCall.position)
                )
            )
            .scalars()
            .all()
        )
        # Отвязываем ORM-строки от закрываемой сессии (данные читаются дальше).
        for row in rows:
            session.expunge(row)

    if not rows:
        return ToolStep()

    outcomes: list[ToolOutcome] = []
    executed_count = 0
    remaining: list[PreparedToolCall] = []

    for row in rows:
        if row.status in _TERMINAL_CALL_STATUSES:
            # Уже завершённые вызовы `0..k-1` НИКОГДА не повторяются (D2).
            outcomes.append(
                ToolOutcome(
                    tool_call_id=row.id,
                    name=row.name,
                    status=row.status,
                    content=row.result or "",
                    is_error=row.is_error,
                    error_code=row.error_code,
                    duration_ms=row.duration_ms,
                    approval_id=row.approval_id,
                    sandbox_run_id=row.sandbox_run_id,
                    subagent_session_id=row.subagent_session_id,
                    mcp_server_id=row.mcp_server_id,
                    provider_call_id=row.provider_call_id or str(row.id),
                )
            )
            continue
        if row.status == TOOL_CALL_PENDING_APPROVAL:
            if await _cancelled(probe):
                return ToolStep(outcomes=tuple(outcomes), count=executed_count, cancelled=True)
            try:
                resumed = await executor.resume_suspended_call(row)
            except ApprovalExpired:
                return ToolStep(
                    outcomes=tuple(outcomes),
                    count=executed_count,
                    failure_code=APPROVAL_TIMEOUT_CODE,
                )
            except ToolCancelled:
                return ToolStep(outcomes=tuple(outcomes), count=executed_count, cancelled=True)
            except ToolsError as exc:
                return ToolStep(
                    outcomes=tuple(outcomes), count=executed_count, failure_code=exc.code
                )
            if resumed is None:
                # Подтверждение всё ещё ожидает решения: возвращаем ход в `waiting_human`.
                await _reenter_waiting_human(
                    state, iteration=iteration, approval_id=row.approval_id
                )
                executor.mark_suspended()
                return ToolStep(outcomes=tuple(outcomes), count=executed_count, suspended=True)
            executed_count += 1
            outcomes.append(resumed)
            continue
        if row.status == TOOL_CALL_QUEUED:
            remaining.append(
                PreparedToolCall(
                    call_id=row.id,
                    provider_call_id=row.provider_call_id or str(row.id),
                    name=row.name,
                    arguments=dict(row.arguments),
                    iteration=row.iteration,
                    position=row.position,
                )
            )

    if not remaining:
        return ToolStep(outcomes=tuple(outcomes), count=executed_count)

    tail_step = await _execute_prepared_sequence(
        state=state,
        executor=executor,
        items=remaining,
        prior_outcomes=outcomes,
        probe=probe,
        iteration=iteration,
        allow_durable_suspend=allow_durable_suspend,
    )
    return ToolStep(
        outcomes=tail_step.outcomes,
        count=executed_count + tail_step.count,
        cancelled=tail_step.cancelled,
        suspended=tail_step.suspended,
        failure_code=tail_step.failure_code,
    )


async def _execute_prepared_sequence(
    *,
    state: TurnState,
    executor: TurnToolExecutor,
    items: Sequence[PreparedToolCall],
    prior_outcomes: list[ToolOutcome],
    probe: CancelProbe,
    iteration: int,
    allow_durable_suspend: bool,
) -> ToolStep:
    """Исполняет слайс предзаписанных вызовов: смежные read-only `allowed` — параллельно."""

    outcomes = list(prior_outcomes)
    count = 0
    idx = 0
    total = len(items)

    while idx < total:
        if await _cancelled(probe):
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)

        # Собираем смежный слайс read-only `allowed` вызовов для параллельного запуска.
        parallel_slice: list[PreparedToolCall] = []
        scan = idx
        while scan < total and await executor.is_parallel_eligible(items[scan]):
            parallel_slice.append(items[scan])
            scan += 1

        if len(parallel_slice) >= 2:
            batch_results: list[ToolOutcome | None] = [None] * len(parallel_slice)

            async def _run_one(
                slot: int,
                item: PreparedToolCall,
                target: list[ToolOutcome | None] = batch_results,
            ) -> None:
                target[slot] = await executor.execute_prepared(item, allow_suspend=False)

            parallel_cancelled = False
            parallel_error_code: str | None = None
            try:
                async with asyncio.TaskGroup() as tg:
                    for slot, item in enumerate(parallel_slice):
                        tg.create_task(_run_one(slot, item))
            except* ToolCancelled:
                parallel_cancelled = True
            except* ToolsError as eg:
                first_err = eg.exceptions[0]
                parallel_error_code = getattr(first_err, "code", "tool_failed")
            if parallel_cancelled:
                return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
            if parallel_error_code is not None:
                return ToolStep(
                    outcomes=tuple(outcomes),
                    count=count,
                    failure_code=parallel_error_code,
                )

            for outcome in batch_results:
                if outcome is not None:
                    outcomes.append(outcome)
                    count += 1
            idx = scan
            if await _cancelled(probe):
                return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
            continue

        # Последовательное исполнение (мутирующие, требующие approval или одиночные).
        item = items[idx]
        idx += 1
        try:
            outcome = await executor.execute_prepared(item, allow_suspend=allow_durable_suspend)
        except TurnSuspendRequested as suspend_req:
            await _perform_two_phase_suspend(
                state=state,
                executor=executor,
                req=suspend_req,
                iteration=iteration,
            )
            return ToolStep(outcomes=tuple(outcomes), count=count, suspended=True)
        except ApprovalExpired:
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
        if outcome.provider_call_id is None:
            outcome = ToolOutcome(
                tool_call_id=outcome.tool_call_id,
                name=outcome.name,
                status=outcome.status,
                content=outcome.content,
                is_error=outcome.is_error,
                error_code=outcome.error_code,
                duration_ms=outcome.duration_ms,
                approval_id=outcome.approval_id,
                sandbox_run_id=outcome.sandbox_run_id,
                subagent_session_id=outcome.subagent_session_id,
                mcp_server_id=outcome.mcp_server_id,
                provider_call_id=item.provider_call_id,
            )
        outcomes.append(outcome)
        if await _cancelled(probe):
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)

    return ToolStep(outcomes=tuple(outcomes), count=count)


async def _perform_two_phase_suspend(
    *,
    state: TurnState,
    executor: TurnToolExecutor,
    req: TurnSuspendRequested,
    iteration: int,
) -> None:
    """Двухфазный атомарный durable suspend (D2, D8).

    Фаза 1 (вне транзакции БД): снимок незакоммиченных правок `refs/berry/wip/<turn_id>`
    (или tarball при отсутствии git) + остановка контейнера и закрытие MCP.
    Фаза 2 (ОДНА атомарная транзакция БД): создание `Approval`, перевод вызова в
    `pending_approval`, перевод хода в `waiting_human` с сохранением `active_elapsed_ms`,
    `current_iteration` и `wip_ref`.
    """

    # Фаза 1: внешний I/O (WIP-снимок и остановка контейнера).
    wip_ref = await executor.snapshot_wip()
    await executor.suspend_resources()

    # Фаза 2: одна атомарная транзакция — Approval становится виден только после остановки!
    backend = get_approval_backend()
    if backend is None or state.workspace_id is None or state.session_id is None:
        raise ToolsError("Бэкенд подтверждений не зарегистрирован")

    active_ms = _current_active_ms(state)
    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None:
            return
        approval_id: uuid.UUID | None = None
        question_id: uuid.UUID | None = None
        # Срок ожидания человека независим от активного таймаута хода (`deadline=None`).
        if req.wait_kind == "question":
            question_id = await backend.create_question(
                session,
                workspace_id=state.workspace_id,
                session_id=state.session_id,
                turn_id=state.turn_id,
                question=str(req.extra.get("question") or req.arguments.get("question") or ""),
                context=req.extra.get("context", req.arguments.get("context")),
                deadline=None,
            )
        elif req.wait_kind == "task_acceptance":
            approval_id = await backend.create_acceptance_approval(
                session,
                workspace_id=state.workspace_id,
                session_id=state.session_id,
                turn_id=state.turn_id,
                summary=str(req.extra.get("summary") or req.arguments.get("summary") or ""),
                deadline=None,
            )
        else:
            approval_id = await backend.create_approval(
                session,
                workspace_id=state.workspace_id,
                session_id=state.session_id,
                turn_id=state.turn_id,
                tool_call_id=req.call_id,
                tool_name=req.tool_name,
                arguments=req.arguments,
                deadline=None,
            )
        call = await session.get(AgentToolCall, req.call_id)
        if call is not None:
            already_started = call.started_at is not None
            call.status = TOOL_CALL_PENDING_APPROVAL
            if approval_id is not None:
                call.approval_id = approval_id
            if not already_started:
                call.started_at = datetime.now(UTC)
            await session.flush()
            if not already_started:
                await publish(
                    session,
                    event_type=TOOL_CALL_STARTED,
                    payload={
                        "entity_id": str(call.id),
                        "session_id": str(state.session_id),
                        "turn_id": str(state.turn_id),
                        "name": call.name,
                        "kind": call.kind,
                        "iteration": call.iteration,
                        "position": call.position,
                    },
                    idempotency_key=f"tool_call:{call.id}:started",
                    workspace_id=state.workspace_id,
                )
                await append_event(
                    session,
                    session_id=state.session_id,
                    turn_id=state.turn_id,
                    type=STREAM_TOOL_CALL_STARTED,
                    data=dict(
                        tool_call_started_data(
                            tool_call_id=call.id,
                            turn_id=state.turn_id,
                            name=call.name,
                            kind=call.kind,
                            iteration=call.iteration,
                            status=TOOL_CALL_PENDING_APPROVAL,
                        )
                    ),
                )

        turn.attempts = [attempt.as_dict() for attempt in state.attempts]
        if state.model is not None:
            turn.model_id = state.model.model.id
        if state.served_model is not None:
            turn.served_model = state.served_model

        await suspend_turn(
            session,
            turn=turn,
            current_iteration=iteration,
            active_elapsed_ms=active_ms,
            wip_ref=wip_ref,
            approval_id=approval_id,
            tool_call_id=req.call_id,
        )
        await backend.on_turn_waiting_human(session, turn_id=state.turn_id, wait_kind=req.wait_kind)
        stream_data: dict[str, Any] = {
            "turn_id": str(state.turn_id),
            "wait_kind": req.wait_kind,
            "tool_call_id": str(req.call_id),
            "tool_name": req.tool_name,
            "iteration": iteration,
        }
        if approval_id is not None:
            stream_data["approval_id"] = str(approval_id)
        if question_id is not None:
            stream_data["question_id"] = str(question_id)
        await append_event(
            session,
            session_id=state.session_id,
            turn_id=state.turn_id,
            type=STREAM_TURN_WAITING_HUMAN,
            data=stream_data,
        )


async def _reenter_waiting_human(
    state: TurnState, *, iteration: int, approval_id: uuid.UUID | None
) -> None:
    """Возвращает ход обратно в `waiting_human`, если возобновление пришло до решения approval."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None or turn.status != TURN_RUNNING:
            return
        await suspend_turn(
            session,
            turn=turn,
            current_iteration=iteration,
            active_elapsed_ms=_current_active_ms(state),
            approval_id=approval_id,
        )


async def _run_legacy_tool_calls(
    *,
    probe: CancelProbe,
    executor: ToolExecutor,
    tool_calls: Sequence[ToolCall],
    iteration: int,
) -> ToolStep:
    """Последовательное исполнение для тестовых `ToolExecutor`, не реализующих `prepare_batch`."""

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
            arguments_error=call.arguments_error,
        )
        try:
            outcome = await executor.execute(request)
        except ApprovalExpired:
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
        if outcome.provider_call_id is None:
            outcome = ToolOutcome(
                tool_call_id=outcome.tool_call_id,
                name=outcome.name,
                status=outcome.status,
                content=outcome.content,
                is_error=outcome.is_error,
                error_code=outcome.error_code,
                duration_ms=outcome.duration_ms,
                approval_id=outcome.approval_id,
                sandbox_run_id=outcome.sandbox_run_id,
                subagent_session_id=outcome.subagent_session_id,
                mcp_server_id=outcome.mcp_server_id,
                provider_call_id=call.id,
            )
        outcomes.append(outcome)
        if await _cancelled(probe):
            return ToolStep(outcomes=tuple(outcomes), count=count, cancelled=True)
    return ToolStep(outcomes=tuple(outcomes), count=count)


async def _save_assistant_tool_turn_message(
    state: TurnState,
    *,
    text: str,
    thinking: str,
    thinking_signature: str | None,
    tool_calls: Sequence[ToolCall],
) -> None:
    """Сохраняет структурированное сообщение ассистента (`thinking` + `text` + `tool_use`)."""

    if state.session_id is None:
        return
    blocks: list[ContentBlock] = []
    if thinking:
        blocks.append(ThinkingBlock(thinking=thinking, signature=thinking_signature))
    if text:
        blocks.append(TextBlock(text=text))
    for call in tool_calls:
        blocks.append(ToolCallBlock(id=call.id, name=call.name, arguments=call.arguments))
    if not blocks:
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
            blocks=serialize_blocks(blocks),
            turn_id=state.turn_id,
        )
    # Сбрасываем буфер текущей итерации целиком — никакого сдвига `saved_length`!
    state.unsaved_text = ""
    state.unsaved_thinking = ""
    state.unsaved_thinking_signature = None
    state.saved_length = len(state.text)


async def _save_tool_message(state: TurnState, outcomes: Sequence[ToolOutcome]) -> None:
    """Результаты группы вызовов сохраняются сообщением роли `tool` с `provider_call_id` (D2)."""

    records = [
        ToolResultRecord(
            tool_call_id=outcome.tool_call_id,
            provider_call_id=outcome.provider_call_id or str(outcome.tool_call_id),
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
    """Расход каждого успешного вызова модели пишется своей записью (D1, D8, D9)."""

    for attempt in attempts:
        if attempt.result != RESULT_SUCCESS or attempt.usage is None:
            continue
        state.usage = _accumulate_usage(state.usage, attempt.usage)
        state.last_input_tokens = attempt.usage.input_tokens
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
    """Суммарные токены хода: каждый вызов модели добавляет свои (D1, D8)."""

    if current is None:
        return addition
    return Usage(
        input_tokens=current.input_tokens + addition.input_tokens,
        output_tokens=current.output_tokens + addition.output_tokens,
        cached_tokens=current.cached_tokens + addition.cached_tokens,
        cache_creation_tokens=current.cache_creation_tokens + addition.cache_creation_tokens,
        reasoning_tokens=current.reasoning_tokens + addition.reasoning_tokens,
    )


def _apply_last_attempt(state: TurnState) -> None:
    """Модель последнего вызова: usage отказавшей модели не учитывается."""

    if not state.attempts:
        return
    last = state.attempts[-1]
    state.model = last.resolved
    state.served_model = last.served_model


async def _begin(
    state: TurnState,
    *,
    job_id: uuid.UUID | None,
    attempt: int,
    worker_id: str | None = None,
) -> bool:
    """Атомарно захватывает ход (`queued`/`waiting_human`/expired lease)."""

    settings = get_settings()
    now = datetime.now(UTC)
    lease_owner = worker_id or f"runtime-{uuid.uuid4().hex[:8]}"
    lease_expires_at = now + timedelta(seconds=settings.worker_lease_seconds)

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None:
            return False
        state.session_id = turn.session_id
        agent_session = await session.get(AgentSession, turn.session_id)
        if agent_session is not None:
            state.workspace_id = agent_session.workspace_id
            state.project_id = agent_session.project_id

        if turn.status in FINAL_STATUSES:
            state.result = turn.status
            return False

        if turn.status == TURN_RUNNING and _lease_lost(turn, job_id=job_id, attempt=attempt):
            await fail_interrupted_turn(session, turn=turn)
            state.result = TURN_FAILED
            return False

        if turn.status == TURN_RUNNING and turn.lease_expires_at is not None:
            if turn.lease_expires_at >= now:
                # Ход уже исполняется живым воркером с действующим lease: защита от дубля!
                state.result = TURN_RUNNING
                return False
            # Истёкший lease: если прежний воркер уже отдал текст, финализируем как interrupted.
            partial = await collect_turn_text(session, turn_id=turn.id)
            if partial.strip():
                await fail_interrupted_turn(session, turn=turn)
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

        was_queued = turn.status == TURN_QUEUED
        was_waiting_human = turn.status == TURN_WAITING_HUMAN

        # Атомарный захват хода одним условным UPDATE (D8).
        claim = await session.execute(
            update(AgentTurn)
            .where(
                AgentTurn.id == state.turn_id,
                AgentTurn.cancel_requested.is_(False),
                or_(
                    AgentTurn.status == TURN_QUEUED,
                    AgentTurn.status == TURN_WAITING_HUMAN,
                    and_(
                        AgentTurn.status == TURN_RUNNING,
                        or_(
                            AgentTurn.lease_expires_at.is_(None),
                            AgentTurn.lease_expires_at < now,
                        ),
                    ),
                ),
            )
            .values(
                status=TURN_RUNNING,
                lease_owner=lease_owner,
                lease_expires_at=lease_expires_at,
                started_at=func.coalesce(AgentTurn.started_at, now),
            )
            .execution_options(synchronize_session=False)
        )
        if not isinstance(claim, CursorResult) or claim.rowcount == 0:
            state.result = TURN_RUNNING
            return False

        await session.refresh(turn)
        state.prior_active_elapsed_ms = int(turn.active_elapsed_ms or 0)
        state.current_iteration = int(turn.current_iteration or 0)
        state.resumed_from_waiting = was_waiting_human
        state.lease_owner = lease_owner
        state.run_started_monotonic = time.monotonic()

        if was_waiting_human:
            backend = get_approval_backend()
            if backend is not None:
                await backend.on_turn_resumed(session, turn_id=state.turn_id)

        if was_queued and agent_session is not None:
            await publish(
                session,
                event_type=AGENT_TURN_STARTED,
                payload={
                    "entity_id": str(turn.id),
                    "session_id": str(turn.session_id),
                    "job_id": str(turn.job_id) if turn.job_id is not None else None,
                    "model_id": str(turn.model_id) if turn.model_id is not None else None,
                },
                idempotency_key=f"agent_turn:{turn.id}:started",
                workspace_id=agent_session.workspace_id,
            )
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


async def recover_expired_turns(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Восстанавливает зависшие в `running` ходы (вкл. не-воркфлоу) после SIGKILL воркера (D8)."""

    moment = now or datetime.now(UTC)
    stmt = (
        select(AgentTurn)
        .where(
            AgentTurn.status == TURN_RUNNING,
            AgentTurn.lease_expires_at.is_not(None),
            AgentTurn.lease_expires_at < moment,
        )
        .with_for_update(skip_locked=True)
        .limit(50)
    )
    stale_turns = list((await session.execute(stmt)).scalars().all())
    recovered = 0
    backend = get_approval_backend()
    for turn in stale_turns:
        wip_ref = turn.wip_ref
        turn.wip_ref = None
        await fail_interrupted_turn(session, turn=turn)
        agent_session = await session.get(AgentSession, turn.session_id)
        if agent_session is not None:
            await cancel_open_tool_calls(
                session,
                workspace_id=agent_session.workspace_id,
                session_id=agent_session.id,
                turn_id=turn.id,
                now=moment,
            )
            if backend is not None:
                await backend.cancel_pending_approvals(
                    session,
                    workspace_id=agent_session.workspace_id,
                    turn_id=turn.id,
                )
            if wip_ref:
                root_dir = Path(get_settings().sandbox_root)
                with contextlib.suppress(Exception):
                    await cleanup_turn_wip_snapshot(
                        sandbox_root=root_dir,
                        project_id=agent_session.project_id,
                        wip_ref=wip_ref,
                    )
        recovered += 1
    return recovered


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


async def _deliver_steering_notes(
    state: TurnState, *, conversation: Conversation, system_prompt: str
) -> Conversation:
    """Атомарно забирает pending steering-заметки узла и добавляет их в контекст хода."""

    loader = _steering_loader
    if loader is None or state.session_id is None:
        return conversation
    async with session_scope() as session:
        notes = await loader(session, state.turn_id)
        if not notes:
            return conversation
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return conversation
        for note_text in notes:
            await add_message(
                session,
                agent_session=agent_session,
                role=MESSAGE_ROLE_USER,
                content=f"[Направление от участника]: {note_text}",
                turn_id=state.turn_id,
            )
    return await _reload_conversation(state, system_prompt=system_prompt)


async def _prepare(
    state: TurnState, *, system_prompt: str | None = None
) -> tuple[list[ResolvedModel], Conversation, str] | None:
    """Цепочка моделей и контекст хода: воркер разрешает модель заново перед вызовом (D6)."""

    if state.session_id is None:
        return None
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, state.session_id)
        if agent_session is None:
            return None
        state.workspace_id = agent_session.workspace_id
        state.project_id = agent_session.project_id
        effective_role_key = agent_session.role_key
        fallback_role_keys: tuple[str, ...] = ()
        if _role_alias_resolver is not None:
            effective_role_key, fallback_role_keys = _role_alias_resolver(agent_session.role_key)
        chain = await resolve_chain(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
            role_key=effective_role_key,
            fallback_role_keys=fallback_role_keys,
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
    tools: Sequence[ToolDefinition] = (),
    factory: AdapterFactory | None = None,
    last_input_tokens: int | None = None,
) -> Conversation:
    """Многоуровневая mid-turn компактизация: Слой 1 ($0 collapse) + Слой 2 (rolling LLM)."""

    first = chain[0]
    if not needs_compaction(
        conversation,
        context_window=first.model.context_window,
        tools=tools,
        max_output_tokens=first.model.max_output_tokens,
        last_input_tokens=last_input_tokens,
    ):
        return conversation

    # Слой 1 ($0): сворачиваем старые крупные `tool_result` до вызова LLM.
    collapsed, did_collapse = collapse_old_tool_results(conversation)
    if did_collapse and not needs_compaction(
        collapsed,
        context_window=first.model.context_window,
        tools=tools,
        max_output_tokens=first.model.max_output_tokens,
    ):
        return collapsed

    # Слой 2: rolling summary `[previous_summary] + old_atomic_groups` через всю fallback-цепочку.
    plan = compaction_plan(conversation)
    if not plan.messages:
        return collapsed if did_collapse else conversation

    summary_messages = build_summary_input(
        plan.messages,
        plan.tool_calls,
        previous_summary=conversation.summary,
    )
    used_model, text, usage, served_model = await summarize_with_fallback(
        chain=chain,
        messages=summary_messages,
        build_adapter_fn=lambda resolved: build_adapter(resolved, factory=factory),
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
            model=used_model.model,
            provider_type=used_model.provider.type,
            text=text,
            covers_through_seq=plan.covers_through_seq,
            kept_messages=plan.kept_messages,
            usage=usage,
            served_model=served_model,
        )
    # После сжатия сбрасываем калибровку старого окна: следующий шаг измерит новое.
    state.last_input_tokens = None
    return rebuild_conversation(
        system_prompt=system_prompt, summary=summary, history=kept, tool_calls=kept_calls
    )


async def _append_stream_chunk(
    state: TurnState,
    event_type: str,
    text: str,
    probe: CancelProbe,
    *,
    ignore_cancel: bool = False,
) -> bool:
    """Записывает батч фрагментов потока; False — ход отменён или уже завершён."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        if turn is None or turn.status in FINAL_STATUSES:
            return False
        if not ignore_cancel and await probe(session):
            return False
        await append_event(
            session,
            session_id=turn.session_id,
            turn_id=turn.id,
            type=event_type,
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
    """Завершает ход одной транзакцией: сообщение, переход, точный расход, уборка WIP."""

    if state.session_id is None:
        return TURN_FAILED
    wip_ref: str | None = None
    project_id = state.project_id
    active_ms = _current_active_ms(state)
    final_status = TURN_FAILED

    async with session_scope() as session:
        turn = await session.get(AgentTurn, state.turn_id)
        agent_session = await session.get(AgentSession, state.session_id)
        if turn is None or agent_session is None:
            return TURN_FAILED
        project_id = agent_session.project_id
        if turn.status in FINAL_STATUSES:
            return turn.status

        wip_ref = turn.wip_ref
        turn.wip_ref = None
        turn.active_elapsed_ms = active_ms
        turn.current_iteration = state.current_iteration
        turn.attempts = [attempt.as_dict() for attempt in state.attempts]
        turn.model_id = state.model.model.id if state.model is not None else turn.model_id
        turn.served_model = state.served_model or turn.served_model

        message_id: uuid.UUID | None = None
        content_length = len(state.text)
        remaining = state.unsaved_text
        if remaining.strip():
            blocks: list[ContentBlock] = []
            if state.unsaved_thinking:
                blocks.append(
                    ThinkingBlock(
                        thinking=state.unsaved_thinking,
                        signature=state.unsaved_thinking_signature,
                    )
                )
            blocks.append(TextBlock(text=remaining))
            added = await add_message(
                session,
                agent_session=agent_session,
                role=MESSAGE_ROLE_ASSISTANT,
                content=remaining,
                blocks=serialize_blocks(blocks),
                turn_id=turn.id,
            )
            message_id = added.message.id
            state.unsaved_text = ""
            state.unsaved_thinking = ""
            state.unsaved_thinking_signature = None
            state.saved_length = len(state.text)

        payload: dict[str, Any] = {
            "turn_id": str(turn.id),
            "message_id": str(message_id) if message_id is not None else None,
        }
        if cancelled:
            backend = get_approval_backend()
            if backend is not None:
                await backend.cancel_pending_approvals(
                    session,
                    workspace_id=agent_session.workspace_id,
                    turn_id=turn.id,
                )
            await cancel_open_tool_calls(
                session,
                workspace_id=agent_session.workspace_id,
                session_id=agent_session.id,
                turn_id=turn.id,
            )
            await cancel_turn(
                session,
                turn=turn,
                message_id=message_id,
                content_length=content_length,
                duration_ms=active_ms,
            )
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_CANCELLED,
                data=payload,
            )
            final_status = TURN_CANCELLED
        elif error_code is not None:
            await fail_turn(
                session,
                turn=turn,
                error_code=error_code,
                content_length=content_length,
                duration_ms=active_ms,
            )
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_FAILED,
                data={**payload, "error_code": error_code},
            )
            final_status = TURN_FAILED
        else:
            usage_payload = await _usage_payload_from_db(session, state)
            await complete_turn(
                session,
                turn=turn,
                message_id=message_id,
                content_length=content_length,
                duration_ms=active_ms,
            )
            await append_event(
                session,
                session_id=turn.session_id,
                turn_id=turn.id,
                type=STREAM_TURN_COMPLETED,
                data={
                    **payload,
                    **usage_payload,
                    **dict(
                        turn_completed_data(
                            tool_calls=state.tool_calls, iterations=state.iterations
                        )
                    ),
                },
            )
            final_status = TURN_SUCCEEDED

    # Удаляем WIP-снимок (`refs/berry/wip/<turn_id>` или tarball) после завершения хода.
    if wip_ref and project_id is not None:
        root_dir = Path(get_settings().sandbox_root)
        with contextlib.suppress(Exception):
            await cleanup_turn_wip_snapshot(
                sandbox_root=root_dir,
                project_id=project_id,
                wip_ref=wip_ref,
            )
    return final_status


async def _usage_payload_from_db(session: AsyncSession, state: TurnState) -> dict[str, Any]:
    """Точная пошаговая сумма токенов и `Decimal`-стоимости всех вызовов хода (вкл. саб-агентов)."""

    totals = await turn_usage_totals(session, turn_id=state.turn_id)
    has_usage = (
        totals.input_tokens
        or totals.output_tokens
        or totals.cached_tokens
        or totals.cache_creation_tokens
        or totals.reasoning_tokens
        or totals.costs
    )
    if not has_usage and state.usage is None:
        return {}
    payload: dict[str, Any] = {
        "input_tokens": totals.input_tokens,
        "output_tokens": totals.output_tokens,
        "cached_tokens": totals.cached_tokens,
        "cache_creation_tokens": totals.cache_creation_tokens,
        "reasoning_tokens": totals.reasoning_tokens,
    }
    if state.model is not None:
        payload["model_identifier"] = state.model.model.model_id
        payload["served_model"] = state.served_model
        payload["provider_type"] = state.model.provider.type
    if totals.costs:
        # Основная валюта (USD или единственная валюта хода) + точная карта по валютам.
        primary_currency = "USD" if "USD" in totals.costs else next(iter(totals.costs))
        payload["cost"] = str(totals.costs[primary_currency])
        payload["currency"] = primary_currency
        payload["costs"] = {cur: str(val) for cur, val in totals.costs.items()}
    else:
        payload["cost"] = None
        payload["currency"] = None
    return payload
