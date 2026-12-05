"""Регистрация встроенных обработчиков фоновых задач."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runtime import execute_turn
from app.agent.turns import RUN_TURN_JOB
from app.core.logging import get_logger
from app.events.projections import (
    catch_up,
    rebuild,
    register_projection,
    registered_projections,
    workspace_activity_projection,
)
from app.events.retention import apply_retention
from app.worker.models import Job
from app.worker.queue import register_handler

log = get_logger(__name__)

register_projection(workspace_activity_projection)


async def noop_handler(_: AsyncSession, job: Job) -> None:
    """Пустая задача: используется для проверки очереди и воркера."""

    log.info("job.noop", job_id=str(job.id))


async def projection_catch_up_handler(session: AsyncSession, _: Job) -> None:
    """Догоняет журнал всеми зарегистрированными проекциями."""

    for projection in registered_projections():
        applied = await catch_up(session, projection)
        log.info("projection.caught_up", projection=projection.name, applied=applied)


async def projection_rebuild_handler(session: AsyncSession, job: Job) -> None:
    """Пересобирает проекции: все или указанную в payload."""

    name = job.payload.get("projection")
    use_snapshot = bool(job.payload.get("use_snapshot", True))
    for projection in registered_projections():
        if name not in (None, projection.name):
            continue
        applied = await rebuild(session, projection, use_snapshot=use_snapshot)
        log.info("projection.rebuilt_by_job", projection=projection.name, applied=applied)


async def retention_handler(session: AsyncSession, _: Job) -> None:
    """Применяет политику удержания event log."""

    result = await apply_retention(session)
    log.info(
        "event_log.retention_job",
        deleted=result.deleted,
        protected_by_projections=result.protected_by_projections,
    )


async def run_turn_handler(session: AsyncSession, job: Job) -> None:
    """Ход агента: исполняется в собственных коротких транзакциях (D1, D3).

    Транзакция задачи освобождается до вызова модели: ход может длиться минуты, а
    соединение пула не должно простаивать всё это время.
    """

    turn_id = uuid.UUID(str(job.payload["turn_id"]))
    job_id = job.id
    attempt = job.attempts
    await session.commit()
    await execute_turn(turn_id=turn_id, job_id=job_id, attempt=attempt)


register_handler("noop", noop_handler)
register_handler(RUN_TURN_JOB, run_turn_handler)
register_handler("projection.catch_up", projection_catch_up_handler)
register_handler("projection.rebuild", projection_rebuild_handler)
register_handler("event_log.apply_retention", retention_handler)
