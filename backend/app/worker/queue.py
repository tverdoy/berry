"""Надёжный рантайм фоновых воркеров поверх Postgres (v2, D11).

Ключевые гарантии:
- 3 короткие фазы на задачу: (1) `claim` с `FOR UPDATE SKIP LOCKED` и проверкой
  `attempts < max_attempts` + перевод исчерпавших попытки в `dead_letter` с хуком
  очистки; (2) изолированное выполнение обработчика с автоматическим `rollback()` при
  ошибке БД и без удержания транзакции на внешнем I/O; (3) fenced-финализация в свежей
  транзакции строго `WHERE id = :id AND lease_owner = :worker_id AND status = 'running'`.
- Уникальный per-process `worker_id = f"{hostname}-{pid}-{uuid4[:8]}"`.
- Защищённый `_heartbeat_loop` продлевает lease `jobs` и `agent_turns` и немедленно
  отменяет задачу при потере lease или серии отказов heartbeat.
- Координированный планировщик периодических задач на таблице `periodic_schedules`
  (`FOR UPDATE SKIP LOCKED` + `singleton=true`) и батчевая очистка завершённых `jobs`.
- Независимые квоты конкурентности по очередям (`default`, `agent`, `workflow`) и быстрый
  graceful `SIGTERM` drain.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import TURN_RUNNING, AgentTurn
from app.core.config import Settings, get_settings
from app.core.context import Actor, context_scope, get_context
from app.core.db import get_session_factory, session_scope
from app.core.logging import get_logger
from app.observability.metrics import (
    record_background_job,
    record_dead_letter_job,
    record_job_pickup_delay,
)
from app.observability.tracing import (
    extract_trace_context,
    inject_trace_context,
    start_span,
)
from app.worker.models import (
    STATUS_DEAD_LETTER,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Job,
    PeriodicSchedule,
)
from app.worker.pool import TurnSlot, get_pools

log = get_logger(__name__)

JobHandler = Callable[[AsyncSession, Job], Awaitable[None]]
DeadLetterHook = Callable[[AsyncSession, Job], Awaitable[None]]

# Очереди с независимыми квотами конкурентности (D11).
DEFAULT_QUEUE = "default"
AGENT_QUEUE = "agent"
WORKFLOW_QUEUE = "workflow"

JOBS_CLEANUP_JOB = "jobs.cleanup"
CLEANUP_ATTEMPTS_JOB = "identity.cleanup_attempts"
GIT_SYNC_PR_JOB = "git.sync_pr_status"

JOBS_CLEANUP_BATCH_SIZE = 500
HEARTBEAT_MAX_CONSECUTIVE_FAILURES = 3

# Периодические задачи: тип -> интервал в секундах (все singleton=True).
PERIODIC_JOBS: dict[str, int] = {
    "projection.catch_up": 5,
    "events.ensure_partitions": 86400,
    "event_log.apply_retention": 3600,
    CLEANUP_ATTEMPTS_JOB: 3600,
    JOBS_CLEANUP_JOB: 3600,
    GIT_SYNC_PR_JOB: 300,
    "agent.cleanup_stream": 3600,
    "sandbox.cleanup": 3600,
    "sandbox.daemon_check": 60,
    "worker.migration_check": 60,
    "office.recover": 60,
    "workflow.recover": 30,
    "coo.analyze": 900,
}

_handlers: dict[str, JobHandler] = {}
_dead_letter_hooks: dict[str, DeadLetterHook] = {}


def make_worker_id(prefix: str | None = None) -> str:
    """Генерирует уникальный идентификатор процесса воркера `{host}-{pid}-{rand8}`."""

    host = (prefix or socket.gethostname() or "worker").strip()[:64]
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def resolve_worker_id(settings: Settings | None = None) -> str:
    """Возвращает per-process `worker_id`: явное имя из настроек или уникальный ID процесса."""

    cfg = settings or get_settings()
    if cfg.worker_id and cfg.worker_id.strip():
        return cfg.worker_id.strip()
    return make_worker_id()


def register_handler(job_type: str, handler: JobHandler) -> None:
    """Регистрирует обработчик типа задачи."""

    _handlers[job_type] = handler


def get_handler(job_type: str) -> JobHandler | None:
    return _handlers.get(job_type)


def register_dead_letter_hook(job_type: str, hook: DeadLetterHook) -> None:
    """Регистрирует хук финализации связанных сущностей при переводе задачи в `dead_letter`."""

    _dead_letter_hooks[job_type] = hook


def get_dead_letter_hook(job_type: str) -> DeadLetterHook | None:
    return _dead_letter_hooks.get(job_type)


def periodic_intervals() -> dict[str, int]:
    """Интервалы периодических задач; интервал анализа COO берётся из настроек."""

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
    queue: str = DEFAULT_QUEUE,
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
    """Идентификатор хода из payload задачи."""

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


async def sweep_dead_letter_jobs(
    session: AsyncSession,
    *,
    queues: Sequence[str] | None = None,
    limit: int = 50,
    now: datetime | None = None,
) -> list[Job]:
    """Переводит просроченные задачи с `attempts >= max_attempts` в `dead_letter` (D11).

    Исключает бесконечные poison-pill циклы и вызывает хук финализации связанных
    сущностей (например, осиротевших `agent_turns` или `node_executions`).
    """

    moment = now or _now()
    stmt = select(Job).where(
        Job.status == STATUS_RUNNING,
        Job.lease_expires_at < moment,
        Job.attempts >= Job.max_attempts,
    )
    if queues:
        stmt = stmt.where(Job.queue.in_(list(queues)))
    stmt = stmt.order_by(Job.lease_expires_at).limit(limit).with_for_update(skip_locked=True)
    expired_jobs = list((await session.execute(stmt)).scalars().all())

    dead_lettered: list[Job] = []
    for job in expired_jobs:
        job.status = STATUS_DEAD_LETTER
        job.finished_at = moment
        job.lease_owner = None
        job.lease_expires_at = None
        if not job.last_error:
            job.last_error = "lease_expired_max_attempts_reached"
        job.updated_at = moment
        await session.flush()

        hook = get_dead_letter_hook(job.type)
        if hook is not None:
            try:
                async with session.begin_nested():
                    await hook(session, job)
            except Exception:
                log.exception(
                    "job.dead_letter_hook_failed",
                    job_id=str(job.id),
                    job_type=job.type,
                )

        record_background_job(job_type=job.type, result=STATUS_DEAD_LETTER, duration=0.0)
        record_dead_letter_job(job_type=job.type)
        log.error(
            "job.dead_lettered",
            job_id=str(job.id),
            job_type=job.type,
            queue=job.queue,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
        )
        dead_lettered.append(job)

    return dead_lettered


async def claim(
    session: AsyncSession,
    *,
    worker_id: str,
    queues: Sequence[str] = (DEFAULT_QUEUE,),
) -> Job | None:
    """Фаза 1: забирает следующую задачу с `attempts < max_attempts` и убирает poison-pill."""

    settings = get_settings()
    now = _now()
    await sweep_dead_letter_jobs(session, queues=queues, now=now)

    stmt = (
        select(Job)
        .where(
            Job.queue.in_(list(queues)),
            Job.attempts < Job.max_attempts,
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

    record_job_pickup_delay(
        queue=job.queue,
        seconds=max(0.0, (now - job.created_at).total_seconds()),
    )

    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)
    job.status = STATUS_RUNNING
    job.attempts += 1
    job.lease_owner = worker_id
    job.lease_expires_at = lease_until
    job.updated_at = now

    turn_id = _payload_turn_id(job)
    if turn_id is not None:
        await session.execute(
            update(AgentTurn)
            .where(AgentTurn.id == turn_id)
            .values(lease_owner=worker_id, lease_expires_at=lease_until)
        )

    await session.flush()
    return job


async def heartbeat(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    worker_id: str,
    turn_id: uuid.UUID | None = None,
) -> bool:
    """Продлевает lease задачи (и связанного `agent_turn`); False — lease потерян."""

    settings = get_settings()
    now = _now()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)
    stmt = (
        update(Job)
        .where(Job.id == job_id, Job.lease_owner == worker_id, Job.status == STATUS_RUNNING)
        .values(lease_expires_at=lease_until, updated_at=now)
    )
    result = await session.execute(stmt)
    alive = isinstance(result, CursorResult) and result.rowcount > 0
    if alive and turn_id is not None:
        await session.execute(
            update(AgentTurn)
            .where(AgentTurn.id == turn_id, AgentTurn.status == TURN_RUNNING)
            .values(lease_owner=worker_id, lease_expires_at=lease_until)
        )
    return alive


async def mark_done(session: AsyncSession, job: Job, *, worker_id: str | None = None) -> bool:
    """Fenced-финализация успешной задачи (только при совпадении `lease_owner`)."""

    now = _now()
    owner = worker_id if worker_id is not None else job.lease_owner
    conditions = [Job.id == job.id, Job.status == STATUS_RUNNING]
    if owner is not None:
        conditions.append(Job.lease_owner == owner)
    result = await session.execute(
        update(Job)
        .where(*conditions)
        .values(
            status=STATUS_DONE,
            finished_at=now,
            lease_owner=None,
            lease_expires_at=None,
            last_error=None,
            updated_at=now,
        )
    )
    return isinstance(result, CursorResult) and result.rowcount > 0


async def mark_failed(
    session: AsyncSession,
    job: Job,
    error: str,
    *,
    retry: bool,
    worker_id: str | None = None,
) -> bool:
    """Fenced-финализация отказавшей задачи (retry или terminal `failed`)."""

    settings = get_settings()
    now = _now()
    owner = worker_id if worker_id is not None else job.lease_owner
    conditions = [Job.id == job.id, Job.status == STATUS_RUNNING]
    if owner is not None:
        conditions.append(Job.lease_owner == owner)
    values: dict[str, Any] = {
        "last_error": error,
        "lease_owner": None,
        "lease_expires_at": None,
        "updated_at": now,
    }
    if retry:
        backoff = settings.worker_retry_backoff_seconds * max(job.attempts, 1)
        values["status"] = STATUS_QUEUED
        values["available_at"] = now + timedelta(seconds=backoff)
    else:
        values["status"] = STATUS_FAILED
        values["finished_at"] = now
    result = await session.execute(update(Job).where(*conditions).values(**values))
    return isinstance(result, CursorResult) and result.rowcount > 0


async def _run_handler(job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None = None) -> None:
    """Исполняет захваченную задачу; слот активного пула освобождается в любом исходе."""

    try:
        await _execute_handler(job_id, worker_id, slot=slot)
    finally:
        if slot is not None:
            get_pools().release(slot)


async def _load_job_snapshot(job_id: uuid.UUID) -> Job | None:
    """Короткая read-only сессия загрузки метаданных задачи (без удержания соединения)."""

    factory = get_session_factory()
    async with factory() as session:
        job = await session.get(Job, job_id)
        if job is None:
            return None
        session.expunge(job)
        return job


async def _invoke_handler_isolated(handler: JobHandler, job: Job) -> None:
    """Фаза 2: исполняет обработчик в изолированной сессии (ленивой до первого SQL).

    Если обработчик завершается исключением (включая ошибку БД с прерванной транзакцией),
    сессия гарантированно откатывается и закрывается до открытия фазы финализации.
    """

    factory = get_session_factory()
    async with factory() as handler_session:
        try:
            await handler(handler_session, job)
            if handler_session.in_transaction():
                await handler_session.commit()
        except BaseException:
            if handler_session.in_transaction():
                with contextlib.suppress(Exception):
                    await handler_session.rollback()
            raise


async def _execute_handler(job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None) -> None:
    """Трёхфазное исполнение задачи: snapshot -> изолированный handler -> fenced finalization."""

    job = await _load_job_snapshot(job_id)
    if job is None or job.status != STATUS_RUNNING or job.lease_owner != worker_id:
        return

    turn_id = _payload_turn_id(job)
    if slot is not None and turn_id is not None:
        get_pools().bind(slot, turn_id)

    parent_context = (
        extract_trace_context({"traceparent": job.traceparent}) if job.traceparent else None
    )
    actor = Actor(type="system", id=worker_id)
    started = _now()
    result = "failure"
    lease_lost = asyncio.Event()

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
            handler = get_handler(job.type)
            handler_task: asyncio.Task[None] | None = None
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                if handler is None:
                    raise LookupError(f"Обработчик типа задачи не зарегистрирован: {job.type}")
                handler_task = asyncio.create_task(_invoke_handler_isolated(handler, job))
                heartbeat_task = asyncio.create_task(
                    _heartbeat_loop(
                        job.id,
                        worker_id,
                        handler_task,
                        lease_lost,
                        turn_id=turn_id,
                    )
                )
                await handler_task
                # Фаза 3: свежая транзакция fenced-финализации успеха.
                async with session_scope() as fin_session:
                    updated = await mark_done(fin_session, job, worker_id=worker_id)
                if updated:
                    result = "success"
                else:
                    result = "lease_lost"
                    log.warning(
                        "job.fenced_finalization_skipped",
                        job_id=str(job.id),
                        job_type=job.type,
                        worker_id=worker_id,
                    )
            except asyncio.CancelledError:
                if lease_lost.is_set():
                    result = "lease_lost"
                    log.warning(
                        "job.cancelled_on_lease_lost",
                        job_id=str(job.id),
                        job_type=job.type,
                        worker_id=worker_id,
                    )
                else:
                    if handler_task is not None and not handler_task.done():
                        handler_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await handler_task
                    result = "cancelled"
                    raise
            except Exception as exc:
                retry = job.attempts < job.max_attempts
                # Фаза 3: свежая транзакция fenced-финализации отказа (после отката фазы 2).
                async with session_scope() as fin_session:
                    updated = await mark_failed(
                        fin_session,
                        job,
                        f"{type(exc).__name__}: {exc}",
                        retry=retry,
                        worker_id=worker_id,
                    )
                result = ("retry" if retry else "failure") if updated else "lease_lost"
                log.error(
                    "job.failed",
                    job_id=str(job.id),
                    job_type=job.type,
                    attempt=job.attempts,
                    retry=retry,
                    fenced_updated=updated,
                    error=str(exc),
                    exc_info=True,
                )
            finally:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await heartbeat_task
                duration = (_now() - started).total_seconds()
                record_background_job(job_type=job.type, result=result, duration=duration)
                log.info(
                    "job.finished",
                    job_id=str(job.id),
                    job_type=job.type,
                    result=result,
                    duration_ms=round(duration * 1000, 2),
                )


async def _heartbeat_loop(
    job_id: uuid.UUID,
    worker_id: str,
    handler_task: asyncio.Task[None],
    lease_lost: asyncio.Event,
    *,
    turn_id: uuid.UUID | None = None,
) -> None:
    """Защищённый цикл продления lease: при потере lease или серии сбоев отменяет обработчик."""

    settings = get_settings()
    interval = max(float(settings.worker_heartbeat_seconds), 0.05)
    consecutive_failures = 0

    while True:
        await asyncio.sleep(interval)
        try:
            async with session_scope() as session:
                alive = await heartbeat(
                    session, job_id=job_id, worker_id=worker_id, turn_id=turn_id
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            consecutive_failures += 1
            log.warning(
                "job.heartbeat_error",
                job_id=str(job_id),
                worker_id=worker_id,
                consecutive_failures=consecutive_failures,
                error=type(exc).__name__,
            )
            if consecutive_failures >= HEARTBEAT_MAX_CONSECUTIVE_FAILURES:
                lease_lost.set()
                if not handler_task.done():
                    handler_task.cancel()
                return
            continue

        consecutive_failures = 0
        if not alive:
            log.warning(
                "job.heartbeat_lease_lost",
                job_id=str(job_id),
                worker_id=worker_id,
            )
            lease_lost.set()
            if not handler_task.done():
                handler_task.cancel()
            return


async def ensure_periodic_jobs(session: AsyncSession, *, now: datetime | None = None) -> list[Job]:
    """Координированное планирование периодических задач через `periodic_schedules` (D11).

    Использует `SELECT ... FOR UPDATE SKIP LOCKED` на строках `periodic_schedules` и
    проверку отсутствия активной задачи для `singleton=true`, полностью исключая
    дублирование при любом числе реплик воркера и полные сканы `jobs`.
    """

    moment = now or _now()
    intervals = periodic_intervals()

    # 1. Идемпотентно регистрируем все периодические расписания.
    for job_type, interval in intervals.items():
        await session.execute(
            pg_insert(PeriodicSchedule)
            .values(
                job_type=job_type,
                queue=DEFAULT_QUEUE,
                interval_seconds=interval,
                next_run_at=moment,
                singleton=True,
                updated_at=moment,
            )
            .on_conflict_do_nothing(index_elements=[PeriodicSchedule.job_type])
        )

    # 2. Захватываем наступившие расписания через FOR UPDATE SKIP LOCKED (0 гонок между репликами).
    due_schedules = list(
        (
            await session.execute(
                select(PeriodicSchedule)
                .where(PeriodicSchedule.next_run_at <= moment)
                .order_by(PeriodicSchedule.next_run_at)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )

    enqueued: list[Job] = []
    for schedule in due_schedules:
        interval = intervals.get(schedule.job_type, schedule.interval_seconds)
        schedule.interval_seconds = interval
        schedule.next_run_at = moment + timedelta(seconds=interval)
        schedule.updated_at = moment

        if schedule.singleton:
            active_id = (
                await session.execute(
                    select(Job.id)
                    .where(
                        Job.type == schedule.job_type,
                        Job.status.in_((STATUS_QUEUED, STATUS_RUNNING)),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if active_id is not None:
                continue

        job = await enqueue(
            session,
            type=schedule.job_type,
            queue=schedule.queue,
            max_attempts=1,
        )
        schedule.last_job_id = job.id
        enqueued.append(job)

    await session.flush()
    return enqueued


async def cleanup_old_jobs(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    retention_days: int | None = None,
    now: datetime | None = None,
    batch_size: int = JOBS_CLEANUP_BATCH_SIZE,
) -> int:
    """Удаляет завершённые `jobs` старше срока хранения батчами по `<= 500` строк/tx (D11)."""

    settings = get_settings()
    days = retention_days if retention_days is not None else settings.worker_job_retention_days
    cutoff = (now or _now()) - timedelta(days=days)
    capped_batch = max(1, min(batch_size, JOBS_CLEANUP_BATCH_SIZE))
    factory = session_factory or get_session_factory()

    total_deleted = 0
    while True:
        async with factory() as session:
            result = await session.execute(
                text(
                    """
                    DELETE FROM jobs
                    WHERE id IN (
                        SELECT id
                        FROM jobs
                        WHERE status IN ('done', 'failed', 'dead_letter')
                          AND finished_at IS NOT NULL
                          AND finished_at < :cutoff
                        ORDER BY finished_at
                        LIMIT :batch
                    )
                    """
                ),
                {"cutoff": cutoff, "batch": capped_batch},
            )
            deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]
            await session.commit()
        total_deleted += deleted
        if deleted < capped_batch:
            break

    if total_deleted:
        log.info("jobs.cleanup_finished", deleted=total_deleted, cutoff=cutoff.isoformat())
    return total_deleted


async def claim_next(
    worker_id: str, *, queues: Sequence[str] = (DEFAULT_QUEUE,)
) -> uuid.UUID | None:
    """Берёт следующую задачу в короткой транзакции и возвращает её идентификатор."""

    async with session_scope() as session:
        job = await claim(session, worker_id=worker_id, queues=queues)
        return job.id if job is not None else None


async def run_claimed_job(
    job_id: uuid.UUID, worker_id: str, *, slot: TurnSlot | None = None
) -> None:
    """Исполняет взятую задачу: 3 короткие фазы, fenced lease и heartbeat."""

    await _run_handler(job_id, worker_id, slot=slot)


async def process_next(worker_id: str, *, queues: Sequence[str] = (DEFAULT_QUEUE,)) -> bool:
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


def _reap(running: set[asyncio.Task[None]]) -> None:
    """Убирает завершённые задачи пула и логирует неперехваченные исключения."""

    for task in [item for item in running if item.done()]:
        running.discard(task)
        if task.cancelled():
            continue
        error = task.exception()
        if error is not None:
            log.error("worker.job_crashed", error=str(error), exc_info=error)


async def _wait_slot(
    running: set[asyncio.Task[None]], *, stop: asyncio.Event, wait_seconds: float
) -> None:
    """Ждёт освобождения слота или сигнала остановки."""

    if not running:
        await _wait_stop(stop, wait_seconds)
        return
    stop_task = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait(
            running | {stop_task},
            timeout=wait_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if not stop_task.done():
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
    _reap(running)


async def _drain(
    running: set[asyncio.Task[None]], *, wait_seconds: float, label: str = "worker"
) -> None:
    """Дожидается активных задач в пределах окна shutdown; остальные отменяет."""

    if not running:
        return
    log.info(f"{label}.draining", pending=len(running), timeout_seconds=wait_seconds)
    _, pending = await asyncio.wait(running, timeout=wait_seconds)
    _reap(running)
    if not pending:
        return
    log.warning(f"{label}.drain_timeout", pending=len(pending))
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    running.difference_update(pending)


async def worker_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Цикл очереди `default`: периодический планировщик + ограниченная конкурентность."""

    settings = get_settings()
    concurrency = max(1, settings.worker_default_concurrency)
    running: set[asyncio.Task[None]] = set()
    log.info("worker.started", worker_id=worker_id, queue=DEFAULT_QUEUE, concurrency=concurrency)
    while not stop.is_set():
        _reap(running)
        try:
            async with session_scope() as session:
                await ensure_periodic_jobs(session)
        except Exception:
            log.exception("worker.periodic_jobs_failed", worker_id=worker_id)

        if len(running) >= concurrency:
            await _wait_slot(running, stop=stop, wait_seconds=settings.worker_poll_interval_seconds)
            continue

        if concurrency == 1:
            try:
                processed = await process_next(worker_id, queues=(DEFAULT_QUEUE,))
            except Exception:
                log.exception("worker.iteration_failed", worker_id=worker_id)
                processed = False
            if not processed:
                await _wait_stop(stop, settings.worker_poll_interval_seconds)
            continue

        try:
            job_id = await claim_next(worker_id, queues=(DEFAULT_QUEUE,))
        except Exception:
            log.exception("worker.claim_failed", worker_id=worker_id)
            job_id = None
        if job_id is None:
            await _wait_stop(stop, settings.worker_poll_interval_seconds)
            continue
        running.add(asyncio.create_task(run_claimed_job(job_id, worker_id)))

    await _drain(
        running, wait_seconds=settings.worker_shutdown_timeout_seconds, label="default_worker"
    )
    log.info("worker.stopped", worker_id=worker_id)


