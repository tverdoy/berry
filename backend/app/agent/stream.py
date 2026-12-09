"""События потока сессии: append-only запись с монотонным `seq` и чтение по курсору.

Фрагменты текста — не доменные изменения, поэтому они не попадают в event log (D2).
`seq` выдаётся атомарным увеличением `agent_sessions.last_stream_seq`: у сессии один
писатель, поэтому порядок `seq` совпадает с порядком записи.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NotRequired, TypedDict

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    STREAM_DELTA,
    AgentSession,
    AgentStreamEvent,
)
from app.agent.models import (
    STREAM_EVENT_TYPES as STREAM_EVENT_TYPES,
)
from app.core.config import get_settings
from app.core.errors import NotFoundError, ValidationError

CLEANUP_STREAM_JOB = "agent.cleanup_stream"


async def append_event(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    type: str,
    data: dict[str, Any] | None = None,
) -> AgentStreamEvent:
    """Добавляет событие потока сессии и возвращает его."""

    if type not in STREAM_EVENT_TYPES:
        raise ValidationError(f"Недопустимый тип события потока: {type}")
    # Атомарное увеличение: параллельный писатель получил бы свой `seq`, а не тот же.
    result = await session.execute(
        update(AgentSession)
        .where(AgentSession.id == session_id)
        .values(last_stream_seq=AgentSession.last_stream_seq + 1)
        .returning(AgentSession.last_stream_seq)
        .execution_options(synchronize_session=False)
    )
    seq = result.scalar_one_or_none()
    if seq is None:
        raise NotFoundError("Сессия агента не найдена")
    event = AgentStreamEvent(
        session_id=session_id,
        turn_id=turn_id,
        seq=int(seq),
        type=type,
        data=data or {},
    )
    session.add(event)
    await session.flush()
    return event


# Идентификатор события потока: UUID объекта или готовая строка.
Identifier = uuid.UUID | str


class ToolCallStartedData(TypedDict):
    """Данные события начала вызова тулза (D11).

    Имена полей зафиксированы design.md: клиент читает их без преобразований.
    """

    tool_call_id: str
    turn_id: str
    name: str
    kind: str
    iteration: int
    status: NotRequired[str]


class ToolCallCompletedData(TypedDict):
    """Данные события завершения вызова тулза (D11)."""

    tool_call_id: str
    turn_id: str
    name: str
    kind: str
    status: str
    duration_ms: NotRequired[int]
    result_length: NotRequired[int]
    full_result_length: NotRequired[int]
    truncated: NotRequired[bool]
    error_code: NotRequired[str]


class ToolOutputChunkData(TypedDict):
    """Потоковый чанк вывода команды песочницы (v2, D7)."""

    tool_call_id: str
    turn_id: str
    name: str
    stream: str
    chunk: str


class ApprovalRequestedData(TypedDict):
    """Данные события запроса подтверждения (D11)."""

    approval_id: str
    kind: str
    turn_id: str
    status: str
    expires_at: str
    # У подтверждения приёмки задачи вызова тулза нет (D6).
    tool_call_id: NotRequired[str]
    tool_name: NotRequired[str]
    decided_at: NotRequired[str]
    decided_by: NotRequired[str]
    comment: NotRequired[str]


class ApprovalResolvedData(TypedDict):
    """Данные события решения по подтверждению (D11).

    Комментарий человека есть только в потоке: в журнале event log хранится
    его длина (D10).
    """

    approval_id: str
    kind: str
    turn_id: str
    status: str
    tool_call_id: NotRequired[str]
    tool_name: NotRequired[str]
    decided_at: NotRequired[str]
    decided_by: NotRequired[str]
    comment: NotRequired[str]


class QuestionAskedData(TypedDict):
    """Данные события вопроса человеку: текст вопроса нужен карточке в чате (D11)."""

    question_id: str
    turn_id: str
    task_id: str
    step_id: str
    question: str
    status: str
    expires_at: str
    context: NotRequired[str]


class QuestionAnsweredData(TypedDict):
    """Данные события ответа на вопрос: ответ виден только в потоке сессии (D11)."""

    question_id: str
    turn_id: str
    task_id: str
    step_id: str
    answer: str
    status: str
    answered_by: NotRequired[str]
    answered_at: NotRequired[str]


class SurfaceOpenData(TypedDict):
    """Данные события открытия поверхности: адрес deep-link текущего проекта (D14)."""

    surface: str
    path: str
    params: NotRequired[dict[str, Any]]


class SubagentStartedData(TypedDict):
    """Данные события запуска саб-агента (D11)."""

    subagent_session_id: str
    tool_call_id: str
    turn_id: str
    name: str
    status: NotRequired[str]
    iterations: NotRequired[int]


class SubagentCompletedData(TypedDict):
    """Данные события завершения саб-агента (D11)."""

    subagent_session_id: str
    tool_call_id: str
    turn_id: str
    name: str
    status: str
    iterations: NotRequired[int]
    result_length: NotRequired[int]
    duration_ms: NotRequired[int]


class TurnCompletedData(TypedDict):
    """Данные итога хода: счётчики вызовов тулзов и итераций (D11)."""

    tool_calls: NotRequired[int]
    iterations: NotRequired[int]


def tool_call_started_data(
    *,
    tool_call_id: Identifier,
    turn_id: Identifier,
    name: str,
    kind: str,
    iteration: int,
    status: str | None = None,
) -> ToolCallStartedData:
    """Данные события начала вызова тулза: без аргументов и результата."""

    data: ToolCallStartedData = {
        "tool_call_id": str(tool_call_id),
        "turn_id": str(turn_id),
        "name": name,
        "kind": kind,
        "iteration": iteration,
    }
    if status is not None:
        data["status"] = status
    return data


def tool_call_completed_data(
    *,
    tool_call_id: Identifier,
    turn_id: Identifier,
    name: str,
    kind: str,
    status: str,
    duration_ms: int | None = None,
    result_length: int | None = None,
    full_result_length: int | None = None,
    truncated: bool | None = None,
    error_code: str | None = None,
) -> ToolCallCompletedData:
    """Данные события завершения вызова тулза: результат — только длиной."""

    data: ToolCallCompletedData = {
        "tool_call_id": str(tool_call_id),
        "turn_id": str(turn_id),
        "name": name,
        "kind": kind,
        "status": status,
    }
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    if result_length is not None:
        data["result_length"] = result_length
    if full_result_length is not None:
        data["full_result_length"] = full_result_length
    if truncated is not None:
        data["truncated"] = truncated
    if error_code is not None:
        data["error_code"] = error_code
    return data


def tool_output_chunk_data(
    *,
    tool_call_id: Identifier,
    turn_id: Identifier,
    name: str,
    stream: str,
    chunk: str,
) -> ToolOutputChunkData:
    """Данные потокового чанка вывода команды после редакции секретов (v2, D7)."""

    return {
        "tool_call_id": str(tool_call_id),
        "turn_id": str(turn_id),
        "name": name,
        "stream": stream,
        "chunk": chunk,
    }


def approval_requested_data(
    *,
    approval_id: Identifier,
    kind: str,
    turn_id: Identifier,
    status: str,
    expires_at: str,
    tool_call_id: Identifier | None = None,
    tool_name: str | None = None,
) -> ApprovalRequestedData:
    """Данные события запроса подтверждения: аргументы вызова не попадают."""

    data: ApprovalRequestedData = {
        "approval_id": str(approval_id),
        "kind": kind,
        "turn_id": str(turn_id),
        "status": status,
        "expires_at": expires_at,
    }
    if tool_call_id is not None:
        data["tool_call_id"] = str(tool_call_id)
    if tool_name is not None:
        data["tool_name"] = tool_name
    return data


def approval_resolved_data(
    *,
    approval_id: Identifier,
    kind: str,
    turn_id: Identifier,
    status: str,
    tool_call_id: Identifier | None = None,
    tool_name: str | None = None,
    decided_at: str | None = None,
    decided_by: str | None = None,
    comment: str | None = None,
) -> ApprovalResolvedData:
    """Данные события решения: комментарий человека виден только в потоке."""

    data: ApprovalResolvedData = {
        "approval_id": str(approval_id),
        "kind": kind,
        "turn_id": str(turn_id),
        "status": status,
    }
    if tool_call_id is not None:
        data["tool_call_id"] = str(tool_call_id)
    if tool_name is not None:
        data["tool_name"] = tool_name
    if decided_at is not None:
        data["decided_at"] = decided_at
    if decided_by is not None:
        data["decided_by"] = decided_by
    if comment is not None:
        data["comment"] = comment
    return data


def question_asked_data(
    *,
    question_id: Identifier,
    turn_id: Identifier,
    task_id: Identifier,
    step_id: Identifier,
    question: str,
    status: str,
    expires_at: str,
    context: str | None = None,
) -> QuestionAskedData:
    """Данные события вопроса: текст вопроса нужен карточке, в журнал он не попадает."""

    data: QuestionAskedData = {
        "question_id": str(question_id),
        "turn_id": str(turn_id),
        "task_id": str(task_id),
        "step_id": str(step_id),
        "question": question,
        "status": status,
        "expires_at": expires_at,
    }
    if context is not None:
        data["context"] = context
    return data


def question_answered_data(
    *,
    question_id: Identifier,
    turn_id: Identifier,
    task_id: Identifier,
    step_id: Identifier,
    answer: str,
    status: str,
    answered_by: str | None = None,
    answered_at: str | None = None,
) -> QuestionAnsweredData:
    """Данные события ответа: ответ виден в потоке сессии, в журнале — только длина."""

    data: QuestionAnsweredData = {
        "question_id": str(question_id),
        "turn_id": str(turn_id),
        "task_id": str(task_id),
        "step_id": str(step_id),
        "answer": answer,
        "status": status,
    }
    if answered_by is not None:
        data["answered_by"] = answered_by
    if answered_at is not None:
        data["answered_at"] = answered_at
    return data


def surface_open_data(
    *,
    surface: str,
    path: str,
    params: dict[str, Any] | None = None,
) -> SurfaceOpenData:
    """Данные события открытия поверхности: адрес deep-link без секретов."""

    data: SurfaceOpenData = {"surface": surface, "path": path}
    if params is not None:
        data["params"] = params
    return data


def subagent_started_data(
    *,
    subagent_session_id: Identifier,
    tool_call_id: Identifier,
    turn_id: Identifier,
    name: str,
    status: str | None = None,
    iterations: int | None = None,
) -> SubagentStartedData:
    """Данные события запуска саб-агента: текст задания не попадает."""

    data: SubagentStartedData = {
        "subagent_session_id": str(subagent_session_id),
        "tool_call_id": str(tool_call_id),
        "turn_id": str(turn_id),
        "name": name,
    }
    if status is not None:
        data["status"] = status
    if iterations is not None:
        data["iterations"] = iterations
    return data


def subagent_completed_data(
    *,
    subagent_session_id: Identifier,
    tool_call_id: Identifier,
    turn_id: Identifier,
    name: str,
    status: str,
    iterations: int | None = None,
    result_length: int | None = None,
    duration_ms: int | None = None,
) -> SubagentCompletedData:
    """Данные события завершения саб-агента: ответ — только длиной."""

    data: SubagentCompletedData = {
        "subagent_session_id": str(subagent_session_id),
        "tool_call_id": str(tool_call_id),
        "turn_id": str(turn_id),
        "name": name,
        "status": status,
    }
    if iterations is not None:
        data["iterations"] = iterations
    if result_length is not None:
        data["result_length"] = result_length
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    return data


def turn_completed_data(
    *,
    tool_calls: int | None = None,
    iterations: int | None = None,
) -> TurnCompletedData:
    """Данные итога хода: число вызовов тулзов и итераций (D11)."""

    data: TurnCompletedData = {}
    if tool_calls is not None:
        data["tool_calls"] = tool_calls
    if iterations is not None:
        data["iterations"] = iterations
    return data


async def read_events(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    after_seq: int = 0,
    limit: int = 200,
) -> list[AgentStreamEvent]:
    """События потока сессии после курсора в порядке `seq`."""

    result = await session.execute(
        select(AgentStreamEvent)
        .where(
            AgentStreamEvent.session_id == session_id,
            AgentStreamEvent.seq > after_seq,
        )
        .order_by(AgentStreamEvent.seq)
        .limit(limit)
    )
    return list(result.scalars().all())


async def oldest_seq(session: AsyncSession, *, session_id: uuid.UUID) -> int | None:
    """Наименьший сохранённый `seq` сессии; None — событий нет."""

    result = await session.execute(
        select(func.min(AgentStreamEvent.seq)).where(AgentStreamEvent.session_id == session_id)
    )
    value = result.scalar_one()
    return int(value) if value is not None else None


async def collect_turn_text(session: AsyncSession, *, turn_id: uuid.UUID) -> str:
    """Текст, полученный ходом: конкатенация фрагментов потока."""

    result = await session.execute(
        select(AgentStreamEvent.data)
        .where(
            AgentStreamEvent.turn_id == turn_id,
            AgentStreamEvent.type == STREAM_DELTA,
        )
        .order_by(AgentStreamEvent.seq)
    )
    return "".join(str(data.get("text") or "") for data in result.scalars().all())


async def cursor_expired(
    session: AsyncSession, *, agent_session: AgentSession, cursor: int
) -> bool:
    """Курсор клиента устарел: события после него есть, но часть из них уже удалена (D2).

    Курсор `0` означает чтение с начала потока и не считается устаревшим: новый подписчик
    должен получить поток, даже если ранние события удалены по сроку хранения.
    """

    if cursor <= 0 or cursor >= agent_session.last_stream_seq:
        return False
    oldest = await oldest_seq(session, session_id=agent_session.id)
    # Если cursor == oldest - 1, следующее событие (oldest) всё ещё доступно: потери нет.
    return oldest is None or cursor < oldest - 1


async def purge_expired(
    session: AsyncSession,
    *,
    retention_hours: int | None = None,
    now: datetime | None = None,
) -> int:
    """Удаляет события потока старше срока хранения и возвращает их число.

    `agent_sessions.last_stream_seq` не уменьшается: по нему клиент узнаёт, что его курсор
    устарел. Сообщения сессии и итог хода не затрагиваются.
    """

    hours = (
        retention_hours
        if retention_hours is not None
        else get_settings().agent_stream_retention_hours
    )
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=hours)
    result = await session.execute(
        delete(AgentStreamEvent).where(AgentStreamEvent.created_at < cutoff)
    )
    if not isinstance(result, CursorResult):
        return 0
    return int(result.rowcount or 0)
