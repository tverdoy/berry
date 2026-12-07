"""Вопросы роли человеку: создание, ответ, ожидание в ходе, срок и отмена (D5, D11).

Вопрос — "поднятая рука": роль спрашивает человека и ждёт ответа внутри хода. Пока
ждём, ход опрашивает статус вопроса раз в `BERRY_OFFICE_QUESTION_POLL_SECONDS` и
проверяет отмену хода; истёкший срок — не ошибка тулза, а отказ хода с кодом
причины `question_timeout` (D5).

Срок вопроса — минимум из `BERRY_OFFICE_QUESTION_TIMEOUT_SECONDS` и дедлайна хода:
вопрос не живёт дольше хода, поэтому отказ с кодом `question_timeout` достижим всегда.
В шаге не может быть двух ожидающих вопросов: частичный уникальный индекс базы —
страховка от гонки, а проверка живёт в сервисе (D5).

Событие журнала и поток различаются по составу. В журнал уходят только
идентификаторы, статус, срок, кто ответил и длина ответа; текст вопроса, контекста и
ответа в журнал, метрики, логи и спаны не попадают (D11). В потоке сессии текст
вопроса и ответа есть: карточка вопроса в чате показывает его человеку, а ход
получает ответ.

Модуль импортирует `app.agent` (события потока, отмена хода) и `app.tools.contracts`
(коды ожидания человека) — слой офиса не зависит от `app.identity` и не вызывает
модели (D1).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import STREAM_QUESTION_ANSWERED, STREAM_QUESTION_ASKED
from app.agent.stream import append_event, question_answered_data, question_asked_data
from app.agent.turns import is_turn_cancelled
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
from app.tools.contracts import QuestionExpired, ToolCancelled
from app.worker.pool import WAIT_KIND_QUESTION, waiting_slot

log = get_logger(__name__)

# Код ошибки слоя тулзов: аргументы вызова не проходят проверку.
# Тот же код отдаёт `app/office/tools/base.py`; здесь он нужен сервису вопросов,
# который проверяет текст вопроса.
ERROR_INVALID_ARGUMENTS = "invalid_arguments"

# Верхняя граница выборки вопросов за один запрос.
MAX_QUESTIONS_LIMIT = 200


def question_expiry(*, now: datetime, timeout_seconds: int, deadline: datetime | None) -> datetime:
    """Срок ожидания ответа: минимум из настройки и дедлайна хода (D5).

    Дедлайн ограничивает срок: вопрос не живёт дольше хода, поэтому отказ хода с
    кодом `question_timeout` достижим всегда.
    """

    expires = now + timedelta(seconds=timeout_seconds)
    if deadline is not None and deadline < expires:
        return deadline
    return expires


async def create_question(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    step: TaskStep,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    question: str,
    context: str | None = None,
    deadline: datetime | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> Question:
    """Создаёт вопрос роли человеку и публикует события журнала и потока (D5).

    Вопрос получает статус `pending`, срок ожидания и ссылки на задачу, шаг, сессию
    и ход. Событие `question.asked` и событие потока `question_asked` публикуются
    в той же транзакции, что и запись вопроса: откат отменяет и состояние, и журнал.

    Ошибки (коды — из `app/office/contracts.py`, HTTP-код штатный):

    | Ситуация | Ошибка | Код |
    |---|---|---|
    | пустой текст вопроса | `OfficeValidationError` | `invalid_arguments` |
    | в шаге уже есть ожидающий вопрос | `OfficeConflictError` | `question_already_pending` |

    Участникам проекта с правом ответа уходит уведомление: без резолвера
    получателей вопрос создаётся, а в журнал уходит предупреждение — молча
    пропущенное уведомление выглядит как "никто не ждёт" (D10).
    """

    text = _question_text(question)
    settings = get_settings()
    timeout = (
        timeout_seconds if timeout_seconds is not None else settings.office_question_timeout_seconds
    )
    moment = now or datetime.now(UTC)
    expires_at = question_expiry(now=moment, timeout_seconds=timeout, deadline=deadline)

    if await _pending_question(session, step_id=step.id) is not None:
        raise OfficeConflictError(
            "В шаге уже есть ожидающий вопрос",
            office_code=ERROR_QUESTION_ALREADY_PENDING,
        )

    record = Question(
        workspace_id=workspace_id,
        project_id=task.project_id,
        task_id=task.id,
        step_id=step.id,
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
        # Страховка базы: частичный уникальный индекс не даёт второму ожидающему
        # вопросу в шаге появиться при гонке.
        raise OfficeConflictError(
            "В шаге уже есть ожидающий вопрос",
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
            "step_id": str(step.id),
            "session_id": str(session_id),
            "turn_id": str(turn_id),
            "status": QUESTION_PENDING,
            "expires_at": expires_at.isoformat(),
        },
        idempotency_key=f"question:{record.id}:asked",
        workspace_id=workspace_id,
    )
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
                step_id=step.id,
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
    await _wait_for_human(session, workspace_id=workspace_id, task=task, step=step)
    return record


async def answer_question(
    session: AsyncSession,
    *,
    question: Question,
    answer: str,
    answered_by: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Question:
    """Принимает ответ человека на ожидающий вопрос (D5).

    Переход атомарный: статус меняется условным `UPDATE` из `pending`, поэтому
    параллельный ответ не переписывает уже данный и получает конфликт (409).
    Ответ сохраняется с автором и временем; в журнал уходит только его длина (D11).
    """

    text = (answer or "").strip()
    if not text:
        raise OfficeValidationError(
            "Ответ не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    moment = now or datetime.now(UTC)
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
        raise OfficeConflictError("По вопросу уже дан ответ")
    stored = await _reload(session, question.id)

    await publish(
        session,
        event_type=EVENT_QUESTION_ANSWERED,
        payload={
            "entity_id": str(stored.id),
            "workspace_id": str(stored.workspace_id),
            "project_id": str(stored.project_id),
            "task_id": str(stored.task_id),
            "step_id": str(stored.step_id),
            "session_id": str(stored.session_id),
            "turn_id": str(stored.turn_id),
            "status": QUESTION_ANSWERED,
            "answered_by": str(answered_by) if answered_by is not None else None,
            "answer_length": len(text),
        },
        idempotency_key=f"question:{stored.id}:answered",
        workspace_id=stored.workspace_id,
    )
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
                step_id=stored.step_id,
                answer=text,
                status=QUESTION_ANSWERED,
                answered_by=str(answered_by) if answered_by is not None else None,
                answered_at=moment.isoformat(),
            )
        ),
    )
    await signal_advance(session, task_id=stored.task_id)
    await _resume_step(session, workspace_id=stored.workspace_id, step_id=stored.step_id)
    return stored


async def expire_question(
    session: AsyncSession,
    *,
    question: Question,
) -> Question:
    """Переводит вопрос в `expired`: срок ожидания истёк (D5).

    Переход атомарный: ответ, уже данный человеком, отменой не переписывается.
    """

    return await _close(
        session,
        question=question,
        status=QUESTION_EXPIRED,
        event_type=EVENT_QUESTION_EXPIRED,
    )


async def cancel_question(
    session: AsyncSession,
    *,
    question: Question,
) -> Question:
    """Переводит question в `cancelled`: ход завершился или отменён (D5).

    Переход атомарный: ответ, уже данный человеком, отменой не переписывается.
    """

    return await _close(
        session,
        question=question,
        status=QUESTION_CANCELLED,
        event_type=EVENT_QUESTION_CANCELLED,
    )


async def cancel_pending_questions(
    session: AsyncSession,
    *,
    turn_id: uuid.UUID,
) -> int:
    """Отменяет ожидающие вопросы хода: он завершился в любом исходе (D5, D17).

    Возвращает число отменённых вопросов: уже отвеченные и истёкшие не меняются.
    """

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


async def list_project_questions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    status: str | None = None,
    limit: int = 50,
) -> list[Question]:
    """Вопросы проекта: от свежих к старым, с фильтром по статусу и лимитом.

    Чужой workspace не раскрывается: выборка идёт по workspace и проекту.
    """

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


async def wait_for_answer(
    *,
    question_id: uuid.UUID,
    turn_id: uuid.UUID,
    workspace_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    poll_seconds: float | None = None,
) -> Question:
    """Ждёт ответа человека: опрос, срок ожидания и отмена хода (D5).

    Возвращает отвеченный вопрос. Истечение срока поднимает `QuestionExpired` — ход
    отказывает с кодом причины `question_timeout`; отмена хода — `ToolCancelled`.
    Оба поднимаются сервисом ожидания: исполнитель и рантайм сами переводят ход в
    отказ или отмену, поэтому тулз их не перехватывает (D5).

    Пока ход ждёт ответа, он не держит слот активного пула воркера: ход занимает слот
    пула ожидания и возвращается в активный пул после ответа (D8).
    """

    factory = session_factory or get_session_factory()
    settings = get_settings()
    interval = poll_seconds if poll_seconds is not None else settings.office_question_poll_seconds
    started = time.monotonic()
    question = await _load(factory, question_id, workspace_id=workspace_id)
    async with waiting_slot(turn_id=turn_id, kind=WAIT_KIND_QUESTION):
        while True:
            if question.status == QUESTION_ANSWERED:
                record_office_question(
                    result=QUESTION_ANSWERED, wait_seconds=time.monotonic() - started
                )
                return question
            if question.status == QUESTION_EXPIRED:
                record_office_question(
                    result=QUESTION_EXPIRED, wait_seconds=time.monotonic() - started
                )
                raise QuestionExpired("Срок ожидания ответа на вопрос истёк")
            if question.status == QUESTION_CANCELLED:
                record_office_question(
                    result=QUESTION_CANCELLED, wait_seconds=time.monotonic() - started
                )
                raise ToolCancelled("Вопрос отменён")
            now = datetime.now(UTC)
            if now >= question.expires_at:
                expired = await _expire_in_own_transaction(factory, question_id=question_id)
                if not expired:
                    # Ответ или отмена пришли раньше истечения срока: возвращаем их, а не отказ.
                    current = await _load(factory, question_id, workspace_id=workspace_id)
                    if current.status == QUESTION_ANSWERED:
                        record_office_question(
                            result=QUESTION_ANSWERED, wait_seconds=time.monotonic() - started
                        )
                        return current
                    if current.status == QUESTION_CANCELLED:
                        record_office_question(
                            result=QUESTION_CANCELLED, wait_seconds=time.monotonic() - started
                        )
                        raise ToolCancelled("Вопрос отменён")
                record_office_question(
                    result=QUESTION_EXPIRED, wait_seconds=time.monotonic() - started
                )
                raise QuestionExpired("Срок ожидания ответа на вопрос истёк")
            if await _turn_cancelled(factory, turn_id):
                await _cancel_in_own_transaction(factory, question_id=question_id)
                record_office_question(
                    result=QUESTION_CANCELLED, wait_seconds=time.monotonic() - started
                )
                raise ToolCancelled("Ход отменён во время ожидания ответа")
            await asyncio.sleep(interval)
            question = await _load(factory, question_id, workspace_id=workspace_id)


def _question_text(question: Any) -> str:
    """Текст вопроса: непустой. Пустой вопрос — `invalid_arguments`."""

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
    """Возвращает шаг вопроса в работу: `waiting_human` -> `running` (D5).

    Шаг, который не ждёт человека, не меняется. Локальный импорт шагов: модуль шагов
    импортирует задачи, а вопросы уже зависят от них — прямой импорт вверху создал бы
    цикл при подключении ожидания человека к шагу.
    """

    from app.office.steps import resume_step

    step = await session.get(TaskStep, step_id)
    if step is None:
        return
    await resume_step(session, workspace_id=workspace_id, step=step)


async def _wait_for_human(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, step: TaskStep
) -> None:
    """Шаг ждёт человека: `waiting_human`, задача — `blocked_on_human` (D5).

    Локальный импорт шагов: модуль шагов импортирует задачи, а вопросы уже зависят от
    них — прямой импорт вверху создал бы цикл.
    """

    from app.office.steps import STEP_REASON_QUESTION, wait_for_human

    await wait_for_human(session, workspace_id=workspace_id, step=step, reason=STEP_REASON_QUESTION)
    if task.status not in TASK_FINAL_STATUSES and task.status != TASK_AWAITING_ACCEPTANCE:
        # Задача, уже ждущая приёмки, вопросом не переписывается: приёмку решает человек,
        # и ответ на вопрос не должен снять её ожидание (D5).
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_BLOCKED_ON_HUMAN,
        )


async def _pending_question(session: AsyncSession, *, step_id: uuid.UUID) -> Question | None:
    """Ожидающий вопрос шага: он один (D5)."""

    stmt = (
        select(Question)
        .where(
            Question.step_id == step_id,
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
    """Создаёт уведомление участникам с правом ответа (D10).

    Без зарегистрированного резолвера получателей уведомление не создаётся, а
    вопрос остаётся: переход задачи не откатывается из-за отсутствия резолвера.
    """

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
    """Закрывает вопрос условным переходом и публикует событие журнала (D5).

    Переход атомарный: если ответ уже дан, статус не меняется и событие не
    публикуется.
    """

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
            "step_id": str(stored.step_id),
            "session_id": str(stored.session_id),
            "turn_id": str(stored.turn_id),
            "status": status,
        },
        idempotency_key=f"question:{stored.id}:{status}",
        workspace_id=stored.workspace_id,
    )
    return stored


async def _reload(session: AsyncSession, question_id: uuid.UUID) -> Question:
    """Читает вопрос заново: статус мог изменить другой участник."""

    stored = await session.get(Question, question_id, populate_existing=True)
    if stored is None:
        raise NotFoundError("Вопрос не найден")
    return stored


async def _load(
    factory: async_sessionmaker[AsyncSession],
    question_id: uuid.UUID,
    *,
    workspace_id: uuid.UUID,
) -> Question:
    """Читает вопрос заново: ответ мог прийти в другой сессии."""

    async with factory() as session:
        question = await session.get(Question, question_id)
        if question is None or question.workspace_id != workspace_id:
            raise NotFoundError("Вопрос не найден")
        return question


async def _turn_cancelled(factory: async_sessionmaker[AsyncSession], turn_id: uuid.UUID) -> bool:
    async with factory() as session:
        return await is_turn_cancelled(session, turn_id)


async def _expire_in_own_transaction(
    factory: async_sessionmaker[AsyncSession],
    *,
    question_id: uuid.UUID,
) -> bool:
    """Переводит вопрос в `expired` в отдельной транзакции.

    Возврат — признак выполненного перехода: `False` означает, что ответ принят
    раньше и переписывать его нельзя.
    """

    async with factory() as session:
        question = await session.get(Question, question_id)
        if question is None:
            return False
        stored = await expire_question(session, question=question)
        await session.commit()
        return stored.status == QUESTION_EXPIRED


async def _cancel_in_own_transaction(
    factory: async_sessionmaker[AsyncSession],
    *,
    question_id: uuid.UUID,
) -> bool:
    """Переводит вопрос в `cancelled` в отдельной транзакции.

    Возврат — признак выполненного перехода: `False` означает, что ответ принят
    раньше и переписывать его нельзя.
    """

    async with factory() as session:
        question = await session.get(Question, question_id)
        if question is None:
            return False
        stored = await cancel_question(session, question=question)
        await session.commit()
        return stored.status == QUESTION_CANCELLED
