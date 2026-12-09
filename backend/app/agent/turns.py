"""Ход агента: состояния, переходы и постановка задачи в очередь.

Отправка сообщения в одной транзакции создаёт сообщение, ход в состоянии `queued` и
задачу `agent.run_turn` в очереди `agent` (D1): ответ API не ждёт вызова модели.
Частичный уникальный индекс не даёт создать второй активный ход (D3), а событие
публикуется на каждый переход состояния.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.assignments import resolve_chain
from app.agent.errors import ModelNotConfiguredError, SessionArchivedError, TurnActiveError
from app.agent.events import (
    AGENT_TURN_CANCELLED,
    AGENT_TURN_COMPLETED,
    AGENT_TURN_FAILED,
    AGENT_TURN_STARTED,
)
from app.agent.messages import add_message, find_message_by_client_id
from app.agent.models import (
    MESSAGE_ROLE_USER,
    SESSION_ACTIVE,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    AgentMessage,
    AgentSession,
    AgentTurn,
)
from app.core.errors import ConflictError, NotFoundError
from app.events.publisher import publish
from app.worker.queue import AGENT_QUEUE, enqueue

RUN_TURN_JOB = "agent.run_turn"
ACTIVE_STATUSES = (TURN_QUEUED, TURN_RUNNING)
FINAL_STATUSES = (TURN_SUCCEEDED, TURN_FAILED, TURN_CANCELLED)

# Допустимые переходы: из активного состояния — в running или итоговое, из итогового —
# никуда. Повторный переход в итоговое состояние отклоняется конфликтом.
_TRANSITIONS: dict[str, frozenset[str]] = {
    TURN_QUEUED: frozenset({TURN_RUNNING, TURN_FAILED, TURN_CANCELLED}),
    TURN_RUNNING: frozenset({TURN_SUCCEEDED, TURN_FAILED, TURN_CANCELLED}),
    TURN_SUCCEEDED: frozenset(),
    TURN_FAILED: frozenset(),
    TURN_CANCELLED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class SendResult:
    """Результат отправки сообщения: сообщение, ход и признак новой записи."""

    message: AgentMessage
    turn: AgentTurn
    created: bool


async def find_active_turn(session: AsyncSession, *, session_id: uuid.UUID) -> AgentTurn | None:
    """Ход сессии в состоянии queued или running, если он есть."""

    result = await session.execute(
        select(AgentTurn).where(
            AgentTurn.session_id == session_id,
            AgentTurn.status.in_(ACTIVE_STATUSES),
        )
    )
    return result.scalar_one_or_none()


async def get_turn(session: AsyncSession, *, turn_id: uuid.UUID) -> AgentTurn:
    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        raise NotFoundError("Ход не найден")
    return turn


async def is_turn_cancelled(session: AsyncSession, turn_id: uuid.UUID) -> bool:
    """Запрошена ли отмена хода: исполнитель спрашивает это во время ожидания approval.

    Отсутствие хода считается отменой: ход, которого нет, исполнять нельзя (D3).
    """

    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        return True
    return turn.cancel_requested or turn.status in FINAL_STATUSES


async def send_message(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    content: str,
    client_message_id: str | None = None,
) -> SendResult:
    """Сохраняет сообщение пользователя, создаёт ход и ставит задачу в очередь `agent`.

    Всё происходит в одной транзакции вызывающего: откат отменяет и сообщение, и ход, и
    задачу. Повторная отправка с тем же клиентским идентификатором возвращает прежние
    сообщение и ход, не создавая второй ход.
    """

    if client_message_id is not None:
        existing = await find_message_by_client_id(
            session, session_id=agent_session.id, client_message_id=client_message_id
        )
        if existing is not None:
            if existing.turn_id is None:
                raise ConflictError("Сообщение сохранено без хода: состояние сессии повреждено")
            turn = await get_turn(session, turn_id=existing.turn_id)
            return SendResult(message=existing, turn=turn, created=False)

    if agent_session.status != SESSION_ACTIVE:
        raise SessionArchivedError("Сессия архивирована: новые сообщения не принимаются")
    if await find_active_turn(session, session_id=agent_session.id) is not None:
        raise TurnActiveError("В сессии уже выполняется ход")
    # Сессия роли офиса разрешает цепочку по роли, остальные — по проекту (D8).
    chain = await resolve_chain(
        session,
        workspace_id=agent_session.workspace_id,
        project_id=agent_session.project_id,
        role_key=agent_session.role_key,
    )
    if not chain:
        raise ModelNotConfiguredError("Для проекта не назначена ни одна включённая модель")

    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED, attempts=[])
    try:
        # Savepoint: гонка двух отправок откатывает только вставку второго хода.
        async with session.begin_nested():
            session.add(turn)
            await session.flush()
    except IntegrityError as exc:
        raise TurnActiveError("В сессии уже выполняется ход") from exc

    # max_attempts=1: повторный вызов модели после падения дублировал бы расход (D3).
    job = await enqueue(
        session,
        type=RUN_TURN_JOB,
        payload={"turn_id": str(turn.id), "session_id": str(agent_session.id)},
        queue=AGENT_QUEUE,
        max_attempts=1,
    )
    turn.job_id = job.id
    await session.flush()

    added = await add_message(
        session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content=content,
        client_message_id=client_message_id,
        turn_id=turn.id,
    )
    return SendResult(message=added.message, turn=turn, created=True)


async def _create_unqueued_turn(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    content: str,
) -> AgentTurn:
    """Ход без задачи в очереди: сообщение и ход в транзакции вызывающего."""

    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED, attempts=[])
    session.add(turn)
    await session.flush()
    await add_message(
        session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content=content,
        turn_id=turn.id,
    )
    return turn


async def start_child_turn(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    content: str,
) -> AgentTurn:
    """Ход дочерней сессии саб-агента: задание и ход без задачи в очереди.

    Дочерний ход исполняет родительский ход, поэтому задача в очередь не ставится:
    иначе воркер исполнил бы его повторно (D9).
    """

    return await _create_unqueued_turn(session, agent_session=agent_session, content=content)


async def create_step_turn(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    content: str,
) -> AgentTurn:
    """Ход шага задачи для попытки ноды: сообщение и ход без задачи в очереди (D8).

    Ход попытки исполняет задача `workflow.node` движка, поэтому задача в очередь не
    ставится: иначе воркер исполнил бы его повторно. Сессия роли создаётся на попытку,
    поэтому активного хода в ней нет.
    """

    return await _create_unqueued_turn(session, agent_session=agent_session, content=content)


async def mark_running(
    session: AsyncSession, *, turn: AgentTurn, model_id: uuid.UUID | None = None
) -> None:
    """Переводит ход в running и публикует событие начала."""

    _transition(turn, TURN_RUNNING)
    turn.started_at = _now()
    if model_id is not None:
        turn.model_id = model_id
    await session.flush()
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
        workspace_id=await _workspace_id(session, turn),
    )


async def complete_turn(
    session: AsyncSession,
    *,
    turn: AgentTurn,
    message_id: uuid.UUID | None = None,
    content_length: int = 0,
    duration_ms: int | None = None,
) -> None:
    """Переводит ход в succeeded и публикует событие завершения."""

    _transition(turn, TURN_SUCCEEDED)
    turn.lease_owner = None
    turn.lease_expires_at = None
    turn.finished_at = _now()
    await session.flush()
    await publish(
        session,
        event_type=AGENT_TURN_COMPLETED,
        payload={
            **_turn_payload(turn),
            "message_id": str(message_id) if message_id is not None else None,
            "content_length": content_length,
            "duration_ms": _duration_ms(turn, duration_ms),
        },
        idempotency_key=f"agent_turn:{turn.id}:completed",
        workspace_id=await _workspace_id(session, turn),
    )


async def fail_turn(
    session: AsyncSession,
    *,
    turn: AgentTurn,
    error_code: str,
    error_message: str | None = None,
    content_length: int = 0,
    duration_ms: int | None = None,
) -> None:
    """Переводит ход в failed с кодом причины и публикует событие отказа."""

    _transition(turn, TURN_FAILED)
    turn.error_code = error_code
    turn.error_message = error_message
    turn.lease_owner = None
    turn.lease_expires_at = None
    turn.finished_at = _now()
    await session.flush()
    await publish(
        session,
        event_type=AGENT_TURN_FAILED,
        payload={
            **_turn_payload(turn),
            "error_code": error_code,
            "content_length": content_length,
            "duration_ms": _duration_ms(turn, duration_ms),
        },
        idempotency_key=f"agent_turn:{turn.id}:failed",
        workspace_id=await _workspace_id(session, turn),
    )


async def cancel_turn(
    session: AsyncSession,
    *,
    turn: AgentTurn,
    message_id: uuid.UUID | None = None,
    content_length: int = 0,
    duration_ms: int | None = None,
) -> None:
    """Переводит ход в cancelled и публикует событие отмены."""

    _transition(turn, TURN_CANCELLED)
    turn.lease_owner = None
    turn.lease_expires_at = None
    turn.finished_at = _now()
    await session.flush()
    await publish(
        session,
        event_type=AGENT_TURN_CANCELLED,
        payload={
            **_turn_payload(turn),
            "message_id": str(message_id) if message_id is not None else None,
            "content_length": content_length,
            "duration_ms": _duration_ms(turn, duration_ms),
        },
        idempotency_key=f"agent_turn:{turn.id}:cancelled",
        workspace_id=await _workspace_id(session, turn),
    )


async def request_cancel(session: AsyncSession, *, turn: AgentTurn) -> None:
    """Запрашивает отмену хода: завершённый ход отвечает конфликтом.

    Ход в состоянии queued отменяется сразу: воркер, взяв задачу, увидит итоговое
    состояние и не станет вызывать модель. Ход в состоянии running помечается флагом —
    воркер проверяет его перед записью каждого фрагмента (D3).
    """

    if turn.status in FINAL_STATUSES:
        raise ConflictError("Ход уже завершён")
    turn.cancel_requested = True
    if turn.status == TURN_QUEUED:
        await cancel_turn(session, turn=turn)
        return
    await session.flush()


def _transition(turn: AgentTurn, new_status: str) -> None:
    if new_status not in _TRANSITIONS[turn.status]:
        raise ConflictError(f"Недопустимый переход хода: {turn.status} -> {new_status}")
    turn.status = new_status


def _turn_payload(turn: AgentTurn) -> dict[str, object]:
    return {
        "entity_id": str(turn.id),
        "session_id": str(turn.session_id),
        "model_id": str(turn.model_id) if turn.model_id is not None else None,
        "served_model": turn.served_model,
        "attempts": max(len(turn.attempts), 1),
    }


def _duration_ms(turn: AgentTurn, duration_ms: int | None) -> int | None:
    if duration_ms is not None:
        return duration_ms
    if turn.started_at is None:
        return None
    return int((_now() - turn.started_at).total_seconds() * 1000)


async def _workspace_id(session: AsyncSession, turn: AgentTurn) -> uuid.UUID:
    agent_session = await session.get(AgentSession, turn.session_id)
    if agent_session is None:
        raise NotFoundError("Сессия агента не найдена")
    return agent_session.workspace_id


def _now() -> datetime:
    return datetime.now(UTC)
