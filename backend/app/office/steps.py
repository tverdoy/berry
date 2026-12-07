"""Шаги задачи: создание, запуск человеком, завершение по итогу хода и отмена (D3, D11).

Шаг — заготовка node attempt Phase 5: порядковый номер, роль, сессия и ход, входной
payload, код ошибки и времена. Отдельной таблицы handoff нет: вход следующего шага —
`input_payload` и `from_role` (D3).

У задачи не больше одного активного шага: проверка живёт в сервисе, частичный
уникальный индекс базы — страховка от гонки, а не единственный барьер.

Шаги импортируют `app.office.tasks`: статус задачи, ошибки офиса и шов отмены хода
живут там. Обратной зависимости нет — `tasks.cancel_task` вызывает шаги локальным
импортом внутри функции, чтобы модули не импортировали друг друга циклически.

Отмена шага просит отменить ход шага: по умолчанию это делает `app.office.cancel`,
`turn_canceller` — шов, которым вызывающий подменяет отмену хода. Песочницу хода
останавливает воркер, когда отменённый ход завершается (D1, D5).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.observability.metrics import record_office_step
from app.office.cancel import cancel_step_turn
from app.office.contracts import (
    ERROR_NO_HANDOFF,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_TASK_BUSY,
    STEP_ACTIVE_STATUSES,
    STEP_CANCELLED,
    STEP_FAILED,
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_SOURCE_AGENT,
    STEP_SOURCE_HUMAN,
    STEP_SOURCES,
    STEP_STATUSES,
    STEP_SUCCEEDED,
    STEP_WAITING_HUMAN,
    TASK_BLOCKED,
    TASK_BLOCKED_ON_HUMAN,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.events import (
    TASK_STEP_FINISHED as EVENT_TASK_STEP_FINISHED,
)
from app.office.events import (
    TASK_STEP_RESUMED as EVENT_TASK_STEP_RESUMED,
)
from app.office.events import (
    TASK_STEP_STARTED as EVENT_TASK_STEP_STARTED,
)
from app.office.events import (
    TASK_STEP_STATUS_CHANGED as EVENT_TASK_STEP_STATUS_CHANGED,
)
from app.office.models import Task, TaskStep
from app.office.roles import role_exists
from app.office.tasks import (
    OfficeConflictError,
    OfficeValidationError,
    TurnCanceller,
    change_task_status,
)
from app.office.workflow_signals import signal_advance

# Итоговые статусы шага: те, что не входят в активные (D3).
STEP_FINAL_STATUSES: tuple[str, ...] = tuple(
    status for status in STEP_STATUSES if status not in STEP_ACTIVE_STATUSES
)

# Причины смены статуса активного шага (D3, D5).
STEP_REASON_TURN_STARTED = "turn_started"
STEP_REASON_QUESTION = "question"
STEP_REASON_ACCEPTANCE = "acceptance"
STEP_REASONS = (STEP_REASON_TURN_STARTED, STEP_REASON_QUESTION, STEP_REASON_ACCEPTANCE)


async def create_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    role_key: str,
    source: str = STEP_SOURCE_AGENT,
    from_role: str | None = None,
    input_payload: Mapping[str, Any] | None = None,
    session_id: uuid.UUID | None = None,
    turn_id: uuid.UUID | None = None,
    max_steps: int | None = None,
) -> TaskStep:
    """Создаёт шаг задачи: порядковый номер, роль, источник и входной payload.

    Шаг получает статус `queued`, публикуется `task.step_started`, задача переходит
    в `in_progress`, а её текущая роль становится ролью шага (D3).

    Ошибки: неизвестная роль — 400; задача в итоговом статусе и активный шаг — 409;
    достигнут лимит шагов — 409 с кодом `step_limit_reached`, задача переходит в
    `blocked`, новый шаг не создаётся. Лимит задаётся настройкой
    `BERRY_OFFICE_MAX_STEPS_PER_TASK`; `max_steps` перекрывает её для проверок.
    """

    if not role_exists(role_key):
        raise OfficeValidationError(f"Неизвестная роль офиса: {role_key}")
    if source not in STEP_SOURCES:
        raise OfficeValidationError(f"Неизвестный источник шага: {source}")
    if task.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(f"Задача в итоговом статусе {task.status}: шаг не создаётся")

    steps = await _task_steps(session, task_id=task.id)
    if any(step.status in STEP_ACTIVE_STATUSES for step in steps):
        raise OfficeConflictError(
            "У задачи уже есть активный шаг",
            office_code=ERROR_TASK_BUSY,
        )

    limit = max_steps if max_steps is not None else get_settings().office_max_steps_per_task
    if len(steps) >= limit:
        # Задача блокируется в этой же транзакции: вызывающий (слой тулзов) должен
        # зафиксировать её и вернуть модели ошибку с кодом `step_limit_reached`.
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_BLOCKED,
        )
        raise OfficeConflictError(
            f"Достигнут лимит шагов задачи: {limit}",
            office_code=ERROR_STEP_LIMIT_REACHED,
        )

    step = TaskStep(
        task_id=task.id,
        seq=max((item.seq for item in steps), default=0) + 1,
        role_key=role_key,
        status=STEP_QUEUED,
        session_id=session_id,
        turn_id=turn_id,
        from_role=from_role,
        source=source,
        input_payload=dict(input_payload or {}),
        started_at=datetime.now(UTC),
    )
    session.add(step)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Страховка базы: частичный уникальный индекс не даёт второму активному шагу
        # появиться при гонке. Транзакцию после этой ошибки откатывает вызывающий.
        raise OfficeConflictError(
            "У задачи уже есть активный шаг",
            office_code=ERROR_TASK_BUSY,
        ) from exc

    await publish(
        session,
        event_type=EVENT_TASK_STEP_STARTED,
        payload={
            "entity_id": str(step.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "seq": step.seq,
            "role_key": step.role_key,
            "from_role": step.from_role,
            "source": step.source,
        },
        idempotency_key=f"task_step:{step.id}:started",
        workspace_id=workspace_id,
    )
    await change_task_status(
        session,
        workspace_id=workspace_id,
        task=task,
        new_status=TASK_IN_PROGRESS,
        current_role=role_key,
    )
    return step


async def start_human_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    role_key: str,
    input_payload: Mapping[str, Any] | None = None,
    max_steps: int | None = None,
) -> TaskStep:
    """Запускает шаг задачи человеком: источник `human` (D3).

    Шаг создаётся только у задачи без активного шага (иначе 409), роль должна быть
    из каталога (иначе 400), задача в итоговом статусе — 409.
    """

    return await create_step(
        session,
        workspace_id=workspace_id,
        task=task,
        role_key=role_key,
        source=STEP_SOURCE_HUMAN,
        input_payload=input_payload,
        max_steps=max_steps,
    )


async def finish_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    status: str,
    error_code: str | None = None,
    now: datetime | None = None,
) -> TaskStep:
    """Переводит шаг в итоговое состояние и публикует `task.step_finished`.

    Итоговые состояния шага: `succeeded`, `failed`, `cancelled` (D3). В событие
    попадают роль, статус, код ошибки и длительность; текст задачи и значения
    payload handoff — нет (D11).
    """

    if status not in STEP_FINAL_STATUSES:
        raise OfficeValidationError(f"Шаг не может перейти в статус {status}")
    if step.status in STEP_FINAL_STATUSES:
        if step.status == status:
            # Шаг уже в этом состоянии: повторное завершение ничего не меняет.
            return step
        raise OfficeConflictError(f"Шаг уже в итоговом статусе {step.status}")

    task = await _task_of_step(session, step=step)
    moment = now or datetime.now(UTC)
    step.status = status
    step.finished_at = moment
    step.error_code = error_code
    await session.flush()

    duration_ms = _duration_ms(step, moment)
    await publish(
        session,
        event_type=EVENT_TASK_STEP_FINISHED,
        payload={
            "entity_id": str(step.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(step.task_id),
            "seq": step.seq,
            "role_key": step.role_key,
            "status": status,
            "error_code": error_code,
            "duration_ms": duration_ms,
        },
        idempotency_key=f"task_step:{step.id}:finished",
        workspace_id=workspace_id,
    )
    record_office_step(
        role=step.role_key,
        result=status,
        duration=duration_ms / 1000 if duration_ms is not None else 0.0,
    )
    await _signal_run_advance(session, task_id=step.task_id, step=step)
    return step


async def finish_step_by_turn(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    turn_succeeded: bool,
    handoff_created: bool = False,
    acceptance_approved: bool = False,
    run_started: bool = False,
    error_code: str | None = None,
    now: datetime | None = None,
) -> TaskStep:
    """Завершает шаг по итогу хода роли (D3).

    Ход с handoff, принятой приёмкой или запуском прогона workflow — `succeeded`;
    успешный ход без них — `failed` с кодом `no_handoff`; отказ хода — `failed`
    с кодом причины хода.
    Отказ шага переводит задачу в `blocked` (уведомление о блокировке — задача 4.1).
    Перевод задачи в `done` при принятой приёмке делает сервис приёмки (задача 5.1).

    Уже закрытый шаг не перезакрывается: если handoff закрыл шаг раньше, конец хода
    оставляет его итог как есть.
    """

    if step.status in STEP_FINAL_STATUSES:
        # Шаг уже закрыт до конца хода (handoff или принятая приёмка закрыли его раньше):
        # конец хода не меняет итог и не публикует второе событие завершения (D3).
        return step

    if turn_succeeded and (handoff_created or acceptance_approved or run_started):
        status = STEP_SUCCEEDED
        code: str | None = None
    elif turn_succeeded:
        status = STEP_FAILED
        code = ERROR_NO_HANDOFF
    else:
        status = STEP_FAILED
        code = error_code

    finished = await finish_step(
        session,
        workspace_id=workspace_id,
        step=step,
        status=status,
        error_code=code,
        now=now,
    )
    if status == STEP_FAILED:
        task = await _task_of_step(session, step=step)
        if task.status not in TASK_FINAL_STATUSES:
            await change_task_status(
                session,
                workspace_id=workspace_id,
                task=task,
                new_status=TASK_BLOCKED,
            )
    return finished


async def mark_step_running(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
) -> TaskStep:
    """Переводит шаг в `running`: ход шага начат (D3).

    Шаг не в `queued` не меняется: повторный вызов ничего не делает и событий не
    публикует.
    """

    if step.status != STEP_QUEUED:
        return step
    return await _change_active_status(
        session,
        workspace_id=workspace_id,
        step=step,
        status=STEP_RUNNING,
        reason=STEP_REASON_TURN_STARTED,
    )


async def wait_for_human(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    reason: str,
) -> TaskStep:
    """Переводит активный шаг в `waiting_human` на время вопроса или приёмки (D5).

    Шаг в `waiting_human` и в итоговом статусе не меняется. Статус задачи переводит
    вызывающий: вопрос — в `blocked_on_human`, приёмка — в `awaiting_acceptance`.
    """

    if reason not in STEP_REASONS:
        raise OfficeValidationError(f"Неизвестная причина ожидания человека: {reason}")
    if step.status not in (STEP_QUEUED, STEP_RUNNING):
        return step
    return await _change_active_status(
        session,
        workspace_id=workspace_id,
        step=step,
        status=STEP_WAITING_HUMAN,
        reason=reason,
    )


async def resume_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
) -> TaskStep:
    """Возвращает шаг из ожидания человека в работу: `waiting_human` -> `running` (D5).

    Шаг, который не ждёт человека, не меняется: повторный вызов ничего не делает и
    событий не публикует. Задача, стоявшая в `blocked_on_human`, возвращается в
    `in_progress`; `awaiting_acceptance` не трогается — приёмку решает человек, и её
    исход разбирает сервис подтверждений.
    """

    if step.status != STEP_WAITING_HUMAN:
        return step

    previous_status = step.status
    step.status = STEP_RUNNING
    await session.flush()
    task = await _task_of_step(session, step=step)
    await publish(
        session,
        event_type=EVENT_TASK_STEP_RESUMED,
        payload={
            "entity_id": str(step.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(step.task_id),
            "seq": step.seq,
            "role_key": step.role_key,
            "previous_status": previous_status,
            "status": STEP_RUNNING,
        },
        idempotency_key=f"task_step:{step.id}:resumed:{uuid.uuid4()}",
        workspace_id=workspace_id,
    )
    if task.status == TASK_BLOCKED_ON_HUMAN:
        await change_task_status(
            session,
            workspace_id=workspace_id,
            task=task,
            new_status=TASK_IN_PROGRESS,
        )
    return step


async def cancel_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    turn_canceller: TurnCanceller | None = None,
    now: datetime | None = None,
) -> TaskStep:
    """Переводит шаг в `cancelled`: ход получает запрос отмены, шаг — итог (D3).

    Отмена хода, его ожидающих вопросов и подтверждений — задача 8.5: по умолчанию ход
    отменяет `app.office.cancel`. `turn_canceller` — шов, которым вызывающий подменяет
    отмену хода: с ним отменяет только вызывающий.
    """

    if turn_canceller is not None:
        await turn_canceller(session, step)
    else:
        await cancel_step_turn(session, workspace_id=workspace_id, step=step, now=now)
    return await finish_step(
        session,
        workspace_id=workspace_id,
        step=step,
        status=STEP_CANCELLED,
        now=now,
    )


async def count_steps(session: AsyncSession, *, task_id: uuid.UUID) -> int:
    """Число шагов задачи: по нему считается лимит `BERRY_OFFICE_MAX_STEPS_PER_TASK`."""

    steps = await _task_steps(session, task_id=task_id)
    return len(steps)


async def _change_active_status(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    status: str,
    reason: str,
) -> TaskStep:
    """Меняет статус активного шага и публикует `task.step_status_changed` (D3, D5, D11).

    В событие уходят идентификаторы, роль, прежний и новый статус и причина; текст задачи
    и значения payload handoff не попадают.
    """

    previous_status = step.status
    step.status = status
    await session.flush()
    task = await _task_of_step(session, step=step)
    await publish(
        session,
        event_type=EVENT_TASK_STEP_STATUS_CHANGED,
        payload={
            "entity_id": str(step.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(step.task_id),
            "seq": step.seq,
            "role_key": step.role_key,
            "previous_status": previous_status,
            "status": status,
            "reason": reason,
        },
        idempotency_key=f"task_step:{step.id}:status:{uuid.uuid4()}",
        workspace_id=workspace_id,
    )
    return step


async def _signal_run_advance(session: AsyncSession, *, task_id: uuid.UUID, step: TaskStep) -> None:
    """Сигнал движку о завершении шага: прогон задачи продолжается (D10).

    Сигнал ставит только шаг, который вёл офис: шаг попытки закрывает сам движок,
    и он же ставит `workflow.advance` (D1, D10). Отменённый шаг сигнала не даёт —
    прогон отменяется задачей `workflow.cancel_run`, иначе отменённая задача получила
    бы новую попытку.
    """

    if step.attempt_id is not None or step.status == STEP_CANCELLED:
        return
    await signal_advance(session, task_id=task_id)


async def _task_steps(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskStep]:
    """Шаги задачи в порядке порядковых номеров."""

    result = await session.execute(
        select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.seq)
    )
    return list(result.scalars().all())


async def _task_of_step(session: AsyncSession, *, step: TaskStep) -> Task:
    """Задача шага: нужна для проекта и статуса в событии шага."""

    task = await session.get(Task, step.task_id)
    if task is None:
        raise NotFoundError(f"Задача шага не найдена: {step.task_id}")
    return task


def _duration_ms(step: TaskStep, now: datetime) -> int | None:
    """Длительность шага в миллисекундах; None, если шаг не начат."""

    started = step.started_at
    if started is None:
        return None
    return max(int((now - started).total_seconds() * 1000), 0)
