"""Очередь фоновых задач поверх Postgres.

Задачи берутся через `SELECT ... FOR UPDATE SKIP LOCKED`, у каждой есть lease, heartbeat
и счётчик попыток. Просроченный lease освобождает задачу для повторного взятия.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import Actor, context_scope, get_context
from app.core.db import session_scope
from app.core.logging import get_logger
from app.observability.metrics import record_background_job
from app.observability.tracing import (
    extract_trace_context,
    inject_trace_context,
    start_span,
)
from app.worker.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Job,
)

log = get_logger(__name__)

JobHandler = Callable[[AsyncSession, Job], Awaitable[None]]

# Периодические задачи: тип -> интервал в секундах.
PERIODIC_JOBS: dict[str, int] = {
    "projection.catch_up": 5,
    "event_log.apply_retention": 3600,
}

_handlers: dict[str, JobHandler] = {}


def register_handler(job_type: str, handler: JobHandler) -> None:
    """Регистрирует обработчик типа задачи."""

    _handlers[job_type] = handler


def get_handler(job_type: str) -> JobHandler | None:
    return _handlers.get(job_type)


def _now() -> datetime:
    return datetime.now(UTC)


async def enqueue(
    session: AsyncSession,
    *,
    type: str,
    payload: dict[str, Any] | None = None,
    queue: str = "default",
    available_at: datetime | None = None,
    max_attempts: int = 3,
) -> Job:
    """Ставит задачу в очередь в текущей транзакции."""

    context = get_context()
    trace_carrier = inject_trace_context()
    job = Job(
        type=type,
        payload=payload or {},
        queue=queue,
        status=STATUS_QUEUED,
        max_attempts=max_attempts,
        available_at=available_at or _now(),
        correlation_id=context.correlation_id if context else None,
        workspace_id=(
            uuid.UUID(context.workspace_id)
            if context and context.workspace_id and _is_uuid(context.workspace_id)
            else None
        ),
        traceparent=trace_carrier.get("traceparent"),
    )
    session.add(job)
    await session.flush()
    log.info("job.enqueued", job_id=str(job.id), job_type=job.type, queue=job.queue)
    return job


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def claim(
    session: AsyncSession,
    *,
    worker_id: str,
    queues: Sequence[str] = ("default",),
) -> Job | None:
    """Берёт следующую доступную задачу, включая задачи с просроченным lease."""

    settings = get_settings()
    now = _now()
    stmt = (
        select(Job)
        .where(
            Job.queue.in_(list(queues)),
            or_(
                and_(Job.status == STATUS_QUEUED, Job.available_at <= now),
                and_(Job.status == STATUS_RUNNING, Job.lease_expires_at < now),
            ),
        )
        .order_by(Job.available_at, Job.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        return None

    job.status = STATUS_RUNNING
    job.attempts += 1
    job.lease_owner = worker_id
    job.lease_expires_at = now + timedelta(seconds=settings.worker_lease_seconds)
    job.updated_at = now
    await session.flush()
    return job


async def heartbeat(session: AsyncSession, *, job_id: uuid.UUID, worker_id: str) -> bool:
    """Продлевает lease задачи; возвращает False, если lease уже потерян."""

    settings = get_settings()
    now = _now()
    stmt = (
        update(Job)
        .where(Job.id == job_id, Job.lease_owner == worker_id, Job.status == STATUS_RUNNING)
        .values(lease_expires_at=now + timedelta(seconds=settings.worker_lease_seconds))
    )
    result = await session.execute(stmt)
    if not isinstance(result, CursorResult):
        return False
    return result.rowcount > 0


async def mark_done(session: AsyncSession, job: Job) -> None:
    job.status = STATUS_DONE
    job.finished_at = _now()
    job.lease_owner = None
    job.lease_expires_at = None
    job.last_error = None
    await session.flush()


async def mark_failed(session: AsyncSession, job: Job, error: str, *, retry: bool) -> None:
    settings = get_settings()
    job.last_error = error
    job.lease_owner = None
    job.lease_expires_at = None
    if retry:
        job.status = STATUS_QUEUED
        backoff = settings.worker_retry_backoff_seconds * max(job.attempts, 1)
        job.available_at = _now() + timedelta(seconds=backoff)
    else:
        job.status = STATUS_FAILED
        job.finished_at = _now()
    await session.flush()


async def _run_handler(job_id: uuid.UUID, worker_id: str) -> None:
    """Выполняет задачу в отдельной транзакции с heartbeat и трассировкой."""

    async with session_scope() as session:
        job = await session.get(Job, job_id)
        if job is None:
            return

        parent_context = (
            extract_trace_context({"traceparent": job.traceparent}) if job.traceparent else None
        )
        actor = Actor(type="system", id=worker_id)
        started = _now()

        with context_scope(
            correlation_id=job.correlation_id,
            workspace_id=str(job.workspace_id) if job.workspace_id else None,
            actor=actor,
        ):
            with start_span(
                f"job {job.type}",
                context=parent_context,
                attributes={
                    "job.id": str(job.id),
                    "job.type": job.type,
                    "job.attempt": job.attempts,
                },
            ):
                heartbeat_task = asyncio.create_task(_heartbeat_loop(job.id, worker_id))
                try:
                    handler = get_handler(job.type)
                    if handler is None:
                        raise LookupError(f"Обработчик типа задачи не зарегистрирован: {job.type}")
                    await handler(session, job)
                    await mark_done(session, job)
                    result = "success"
                except Exception as exc:
                    retry = job.attempts < job.max_attempts
                    await mark_failed(session, job, f"{type(exc).__name__}: {exc}", retry=retry)
                    result = "retry" if retry else "failure"
                    log.error(
                        "job.failed",
                        job_id=str(job.id),
                        job_type=job.type,
                        attempt=job.attempts,
                        retry=retry,
                        error=str(exc),
                        exc_info=True,
                    )
                finally:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                    duration = (_now() - started).total_seconds()
                    record_background_job(job_type=job.type, result=result, duration=duration)
                    log.info(
                        "job.finished",
                        job_id=str(job.id),
                        job_type=job.type,
                        result=result,
                        duration_ms=round(duration * 1000, 2),
                    )


async def _heartbeat_loop(job_id: uuid.UUID, worker_id: str) -> None:
    settings = get_settings()
    interval = max(settings.worker_heartbeat_seconds, 1)
    while True:
        await asyncio.sleep(interval)
        async with session_scope() as session:
            await heartbeat(session, job_id=job_id, worker_id=worker_id)


async def ensure_periodic_jobs(session: AsyncSession) -> None:
    """Ставит периодические задачи, если с последнего запуска прошёл интервал."""

    now = _now()
    for job_type, interval in PERIODIC_JOBS.items():
        latest = (
            await session.execute(
                select(Job).where(Job.type == job_type).order_by(Job.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if latest is None or (now - latest.created_at).total_seconds() >= interval:
            await enqueue(session, type=job_type, max_attempts=1)


async def process_next(worker_id: str, *, queues: Sequence[str] = ("default",)) -> bool:
    """Берёт и выполняет одну задачу. Возвращает False, если очередь пуста."""

    async with session_scope() as session:
        job = await claim(session, worker_id=worker_id, queues=queues)
        if job is None:
            return False
        job_id = job.id

    await _run_handler(job_id, worker_id)
    return True


async def worker_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Цикл воркера: берёт задачи, пока не получен сигнал остановки."""

    settings = get_settings()
    log.info("worker.started", worker_id=worker_id)
    while not stop.is_set():
        try:
            processed = await process_next(worker_id)
        except Exception:
            log.exception("worker.iteration_failed", worker_id=worker_id)
            processed = False
        # Периодические задачи ставятся на каждой итерации: при постоянно занятой очереди
        # проекция и удержание иначе не выполнялись бы вовсе.
        try:
            async with session_scope() as session:
                await ensure_periodic_jobs(session)
        except Exception:
            log.exception("worker.periodic_jobs_failed", worker_id=worker_id)
        if not processed:
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_interval_seconds)
            except TimeoutError:
                continue
    log.info("worker.stopped", worker_id=worker_id)
