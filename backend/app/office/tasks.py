"""Задачи офиса: карточка, статусы, комментарии, таймлайн и отмена (D3, D11).

Слой офиса не импортирует `app.agent` и `app.identity`: права проверяет policy-слой,
а субъект действия берётся из контекста выполнения (D1). Подтверждения задачи
читаются и отменяются сервисом `app.office.approvals`: он владеет моделью
`Approval` и переходами статуса, поэтому отмена задачи идёт тем же атомарным
переходом, что и решение человека (D6).

Тексты названия, описания и комментариев в события, метрики, логи и спаны не попадают:
в журнал уходят только идентификаторы, статусы, роли и длины (D11).

Доменный код ошибки офиса доступен слою тулзов через атрибут `office_code` исключения
(см. `OfficeError`): модель получает причину по коду (`task_busy`,
`step_limit_reached`), а не по тексту сообщения. HTTP-код ошибки при этом остаётся
штатным (400, 409), поэтому обработчики API не меняются.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.observability.metrics import record_office_task
from app.office.approvals import cancel_task_approvals, list_task_approvals
from app.office.contracts import (
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
    QUESTION_CANCELLED,
    QUESTION_PENDING,
    STEP_ACTIVE_STATUSES,
    STEP_SOURCE_AGENT,
    TASK_BLOCKED,
    TASK_CANCELLED,
    TASK_DONE,
    TASK_FINAL_STATUSES,
    TASK_STATUSES,
)
from app.office.events import (
    QUESTION_CANCELLED as EVENT_QUESTION_CANCELLED,
)
from app.office.events import (
    TASK_CANCELLED as EVENT_TASK_CANCELLED,
)
from app.office.events import (
    TASK_COMMENT_ADDED as EVENT_TASK_COMMENT_ADDED,
)
from app.office.events import (
    TASK_CREATED as EVENT_TASK_CREATED,
)
from app.office.events import (
    TASK_STATUS_CHANGED as EVENT_TASK_STATUS_CHANGED,
)
from app.office.models import Approval, Artifact, Question, Task, TaskComment, TaskStep
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.workflow_signals import signal_cancel, task_run

log = get_logger(__name__)

# Длина названия задачи ограничена колонкой в базе.
MAX_TITLE_LENGTH = 500

# Значения метрики задач: создание, завершение, отмена и блокировка (D11).
TASK_RESULT_CREATED = "created"
TASK_RESULT_DONE = "done"
TASK_RESULT_CANCELLED = "cancelled"
TASK_RESULT_BLOCKED = "blocked"

# Метрика считается по статусам, из которых видно судьбу задачи.
_TASK_RESULT_BY_STATUS: dict[str, str] = {
    TASK_DONE: TASK_RESULT_DONE,
    TASK_CANCELLED: TASK_RESULT_CANCELLED,
    TASK_BLOCKED: TASK_RESULT_BLOCKED,
}

# Статус задачи -> вид уведомления о переходе (D10): блокировка и завершение.
_TASK_STATUS_NOTIFICATION_KINDS: dict[str, str] = {
    TASK_BLOCKED: NOTIFICATION_TASK_BLOCKED,
    TASK_DONE: NOTIFICATION_TASK_DONE,
}

# Виды записей таймлайна карточки задачи.
TIMELINE_STEP = "step"
TIMELINE_HANDOFF = "handoff"
TIMELINE_QUESTION = "question"
TIMELINE_APPROVAL = "approval"
TIMELINE_ARTIFACT = "artifact"
TIMELINE_COMMENT = "comment"


class OfficeError(AppError):
    """Ошибка слоя офиса с доменным кодом (D11).

    Слой тулзов отдаёт модели `office_code`: по коду (`task_busy`,
    `step_limit_reached`) модель понимает причину, не разбирая текст сообщения.
    HTTP-код при этом остаётся штатным (400, 409), поэтому API не меняется.
    """

    office_code: str = ""


class OfficeConflictError(ConflictError, OfficeError):
    """Конфликт состояния офиса: 409 и доменный код офиса."""

    def __init__(
        self,
        message: str,
        *,
        office_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.office_code = office_code


class OfficeValidationError(ValidationError, OfficeError):
    """Некорректные данные офиса: 400 и доменный код офиса."""

    def __init__(
        self,
        message: str,
        *,
        office_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.office_code = office_code


def office_code_of(error: BaseException) -> str | None:
    """Доменный код ошибки офиса; None, если ошибка не из слоя офиса."""

    if isinstance(error, OfficeError):
        return error.office_code or None
    return None


# Шов отмены хода активного шага. Тип объявлен здесь, чтобы шаги и задачи не
# импортировали друг друга циклически: `app.office.steps` импортирует этот модуль, а
# отмена шага вызывает шаги локальным импортом внутри функции. По умолчанию ход
# отменяет `app.office.cancel`; шов подменяет эту отмену.
TurnCanceller = Callable[[AsyncSession, TaskStep], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TaskSummary:
    """Краткая карточка задачи для списка доски."""

    id: uuid.UUID
    title: str
    status: str
    current_role: str | None
    active_step: TaskStep | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class HandoffEntry:
    """Передача задачи между ролями: отправитель, получатель и время."""

    from_step_id: uuid.UUID | None
    from_role: str
    to_step_id: uuid.UUID
    to_role: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    """Запись таймлайна задачи: вид записи, идентификатор и время появления."""

    kind: str
    id: uuid.UUID
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TaskCard:
    """Карточка задачи: сама задача и её таймлайн.

    Списки идут в порядке появления, `timeline` объединяет их в одну ленту (D3).
    """

    task: Task
    steps: list[TaskStep]
    handoffs: list[HandoffEntry]
    questions: list[Question]
    approvals: list[Approval]
    artifacts: list[Artifact]
    comments: list[TaskComment]
    timeline: list[TimelineEntry]


async def create_task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    title: str,
    description: str = "",
    created_by: uuid.UUID | None = None,
) -> Task:
    """Создаёт задачу проекта со статусом `new` и публикует `task.created`.

    Название обязательно: пустое название — 400, задача не создаётся. В событие
    попадает длина названия, но не само название и не описание (D11).
    """

    clean_title = _validate_title(title)
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=clean_title,
        description=description or "",
        created_by=created_by,
    )
    session.add(task)
    await session.flush()
    await publish(
        session,
        event_type=EVENT_TASK_CREATED,
        payload={
            "entity_id": str(task.id),
            "workspace_id": str(workspace_id),
            "project_id": str(project_id),
            "status": task.status,
            "created_by": str(created_by) if created_by is not None else None,
            "title_length": len(clean_title),
        },
        idempotency_key=f"task:{task.id}:created",
        workspace_id=workspace_id,
    )
    record_office_task(result=TASK_RESULT_CREATED)
    return task


async def change_task_status(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    new_status: str,
    current_role: str | None = None,
) -> Task:
    """Переводит задачу в новый статус и публикует `task.status_changed`.

    Переход из итогового статуса (`done`, `cancelled`) запрещён: 409 (D3).
    `current_role` задаёт роль, которая ведёт задачу; None — роль не меняется.
    Статус, совпадающий с текущим, и роль без смены переходом не считаются:
    событие не публикуется.

    Переход в `blocked` и `done` создаёт уведомление участникам проекта с правом
    `task.write` — в той же транзакции, что и смена статуса (D10, D13). Переход
    без смены статуса уведомлений не создаёт: дублей не бывает.
    """

    if new_status not in TASK_STATUSES:
        raise OfficeValidationError(f"Неизвестный статус задачи: {new_status}")
    locked = (
        await session.execute(select(Task).where(Task.id == task.id).with_for_update())
    ).scalar_one_or_none()
    target = locked if locked is not None else task
    if target.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(f"Задача в итоговом статусе {target.status}: переход запрещён")

    previous_status = target.status
    role_changed = current_role is not None and current_role != target.current_role
    if current_role is not None:
        target.current_role = current_role
    if previous_status == new_status and not role_changed:
        return target

    status_changed = previous_status != new_status
    target.status = new_status
    await session.flush()
    await publish(
        session,
        event_type=EVENT_TASK_STATUS_CHANGED,
        payload={
            "entity_id": str(target.id),
            "workspace_id": str(workspace_id),
            "project_id": str(target.project_id),
            "previous_status": previous_status,
            "status": new_status,
            "current_role": target.current_role,
        },
        idempotency_key=f"task:{target.id}:status:{uuid.uuid4()}",
        workspace_id=workspace_id,
    )
    result = _TASK_RESULT_BY_STATUS.get(new_status)
    if result is not None:
        record_office_task(result=result)
    if status_changed:
        await _notify_task_transition(
            session, workspace_id=workspace_id, task=target, new_status=new_status
        )
    return target


async def add_comment(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    content: str,
    author_id: uuid.UUID | None = None,
) -> TaskComment:
    """Добавляет комментарий к задаче и публикует `task.comment_added`.

    Комментарий хранится с автором и временем; в событие попадает длина текста,
    но не сам текст (D11).
    """

    text = content.strip()
    if not text:
        raise OfficeValidationError("Комментарий не может быть пустым")
    comment = TaskComment(task_id=task.id, author_id=author_id, content=text)
    session.add(comment)
    await session.flush()
    await publish(
        session,
        event_type=EVENT_TASK_COMMENT_ADDED,
        payload={
            "entity_id": str(comment.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "author_id": str(author_id) if author_id is not None else None,
            "content_length": len(text),
        },
        idempotency_key=f"task_comment:{comment.id}:added",
        workspace_id=workspace_id,
    )
    return comment


async def get_task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> Task:
    """Задача workspace; чужая задача не раскрывается (404)."""

    result = await session.execute(
        select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


async def list_project_tasks(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> list[TaskSummary]:
    """Задачи проекта для доски: от свежих к старым."""

    result = await session.execute(
        select(Task)
        .where(Task.workspace_id == workspace_id, Task.project_id == project_id)
        .order_by(Task.updated_at.desc(), Task.created_at.desc())
    )
    tasks = list(result.scalars().all())
    if not tasks:
        return []
    active = await _active_steps(session, task_ids=[task.id for task in tasks])
    return [
        TaskSummary(
            id=task.id,
            title=task.title,
            status=task.status,
            current_role=task.current_role,
            active_step=active.get(task.id),
            updated_at=task.updated_at,
        )
        for task in tasks
    ]


async def get_task_card(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskCard:
    """Карточка задачи с таймлайном.

    В карточке задача, её шаги с ролями и статусами, handoff, вопросы, подтверждения,
    артефакты и комментарии — в порядке появления (D3).
    """

    task = await get_task(session, workspace_id=workspace_id, task_id=task_id)
    steps = await _task_steps(session, task_id=task.id)
    questions = await _task_questions(session, task_id=task.id)
    approvals = await _task_approvals(session, task=task, steps=steps)
    artifacts = await _task_artifacts(session, task_id=task.id)
    comments = await _task_comments(session, task_id=task.id)
    handoffs = _handoffs(steps)
    return TaskCard(
        task=task,
        steps=steps,
        handoffs=handoffs,
        questions=questions,
        approvals=approvals,
        artifacts=artifacts,
        comments=comments,
        timeline=_timeline(
            steps=steps,
            handoffs=handoffs,
            questions=questions,
            approvals=approvals,
            artifacts=artifacts,
            comments=comments,
        ),
    )


async def cancel_task(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    cancelled_by: uuid.UUID | None = None,
    turn_canceller: TurnCanceller | None = None,
) -> Task:
    """Отменяет задачу: активный шаг, ожидающие вопросы и подтверждения — `cancelled`.

    Задача переходит в `cancelled`, публикуются `task.status_changed` и
    `task.cancelled`. Повторная отмена и отмена завершённой задачи — 409 (D3).

    Ход активного шага получает запрос отмены, его ожидающие вопросы и подтверждения
    переходят в `cancelled`, песочницу хода останавливает воркер, когда отменённый ход
    завершается (D3, D5). `turn_canceller` — шов, которым вызывающий подменяет отмену
    хода.
    """

    locked = (
        await session.execute(select(Task).where(Task.id == task.id).with_for_update())
    ).scalar_one_or_none()
    target = locked if locked is not None else task
    if target.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(f"Задача в итоговом статусе {target.status}: отмена запрещена")

    # Задача в `blocked` (после упавшего прогона) МОЖЕТ быть отменена человеком (v2, D3);
    # сигнал отмены прогона ставится только если у задачи есть активный (незавершённый) прогон.
    run = await task_run(session, task_id=target.id)

    from app.office.steps import cancel_step

    now = datetime.now(UTC)
    steps = await _legacy_task_steps(session, task_id=target.id)
    for step in steps:
        if step.status in STEP_ACTIVE_STATUSES:
            await cancel_step(
                session,
                workspace_id=workspace_id,
                step=step,
                turn_canceller=turn_canceller,
                now=now,
            )
    await _cancel_questions(session, workspace_id=workspace_id, task=target)
    await _cancel_approvals(session, workspace_id=workspace_id, task=target, steps=steps)

    previous_status = target.status
    target.status = TASK_CANCELLED
    await session.flush()
    await publish(
        session,
        event_type=EVENT_TASK_STATUS_CHANGED,
        payload={
            "entity_id": str(target.id),
            "workspace_id": str(workspace_id),
            "project_id": str(target.project_id),
            "previous_status": previous_status,
            "status": TASK_CANCELLED,
            "current_role": target.current_role,
        },
        idempotency_key=f"task:{target.id}:status:{uuid.uuid4()}",
        workspace_id=workspace_id,
    )
    await publish(
        session,
        event_type=EVENT_TASK_CANCELLED,
        payload={
            "entity_id": str(target.id),
            "workspace_id": str(workspace_id),
            "project_id": str(target.project_id),
            "previous_status": previous_status,
            "status": TASK_CANCELLED,
            "cancelled_by": str(cancelled_by) if cancelled_by is not None else None,
        },
        idempotency_key=f"task:{target.id}:cancelled",
        workspace_id=workspace_id,
    )
    record_office_task(result=TASK_RESULT_CANCELLED)
    if run is not None and not run.finished:
        await signal_cancel(session, task_id=target.id, run_id=run.id)
    return target


def _validate_title(title: str) -> str:
    """Название задачи: непустое и не длиннее колонки в базе."""

    cleaned = title.strip()
    if not cleaned:
        raise OfficeValidationError("Название задачи не может быть пустым")
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise OfficeValidationError(f"Название задачи длиннее {MAX_TITLE_LENGTH} символов")
    return cleaned


async def _notify_task_transition(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, new_status: str
) -> None:
    """Создаёт уведомление о блокировке или завершении задачи (D10, D13).

    Получатели — участники проекта с правом `task.write`; их выбирает резолвер,
    зарегистрированный в точках композиции (`app/main.py`, вход воркера). Без
    резолвера получателей определить нельзя: переход задачи не откатывается, в журнал
    уходит предупреждение — молча пропущенное уведомление выглядит как «никто не ждёт».
    """

    kind = _TASK_STATUS_NOTIFICATION_KINDS.get(new_status)
    if kind is None:
        return
    if get_recipient_resolver() is None:
        log.warning(
            "office.notification_resolver_missing",
            kind=kind,
            task_id=str(task.id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        kind=kind,
        task_id=task.id,
    )


async def _legacy_task_steps(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskStep]:
    """Legacy-шаги задачи из таблицы `task_steps` (для совместимости и отмены)."""

    result = await session.execute(
        select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.seq)
    )
    return list(result.scalars().all())


async def _task_steps(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskStep]:
    """Шаги задачи: проекция v2 `node_executions` с fallback на legacy `task_steps`."""

    rows = (
        (
            await session.execute(
                text(
                    "SELECT id, task_id, role_key, node_type, status, source, from_role, "
                    "session_id, turn_id, input_payload, error_code, started_at, finished_at, "
                    "created_at "
                    "FROM node_executions "
                    "WHERE task_id = :task_id "
                    "ORDER BY created_at ASC, id ASC"
                ),
                {"task_id": task_id},
            )
        )
        .mappings()
        .all()
    )
    if rows:
        return [
            TaskStep(
                id=row["id"],
                task_id=row["task_id"],
                seq=idx,
                role_key=row["role_key"] or row["node_type"],
                status=row["status"],
                source=row["source"] or STEP_SOURCE_AGENT,
                from_role=row["from_role"],
                session_id=row["session_id"],
                turn_id=row["turn_id"],
                input_payload=dict(row["input_payload"] or {}),
                error_code=row["error_code"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
                created_at=row["created_at"],
            )
            for idx, row in enumerate(rows, start=1)
        ]
    return await _legacy_task_steps(session, task_id=task_id)


async def _active_steps(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, TaskStep]:
    """Активные шаги задач: сначала `node_executions` v2, затем fallback на `task_steps`."""

    if not task_ids:
        return {}
    ids_list = list(task_ids)
    stmt = text(
        "SELECT id, task_id, role_key, node_type, status, source, from_role, "
        "session_id, turn_id, input_payload, error_code, started_at, finished_at, created_at "
        "FROM node_executions "
        "WHERE task_id IN :task_ids AND status IN :statuses "
        "ORDER BY created_at DESC, id DESC"
    ).bindparams(
        bindparam("task_ids", expanding=True),
        bindparam("statuses", expanding=True),
    )
    rows = (
        (
            await session.execute(
                stmt,
                {"task_ids": ids_list, "statuses": list(STEP_ACTIVE_STATUSES)},
            )
        )
        .mappings()
        .all()
    )
    active: dict[uuid.UUID, TaskStep] = {}
    for row in rows:
        t_id = row["task_id"]
        if t_id not in active:
            active[t_id] = TaskStep(
                id=row["id"],
                task_id=t_id,
                seq=1,
                role_key=row["role_key"] or row["node_type"],
                status=row["status"],
                source=row["source"] or STEP_SOURCE_AGENT,
                from_role=row["from_role"],
                session_id=row["session_id"],
                turn_id=row["turn_id"],
                input_payload=dict(row["input_payload"] or {}),
                error_code=row["error_code"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
                created_at=row["created_at"],
            )
    missing = [t_id for t_id in ids_list if t_id not in active]
    if missing:
        result = await session.execute(
            select(TaskStep).where(
                TaskStep.task_id.in_(missing),
                TaskStep.status.in_(list(STEP_ACTIVE_STATUSES)),
            )
        )
        for step in result.scalars().all():
            active.setdefault(step.task_id, step)
    return active


async def _task_questions(session: AsyncSession, *, task_id: uuid.UUID) -> list[Question]:
    """Вопросы задачи в порядке появления."""

    result = await session.execute(
        select(Question).where(Question.task_id == task_id).order_by(Question.asked_at)
    )
    return list(result.scalars().all())


async def _task_approvals(
    session: AsyncSession, *, task: Task, steps: Sequence[TaskStep]
) -> list[Approval]:
    """Подтверждения задачи: по самой задаче и по её шагам (D6).

    Выборку даёт сервис подтверждений: он владеет моделью `Approval` и порядком
    появления запросов.
    """

    return await list_task_approvals(session, task_id=task.id, step_ids=[step.id for step in steps])


async def _task_artifacts(session: AsyncSession, *, task_id: uuid.UUID) -> list[Artifact]:
    """Артефакты задачи в порядке появления."""

    result = await session.execute(
        select(Artifact).where(Artifact.task_id == task_id).order_by(Artifact.created_at)
    )
    return list(result.scalars().all())


async def _task_comments(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskComment]:
    """Комментарии задачи в порядке появления."""

    result = await session.execute(
        select(TaskComment).where(TaskComment.task_id == task_id).order_by(TaskComment.created_at)
    )
    return list(result.scalars().all())


async def _cancel_questions(session: AsyncSession, *, workspace_id: uuid.UUID, task: Task) -> int:
    """Ожидающие вопросы задачи переходят в `cancelled` (D3)."""

    result = await session.execute(
        select(Question).where(
            Question.task_id == task.id,
            Question.status == QUESTION_PENDING,
        )
    )
    questions = list(result.scalars().all())
    for question in questions:
        question.status = QUESTION_CANCELLED
        await session.flush()
        await publish(
            session,
            event_type=EVENT_QUESTION_CANCELLED,
            payload={
                "entity_id": str(question.id),
                "workspace_id": str(workspace_id),
                "project_id": str(task.project_id),
                "task_id": str(task.id),
                "step_id": str(question.step_id) if question.step_id is not None else None,
                "node_execution_id": (
                    str(question.node_execution_id)
                    if question.node_execution_id is not None
                    else None
                ),
                "session_id": (
                    str(question.session_id) if question.session_id is not None else None
                ),
                "turn_id": str(question.turn_id) if question.turn_id is not None else None,
                "status": QUESTION_CANCELLED,
            },
            idempotency_key=f"question:{question.id}:cancelled",
            workspace_id=workspace_id,
        )
    return len(questions)


async def _cancel_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    steps: Sequence[TaskStep],
) -> int:
    """Ожидающие подтверждения задачи переходят в `cancelled` (D3, D6).

    Отмену выполняет сервис подтверждений: переход атомарный, уже принятое
    решение человека не переписывается, а в журнал уходит событие отмены.
    """

    return await cancel_task_approvals(
        session,
        workspace_id=workspace_id,
        task_id=task.id,
        step_ids=[step.id for step in steps],
    )


def _handoffs(steps: Sequence[TaskStep]) -> list[HandoffEntry]:
    """Передачи между ролями: шаг с источником `agent` и ролью отправителя (D3).

    Отдельной таблицы handoff нет: передача восстанавливается по шагам — шаг с
    `from_role` принят от роли, а отправителем считается предыдущий шаг этой роли.
    """

    latest_by_role: dict[str, TaskStep] = {}
    entries: list[HandoffEntry] = []
    for step in steps:
        if step.source == STEP_SOURCE_AGENT and step.from_role:
            source = latest_by_role.get(step.from_role)
            entries.append(
                HandoffEntry(
                    from_step_id=source.id if source is not None else None,
                    from_role=step.from_role,
                    to_step_id=step.id,
                    to_role=step.role_key,
                    created_at=step.created_at,
                )
            )
        latest_by_role[step.role_key] = step
    return entries


def _timeline(
    *,
    steps: Sequence[TaskStep],
    handoffs: Sequence[HandoffEntry],
    questions: Sequence[Question],
    approvals: Sequence[Approval],
    artifacts: Sequence[Artifact],
    comments: Sequence[TaskComment],
) -> list[TimelineEntry]:
    """Лента карточки: все записи в порядке появления."""

    entries: list[TimelineEntry] = []
    entries.extend(
        TimelineEntry(kind=TIMELINE_STEP, id=step.id, created_at=step.created_at) for step in steps
    )
    entries.extend(
        TimelineEntry(kind=TIMELINE_HANDOFF, id=entry.to_step_id, created_at=entry.created_at)
        for entry in handoffs
    )
    entries.extend(
        TimelineEntry(kind=TIMELINE_QUESTION, id=question.id, created_at=question.asked_at)
        for question in questions
    )
    entries.extend(
        TimelineEntry(kind=TIMELINE_APPROVAL, id=approval.id, created_at=approval.requested_at)
        for approval in approvals
    )
    entries.extend(
        TimelineEntry(kind=TIMELINE_ARTIFACT, id=artifact.id, created_at=artifact.created_at)
        for artifact in artifacts
    )
    entries.extend(
        TimelineEntry(kind=TIMELINE_COMMENT, id=comment.id, created_at=comment.created_at)
        for comment in comments
    )
    entries.sort(key=lambda entry: (entry.created_at, entry.kind, str(entry.id)))
    return entries
