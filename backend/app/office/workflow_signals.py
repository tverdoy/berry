"""Сигналы офиса движку workflow: продвижение прогона и его отмена (D1, D10).

Офис не импортирует слой движка: прогон задачи ищется по таблицам `workflow_runs`,
а сообщение движку — это задача очереди. Контракт сигналов:

- `workflow.advance` — продвижение прогона: payload `{"run_id", "task_id"}`, очередь
  `default`, `max_attempts=3`; обработчик — `app.workflow.engine.workflow_advance_handler`;
- `workflow.cancel_run` — отмена прогона: payload `{"run_id", "task_id"}`, очередь
  `default`, `max_attempts=3`; обработчик — `app.workflow.engine.workflow_cancel_handler`.

Сигнал ставится в той же транзакции, что и доменное изменение офиса, и идемпотентен:
у задачи без активного прогона сигнала нет, а повторный сигнал о том же прогоне
состояние прогона не меняет (D10).

Активный прогон — прогон без заполненного `finished_at`: статус прогона офис не
дублирует, поэтому условие не расходится с контрактом движка (D1).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.worker.models import Job
from app.worker.queue import enqueue

# Типы задач очереди, которые офис ставит движку (D10). Константы движка
# (`app.workflow.engine`) описывают тот же контракт: офис не импортирует слой движка
# (D1), поэтому типы заданы здесь, а тест сверяет их с константами движка.
WORKFLOW_ADVANCE_JOB = "workflow.advance"
WORKFLOW_CANCEL_JOB = "workflow.cancel_run"

# Очередь и число попыток сигналов: как у `workflow.advance` движка (D10).
SIGNAL_QUEUE = "default"
SIGNAL_MAX_ATTEMPTS = 3

# Активный прогон задачи: прогон без `finished_at`.
_ACTIVE_RUN = text(
    "SELECT run.id FROM workflow_runs AS run "
    "WHERE run.task_id = :task_id AND run.finished_at IS NULL LIMIT 1"
)

# Последний прогон задачи: он же отвечает на вопрос, завершён ли прогон.
_LAST_RUN = text(
    "SELECT run.id, run.finished_at FROM workflow_runs AS run "
    "WHERE run.task_id = :task_id ORDER BY run.created_at DESC LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class TaskRun:
    """Прогон задачи: идентификатор и признак завершения."""

    id: uuid.UUID
    finished: bool


async def active_run_id(session: AsyncSession, *, task_id: uuid.UUID) -> uuid.UUID | None:
    """Идентификатор активного прогона задачи; None — активного прогона нет (D1)."""

    result = await session.execute(_ACTIVE_RUN, {"task_id": task_id})
    raw = result.scalar_one_or_none()
    if raw is None:
        return None
    return uuid.UUID(str(raw))


async def task_run(session: AsyncSession, *, task_id: uuid.UUID) -> TaskRun | None:
    """Последний прогон задачи; None — прогонов у задачи нет (D10)."""

    result = await session.execute(_LAST_RUN, {"task_id": task_id})
    row = result.first()
    if row is None:
        return None
    return TaskRun(id=uuid.UUID(str(row[0])), finished=row[1] is not None)


async def signal_advance(session: AsyncSession, *, task_id: uuid.UUID) -> Job | None:
    """Ставит `workflow.advance` для активного прогона задачи (D10).

    None — у задачи нет активного прогона: сигнал не нужен, задача в очередь не
    попадает.
    """

    run_id = await active_run_id(session, task_id=task_id)
    if run_id is None:
        return None
    return await enqueue(
        session,
        type=WORKFLOW_ADVANCE_JOB,
        payload={"run_id": str(run_id), "task_id": str(task_id)},
        queue=SIGNAL_QUEUE,
        max_attempts=SIGNAL_MAX_ATTEMPTS,
    )


async def signal_cancel(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID) -> Job:
    """Ставит `workflow.cancel_run` для прогона задачи (D10).

    Вызывающий проверяет состояние прогона сам: сигнал ставится только для активного
    прогона, а завершённый прогон не отменяется.
    """

    return await enqueue(
        session,
        type=WORKFLOW_CANCEL_JOB,
        payload={"run_id": str(run_id), "task_id": str(task_id)},
        queue=SIGNAL_QUEUE,
        max_attempts=SIGNAL_MAX_ATTEMPTS,
    )
