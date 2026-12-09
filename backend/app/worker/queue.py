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
from app.observability.metrics import record_background_job, record_job_pickup_delay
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
from app.worker.pool import TurnSlot, get_pools

log = get_logger(__name__)

JobHandler = Callable[[AsyncSession, Job], Awaitable[None]]

# Очередь ходов агента: исполняется отдельным циклом с ограниченным пулом задач (D1).
AGENT_QUEUE = "agent"

# Периодические задачи: тип -> интервал в секундах.
PERIODIC_JOBS: dict[str, int] = {
    "projection.catch_up": 5,
    "events.ensure_partitions": 86400,
    "event_log.apply_retention": 3600,
    "agent.cleanup_stream": 3600,
    "sandbox.cleanup": 3600,
    # Проверка демона песочницы: результат в метрике и логе (D7).
    "sandbox.daemon_check": 60,
    # Отставание миграций: метрика и алерт (D8).
    "worker.migration_check": 60,
    "office.recover": 60,
    "workflow.recover": 30,
    # Анализ COO: тип задачи из `app.coo.analysis.ANALYSIS_JOB` (D11). Интервал задаёт
    # настройка `BERRY_COO_ANALYSIS_INTERVAL_SECONDS`; здесь значение по умолчанию, а
    # рабочее берётся из настроек в `periodic_intervals`.
    "coo.analyze": 900,
}

_handlers: dict[str, JobHandler] = {}


def register_handler(job_type: str, handler: JobHandler) -> None:
    """Регистрирует обработчик типа задачи."""

    _handlers[job_type] = handler


def get_handler(job_type: str) -> JobHandler | None:
    return _handlers.get(job_type)


def periodic_intervals() -> dict[str, int]:
    """Интервалы периодических задач; интервал анализа COO берётся из настроек (D11).

    Значения `PERIODIC_JOBS` — умолчания. Интервал анализа COO настраивается
    переменной `BERRY_COO_ANALYSIS_INTERVAL_SECONDS`, поэтому он читается здесь, а не
    при импорте модуля: настройки читаются при первом обращении к ним.
    """

    intervals = dict(PERIODIC_JOBS)
    intervals["coo.analyze"] = get_settings().coo_analysis_interval_seconds
    return intervals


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


def _payload_turn_id(job: Job) -> uuid.UUID | None:
    """Идентификатор хода из payload задачи: ход исполняется в очереди `agent`."""

    raw = job.payload.get("turn_id")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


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

    # Задержка взятия задачи: сколько она ждала в очереди до захвата воркером.
    record_job_pickup_delay(
        queue=job.queue,
        seconds=max(0.0, (now - job.created_at).total_seconds()),
    )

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


async def _run_handler(job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None = None) -> None:
    """Выполняет задачу в отдельной транзакции с heartbeat и трассировкой.

    Слот активного пула освобождается в любом исходе: ход завершился, отменён или
    потерял исполнителя.
    """

    try:
        await _execute_handler(job_id, worker_id, slot=slot)
    finally:
        if slot is not None:
            get_pools().release(slot)