async def workflow_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Изолированный цикл очереди `workflow` со своей квотой конкурентности (D11)."""

    settings = get_settings()
    concurrency = max(1, settings.worker_workflow_concurrency)
    running: set[asyncio.Task[None]] = set()
    log.info(
        "workflow_worker.started",
        worker_id=worker_id,
        queue=WORKFLOW_QUEUE,
        concurrency=concurrency,
    )
    while not stop.is_set():
        _reap(running)
        if len(running) >= concurrency:
            await _wait_slot(running, stop=stop, wait_seconds=settings.worker_poll_interval_seconds)
            continue
        try:
            job_id = await claim_next(worker_id, queues=(WORKFLOW_QUEUE,))
        except Exception:
            log.exception("workflow_worker.claim_failed", worker_id=worker_id)
            job_id = None
        if job_id is None:
            await _wait_stop(stop, settings.worker_poll_interval_seconds)
            continue
        running.add(asyncio.create_task(run_claimed_job(job_id, worker_id)))

    await _drain(
        running, wait_seconds=settings.worker_shutdown_timeout_seconds, label="workflow_worker"
    )
    log.info("workflow_worker.stopped", worker_id=worker_id)


async def agent_loop(worker_id: str, stop: asyncio.Event) -> None:
    """Изолированный цикл очереди `agent` со своей квотой конкурентности (D1, D11)."""

    settings = get_settings()
    pools = get_pools()
    limit = pools.active_limit
    running: set[asyncio.Task[None]] = set()
    log.info(
        "agent_worker.started",
        worker_id=worker_id,
        queue=AGENT_QUEUE,
        max_concurrent_turns=limit,
        max_concurrent_waiting_turns=pools.waiting_limit,
    )
    while not stop.is_set():
        _reap(running)
        slot = await pools.try_reserve_active()
        if slot is None:
            await _wait_slot(running, stop=stop, wait_seconds=settings.worker_poll_interval_seconds)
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

    await _drain(
        running, wait_seconds=settings.worker_shutdown_timeout_seconds, label="agent_worker"
    )
    log.info("agent_worker.stopped", worker_id=worker_id)
