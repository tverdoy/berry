"""Сигналы офиса единому движку DAG: `execution.tick` и `execution.cancel_run` (v2, D1, D10).

Офис не импортирует `app.workflow`: прогон задачи ищется SQL-запросом по `execution_runs`,
а сигнал движку — идемпотентная задача очереди `workflow` в той же транзакции.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.worker.models import Job
from app.worker.queue import WORKFLOW_QUEUE, enqueue

WORKFLOW_ADVANCE_JOB = "execution.tick"
WORKFLOW_CANCEL_JOB = "execution.cancel_run"

SIGNAL_QUEUE = WORKFLOW_QUEUE
SIGNAL_MAX_ATTEMPTS = 3

_ACTIVE_RUN = text(
    "SELECT run.id FROM execution_runs AS run "
    "WHERE run.task_id = :task_id AND run.finished_at IS NULL LIMIT 1"
)

_LAST_RUN = text(
    "SELECT run.id, run.finished_at FROM execution_runs AS run "
    "WHERE run.task_id = :task_id ORDER BY run.created_at DESC, run.id DESC LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class TaskRun:
    """Прогон задачи: идентификатор и признак завершения."""

    id: uuid.UUID
    finished: bool


async def active_run_id(session: AsyncSession, *, task_id: uuid.UUID) -> uuid.UUID | None:
    """Идентификатор активного прогона задачи; None — активного прогона нет."""

    result = await session.execute(_ACTIVE_RUN, {"task_id": task_id})
    raw = result.scalar_one_or_none()
    if raw is None:
        return None
    return uuid.UUID(str(raw))


async def task_run(session: AsyncSession, *, task_id: uuid.UUID) -> TaskRun | None:
    """Последний прогон задачи; None — прогонов у задачи нет."""

    result = await session.execute(_LAST_RUN, {"task_id": task_id})
    row = result.first()
    if row is None:
        return None
    return TaskRun(id=uuid.UUID(str(row[0])), finished=row[1] is not None)


async def signal_advance(session: AsyncSession, *, task_id: uuid.UUID) -> Job | None:
    """Ставит `execution.tick` для активного прогона задачи."""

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
    """Ставит `execution.cancel_run` для активного прогона задачи."""

    return await enqueue(
        session,
        type=WORKFLOW_CANCEL_JOB,
        payload={"run_id": str(run_id), "task_id": str(task_id)},
        queue=SIGNAL_QUEUE,
        max_attempts=SIGNAL_MAX_ATTEMPTS,
    )
