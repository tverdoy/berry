"""Вопросы роли и безмодельных узлов `question` человеку (v2, D5, D11).

Polling-цикл `wait_for_answer` и `worker/pool.py` удалены:
- в модельных ходах `ask_human` переводит ход в durable `waiting_human`, а `answer_question()`
  атомарно ставит `agent.resume_turn`;
- в безмодельных узлах `question` поля `step_id`, `session_id` и `turn_id` равны `None`,
  а `answer_question()` ставит `execution.tick`;
- при просроченном сроке `answer_question()` фиксирует `expired` в отдельной транзакции ДО 409.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    STREAM_QUESTION_ANSWERED,
    STREAM_QUESTION_ASKED,
    TURN_WAITING_HUMAN,
    AgentTurn,
)
from app.agent.stream import append_event, question_answered_data, question_asked_data
from app.agent.turns import enqueue_resume_turn
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.observability.metrics import record_office_question
from app.office.contracts import (
    ERROR_QUESTION_ALREADY_PENDING,
    NOTIFICATION_QUESTION_ASKED,
    QUESTION_ANSWERED,
    QUESTION_CANCELLED,
    QUESTION_EXPIRED,
    QUESTION_PENDING,
    QUESTION_STATUSES,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_FINAL_STATUSES,
)
from app.office.events import (
    QUESTION_ANSWERED as EVENT_QUESTION_ANSWERED,
)
from app.office.events import (
    QUESTION_ASKED as EVENT_QUESTION_ASKED,
)
from app.office.events import (
    QUESTION_CANCELLED as EVENT_QUESTION_CANCELLED,
)
from app.office.events import (
    QUESTION_EXPIRED as EVENT_QUESTION_EXPIRED,
)
from app.office.models import Question, Task, TaskStep
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.tasks import OfficeConflictError, OfficeValidationError, change_task_status
from app.office.workflow_signals import signal_advance

log = get_logger(__name__)

ERROR_INVALID_ARGUMENTS = "invalid_arguments"
MAX_QUESTIONS_LIMIT = 200


def question_expiry(*, now: datetime, timeout_seconds: int, deadline: datetime | None) -> datetime:
    expires = now + timedelta(seconds=timeout_seconds)
    if deadline is not None and deadline < expires:
        return deadline
    return expires


async def create_question(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    step: TaskStep | None = None,
    node_execution_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    turn_id: uuid.UUID | None = None,
    question: str,
    context: str | None = None,
    deadline: datetime | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> Question:
    """Создаёт вопрос человеку (модельный ход или безмодельный узел `question`)."""

    text = _question_text(question)
    settings = get_settings()
    timeout = (
        timeout_seconds if timeout_seconds is not None else settings.office_question_timeout_seconds
    )
    moment = now or datetime.now(UTC)
    expires_at = question_expiry(now=moment, timeout_seconds=timeout, deadline=deadline)

    if step is not None and await _pending_question_for_step(session, step_id=step.id) is not None:
        raise OfficeConflictError(
            "В шаге уже есть ожидающий вопрос",
            office_code=ERROR_QUESTION_ALREADY_PENDING,
        )
    if (
        node_execution_id is not None
        and await _pending_question_for_node(session, node_execution_id=node_execution_id)
        is not None
    ):
        raise OfficeConflictError(
            "В узле уже есть ожидающий вопрос",
            office_code=ERROR_QUESTION_ALREADY_PENDING,
        )

    record = Question(
        workspace_id=workspace_id,
        project_id=task.project_id,
        task_id=task.id,
        step_id=step.id if step is not None else None,
        node_execution_id=node_execution_id,
        session_id=session_id,
        turn_id=turn_id,
        question=text,
        context=context or None,
        status=QUESTION_PENDING,
        asked_at=moment,
        expires_at=expires_at,
    )
    session.add(record)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise OfficeConflictError(
            "Уже есть ожидающий вопрос",
            office_code=ERROR_QUESTION_ALREADY_PENDING,
        ) from exc

    await publish(
        session,
        event_type=EVENT_QUESTION_ASKED,
        payload={
            "entity_id": str(record.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "step_id": str(step.id) if step is not None else None,
            "node_execution_id": str(node_execution_id) if node_execution_id is not None else None,
            "session_id": str(session_id) if session_id is not None else None,
            "turn_id": str(turn_id) if turn_id is not None else None,
            "status": QUESTION_PENDING,
            "expires_at": expires_at.isoformat(),
        },
        idempotency_key=f"question:{record.id}:asked",
        workspace_id=workspace_id,
    )
    if session_id is not None and turn_id is not None:
        await append_event(
            session,
            session_id=session_id,
            turn_id=turn_id,
            type=STREAM_QUESTION_ASKED,
            data=dict(
                question_asked_data(
                    question_id=record.id,
                    turn_id=turn_id,
                    task_id=task.id,
                    step_id=step.id if step is not None else (node_execution_id or record.id),
                    question=text,
                    status=QUESTION_PENDING,
                    expires_at=expires_at.isoformat(),
                    context=context or None,
                )
            ),
        )
    await _notify_answerers(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        task_id=task.id,
        question_id=record.id,
    )
    if step is not None:
        await _wait_for_human_step(session, workspace_id=workspace_id, task=task, step=step)
    elif task.status not in TASK_FINAL_STATUSES and task.status != TASK_AWAITING_ACCEPTANCE:
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_BLOCKED_ON_HUMAN,
        )
    return record


async def answer_question(
    session: AsyncSession,
    *,
    question: Question,
    answer: str,
    answered_by: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Question:
    """Принимает ответ на ожидающий вопрос; при просрочке фиксирует `expired` ДО 409."""

    text = (answer or "").strip()
    if not text:
        raise OfficeValidationError(
            "Ответ не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    moment = now or datetime.now(UTC)
    if question.status == QUESTION_PENDING and moment >= question.expires_at:
        expired = await _expire_isolated(session, question=question)
        if expired:
            raise OfficeConflictError("Срок ожидания ответа на вопрос истёк")
        raise OfficeConflictError("По вопросу уже дан ответ")

    result = await session.execute(
        update(Question)
        .where(Question.id == question.id, Question.status == QUESTION_PENDING)
        .values(
            status=QUESTION_ANSWERED,
            answer=text,
            answered_by=answered_by,
            answered_at=moment,
        )
        .execution_options(synchronize_session=False)
    )
    if not (isinstance(result, CursorResult) and result.rowcount > 0):
        stored_existing = await _reload(session, question.id)
        if stored_existing.status == QUESTION_EXPIRED:
            raise OfficeConflictError("Срок ожидания ответа на вопрос истёк")
        raise OfficeConflictError("По вопросу уже дан ответ")
    stored = await _reload(session, question.id)

    wait_seconds = max(0.0, (moment - stored.asked_at).total_seconds())
    record_office_question(result=QUESTION_ANSWERED, wait_seconds=wait_seconds)

    await publish(
        session,
        event_type=EVENT_QUESTION_ANSWERED,
        payload={
            "entity_id": str(stored.id),
            "workspace_id": str(stored.workspace_id),
            "project_id": str(stored.project_id),
            "task_id": str(stored.task_id),
            "step_id": str(stored.step_id) if stored.step_id is not None else None,
            "node_execution_id": (
                str(stored.node_execution_id) if stored.node_execution_id is not None else None
            ),
            "session_id": str(stored.session_id) if stored.session_id is not None else None,
            "turn_id": str(stored.turn_id) if stored.turn_id is not None else None,
            "status": QUESTION_ANSWERED,
            "answered_by": str(answered_by) if answered_by is not None else None,
            "answer_length": len(text),
        },
        idempotency_key=f"question:{stored.id}:answered",
        workspace_id=stored.workspace_id,
    )
    if stored.session_id is not None and stored.turn_id is not None:
        await append_event(
            session,
            session_id=stored.session_id,
            turn_id=stored.turn_id,
            type=STREAM_QUESTION_ANSWERED,
            data=dict(
                question_answered_data(
                    question_id=stored.id,
                    turn_id=stored.turn_id,
                    task_id=stored.task_id,
                    step_id=stored.step_id or stored.node_execution_id or stored.id,
                    answer=text,
                    status=QUESTION_ANSWERED,
                    answered_by=str(answered_by) if answered_by is not None else None,
                    answered_at=moment.isoformat(),
                )
            ),
        )
        turn = await session.get(AgentTurn, stored.turn_id)
        if turn is not None and turn.status == TURN_WAITING_HUMAN:
            await enqueue_resume_turn(session, turn=turn)

    await signal_advance(session, task_id=stored.task_id)
    if stored.step_id is not None:
        await _resume_step(session, workspace_id=stored.workspace_id, step_id=stored.step_id)
    return stored


async def expire_question(session: AsyncSession, *, question: Question) -> Question:
    return await _close(
        session,
        question=question,
        status=QUESTION_EXPIRED,
        event_type=EVENT_QUESTION_EXPIRED,
    )


async def cancel_question(session: AsyncSession, *, question: Question) -> Question:
    return await _close(
        session,
        question=question,
        status=QUESTION_CANCELLED,
        event_type=EVENT_QUESTION_CANCELLED,
    )


async def cancel_pending_questions(session: AsyncSession, *, turn_id: uuid.UUID) -> int:
    result = await session.execute(
        select(Question).where(
            Question.turn_id == turn_id,
            Question.status == QUESTION_PENDING,
        )
    )
    questions = list(result.scalars().all())
    cancelled = 0
    for question in questions:
        stored = await cancel_question(session, question=question)
        if stored.status == QUESTION_CANCELLED:
            cancelled += 1
    return cancelled


async def cancel_node_questions(session: AsyncSession, *, node_execution_id: uuid.UUID) -> int:
    """Отменяет ожидающие вопросы конкретного `NodeExecution`."""

    result = await session.execute(
        select(Question).where(
            Question.node_execution_id == node_execution_id,
            Question.status == QUESTION_PENDING,
        )
    )
    questions = list(result.scalars().all())
    cancelled = 0
    for question in questions:
        stored = await cancel_question(session, question=question)
        if stored.status == QUESTION_CANCELLED:
            cancelled += 1
    return cancelled


async def list_project_questions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    status: str | None = None,
    limit: int = 50,
) -> list[Question]:
    if status is not None and status not in QUESTION_STATUSES:
        raise OfficeValidationError(
            f"Недопустимый статус вопроса: {status}",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    stmt = select(Question).where(
        Question.workspace_id == workspace_id,
        Question.project_id == project_id,
    )
    if status is not None:
        stmt = stmt.where(Question.status == status)
    stmt = stmt.order_by(Question.asked_at.desc(), Question.id.desc()).limit(
        max(1, min(limit, MAX_QUESTIONS_LIMIT))
    )
    return list((await session.execute(stmt)).scalars().all())


async def _expire_isolated(session: AsyncSession, *, question: Question) -> bool:
    factory = get_session_factory()
    async with factory() as exp_session:
        fresh = await exp_session.get(Question, question.id)
        if fresh is not None:
            stored = await expire_question(exp_session, question=fresh)
            if stored.status == QUESTION_EXPIRED and stored.turn_id is not None:
                turn = await exp_session.get(AgentTurn, stored.turn_id)
                if turn is not None and turn.status == TURN_WAITING_HUMAN:
                    await enqueue_resume_turn(exp_session, turn=turn)
            await exp_session.commit()
            await session.refresh(question)
            return stored.status == QUESTION_EXPIRED
    stored = await expire_question(session, question=question)
    if stored.status == QUESTION_EXPIRED:
        await session.commit()
        return True
    return False


def _question_text(question: Any) -> str:
    if not isinstance(question, str):
        raise OfficeValidationError(
            "Текст вопроса должен быть строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    text = question.strip()
    if not text:
        raise OfficeValidationError(
            "Текст вопроса не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return text


async def _resume_step(
    session: AsyncSession, *, workspace_id: uuid.UUID, step_id: uuid.UUID
) -> None:
    from app.office.steps import resume_step

    step = await session.get(TaskStep, step_id)
    if step is None:
        return
    await resume_step(session, workspace_id=workspace_id, step=step)


async def _wait_for_human_step(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, step: TaskStep
) -> None:
    from app.office.steps import STEP_REASON_QUESTION, wait_for_human

    await wait_for_human(session, workspace_id=workspace_id, step=step, reason=STEP_REASON_QUESTION)
    if task.status not in TASK_FINAL_STATUSES and task.status != TASK_AWAITING_ACCEPTANCE:
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_BLOCKED_ON_HUMAN,
        )


async def _pending_question_for_step(
    session: AsyncSession, *, step_id: uuid.UUID
) -> Question | None:
    stmt = (
        select(Question)
        .where(Question.step_id == step_id, Question.status == QUESTION_PENDING)
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def _pending_question_for_node(
    session: AsyncSession, *, node_execution_id: uuid.UUID
) -> Question | None:
    stmt = (
        select(Question)
        .where(
            Question.node_execution_id == node_execution_id,
            Question.status == QUESTION_PENDING,
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def _notify_answerers(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    question_id: uuid.UUID,
) -> None:
    if get_recipient_resolver() is None:
        log.warning(
            "office.notification_resolver_missing",
            kind=NOTIFICATION_QUESTION_ASKED,
            task_id=str(task_id),
            question_id=str(question_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_id,
        question_id=question_id,
    )


async def _close(
    session: AsyncSession,
    *,
    question: Question,
    status: str,
    event_type: str,
) -> Question:
    result = await session.execute(
        update(Question)
        .where(Question.id == question.id, Question.status == QUESTION_PENDING)
        .values(status=status)
        .execution_options(synchronize_session=False)
    )
    stored = await _reload(session, question.id)
    if not (isinstance(result, CursorResult) and result.rowcount > 0):
        return stored
    await publish(
        session,
        event_type=event_type,
        payload={
            "entity_id": str(stored.id),
            "workspace_id": str(stored.workspace_id),
            "project_id": str(stored.project_id),
            "task_id": str(stored.task_id),
            "step_id": str(stored.step_id) if stored.step_id is not None else None,
            "node_execution_id": (
                str(stored.node_execution_id) if stored.node_execution_id is not None else None
            ),
            "session_id": str(stored.session_id) if stored.session_id is not None else None,
            "turn_id": str(stored.turn_id) if stored.turn_id is not None else None,
            "status": status,
        },
        idempotency_key=f"question:{stored.id}:{status}",
        workspace_id=stored.workspace_id,
    )
    return stored


async def _reload(session: AsyncSession, question_id: uuid.UUID) -> Question:
    stored = await session.get(Question, question_id, populate_existing=True)
    if stored is None:
        raise NotFoundError("Вопрос не найден")
    return stored