async def _execute_handler(job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None) -> None:
    """Тело обработки задачи: транзакция, heartbeat, трассировка и учёт."""

    async with session_scope() as session:
        job = await session.get(Job, job_id)
        if job is None:
            return
        if slot is not None:
            turn_id = _payload_turn_id(job)
            if turn_id is not None:
                get_pools().bind(slot, turn_id)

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
    for job_type, interval in periodic_intervals().items():
        latest = (
            await session.execute(
                select(Job).where(Job.type == job_type).order_by(Job.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if latest is None or (now - latest.created_at).total_seconds() >= interval:
            await enqueue(session, type=job_type, max_attempts=1)


async def claim_next(worker_id: str, *, queues: Sequence[str] = ("default",)) -> uuid.UUID | None:
    """Берёт следующую задачу в короткой транзакции и возвращает её идентификатор.

    Транзакция взятия закрывается до исполнения: задача может длиться минуты, поэтому
    соединение пула не удерживается.
    """

    async with session_scope() as session:
        job = await claim(session, worker_id=worker_id, queues=queues)
        return job.id if job is not None else None


async def run_claimed_job(
    job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None = None
) -> None:
    """Исполняет взятую задачу: своя транзакция, heartbeat, трассировка и учёт.

    `slot` — слот активного пула хода: освобождается вместе с задачей.
    """

    await _run_handler(job_id, worker_id, slot=slot)


async def process_next(worker_id: str, *, queues: Sequence[str] = ("default",)) -> bool:
    """Берёт и выполняет одну задачу. Возвращает False, если очередь пуста."""

    job_id = await claim_next(worker_id, queues=queues)
    if job_id is None:
        return False
    await run_claimed_job(job_id, worker_id)
    return True


async def _wait_stop(stop: asyncio.Event, wait_seconds: float) -> None:
    """Ждёт сигнала остановки не дольше таймаута."""

    try:
        await asyncio.wait_for(stop.wait(), timeout=wait_seconds)
    except TimeoutError:
        return


async def worker_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Цикл очереди `default`: задачи выполняются последовательно, пока не получен сигнал."""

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
            await _wait_stop(stop, settings.worker_poll_interval_seconds)
    log.info("worker.stopped", worker_id=worker_id)


def _reap(running: set[asyncio.Task[None]]) -> None:
    """Убирает завершённые задачи пула и достаёт их исключения."""

    for task in [item for item in running if item.done()]:
        running.discard(task)
        if task.cancelled():
            continue
        error = task.exception()
        if error is not None:
            log.error("agent_worker.job_crashed", error=str(error), exc_info=error)


async def _wait_slot(running: set[asyncio.Task[None]], *, wait_seconds: float) -> None:
    """Ждёт освобождения слота пула: завершения хотя бы одного хода."""

    if not running:
        return
    await asyncio.wait(running, timeout=wait_seconds, return_when=asyncio.FIRST_COMPLETED)
    _reap(running)


async def _drain(running: set[asyncio.Task[None]], *, wait_seconds: float) -> None:
    """Дожидается ходов при остановке; по истечении таймаута отменяет оставшиеся."""

    if not running:
        return
    log.info("agent_worker.draining", pending=len(running))
    _, pending = await asyncio.wait(running, timeout=wait_seconds)
    _reap(running)
    if not pending:
        return
    # Отменённый ход остаётся в состоянии running: его завершит исполнитель, который
    # возьмёт задачу после потери lease.
    log.warning("agent_worker.drain_timeout", pending=len(pending))
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    running.difference_update(pending)


async def agent_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Цикл очереди `agent`: ходы исполняются в ограниченном пуле задач (D1).

    Каждый ход — отдельная задача asyncio со своим lease и heartbeat, поэтому долгий вызов
    модели не блокирует ни другие ходы, ни последовательную очередь `default`.
    """

    settings = get_settings()
    pools = get_pools()
    limit = pools.active_limit
    running: set[asyncio.Task[None]] = set()
    log.info(
        "agent_worker.started",
        worker_id=worker_id,
        max_concurrent_turns=limit,
        max_concurrent_waiting_turns=pools.waiting_limit,
    )
    while not stop.is_set():
        _reap(running)
        # Слот активного пула резервируется до взятия задачи: лимит ограничивает
        # число ходов в работе, а ходы, ожидающие человека, слот не держат (D8).
        slot = await pools.try_reserve_active()
        if slot is None:
            await _wait_slot(running, wait_seconds=settings.worker_poll_interval_seconds)
            continue
        try:
            job_id = await claim_next(worker_id, queues=(AGENT_QUEUE,))
        except Exception:
            log.exception("agent_worker.claim_failed", worker_id=worker_id)
            job_id = None
        if job_id is None:
            pools.release(slot)
            await _wait_stop(stop, settings.worker_poll_interval_seconds)
            continue
        running.add(asyncio.create_task(run_claimed_job(job_id, worker_id, slot=slot)))
    await _drain(running, wait_seconds=settings.agent_turn_timeout_seconds)
    log.info("agent_worker.stopped", worker_id=worker_id)
