"""Регистрация встроенных обработчиков фоновых задач."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.agent.runtime import execute_turn
from app.agent.stream import CLEANUP_STREAM_JOB, purge_expired
from app.agent.turns import RUN_TURN_JOB
from app.core.config import get_settings
from app.core.logging import get_logger
from app.events.projections import (
    catch_up,
    rebuild,
    register_projection,
    registered_projections,
    workspace_activity_projection,
)
from app.events.retention import apply_retention
from app.tools.approvals import cancel_pending_approvals
from app.tools.executor import cancel_open_tool_calls
from app.tools.models import SandboxRun
from app.tools.sandbox.cleanup import REASON_ORPHANED, cleanup_orphaned_sandboxes
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.wiring import turn_wiring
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
    соединение пула не должно простаивать всё это время. Сборка хода (`app.tools.wiring`)
    даёт реестр тулзов и исполнитель; её контекст закрывает песочницу и транспорты MCP
    в любом исходе хода, в том числе когда исполнитель не был создан (D1, D5).
    """

    turn_id = uuid.UUID(str(job.payload["turn_id"]))
    job_id = job.id
    attempt = job.attempts
    await session.commit()
    async with turn_wiring(turn_id=turn_id) as wiring:
        if wiring is None:
            await execute_turn(turn_id=turn_id, job_id=job_id, attempt=attempt)
            return
        await execute_turn(
            turn_id=turn_id,
            job_id=job_id,
            attempt=attempt,
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
        )


async def cleanup_stream_handler(session: AsyncSession, _: Job) -> None:
    """Удаляет события потока сессий, срок хранения которых истёк (D2)."""

    deleted = await purge_expired(session)
    log.info("agent.stream_cleanup_job", deleted=deleted)


async def sandbox_cleanup_handler(session: AsyncSession, _: Job) -> None:
    """Убирает осиротевшие песочницы: контейнеры и рабочие копии (D17).

    Задача периодическая (раз в час): песочница, оставшаяся после падения воркера,
    не должна жить вечно. Транзакцию коммитит обработчик: состояние записи и
    событие sandbox.run_stopped публикуются вместе.
    """

    settings = get_settings()
    driver = DockerSandboxDriver(
        output_max_bytes=settings.sandbox_output_max_bytes,
        sandbox_root=settings.sandbox_root,
        host_root=settings.sandbox_host_root,
    )
    moment = datetime.now(UTC)
    result = await cleanup_orphaned_sandboxes(session, driver=driver, now=moment)
    cancelled = await cancel_lost_turn_calls(session, now=moment)
    await session.commit()
    log.info(
        "sandbox.cleanup_job",
        runs_stopped=result.runs_stopped,
        containers_removed=result.containers_removed,
        workspaces_removed=result.workspaces_removed,
        cancelled=cancelled,
    )


async def cancel_lost_turn_calls(session: AsyncSession, *, now: datetime) -> int:
    """Отменяет открытые вызовы и запросы approval ходов с потерянным исполнителем (D17).

    Ход, чей воркер пал, остаётся в состоянии выполнения: его вызовы тулзов и
    ожидающие запросы подтверждения переводятся в отмену, чтобы никто не ждал
    решения, которого не будет.
    """

    runs = list(
        (
            await session.execute(
                select(SandboxRun).where(
                    SandboxRun.reason == REASON_ORPHANED,
                    SandboxRun.finished_at >= now,
                )
            )
        )
        .scalars()
        .all()
    )
    cancelled = 0
    for run in runs:
        workspace_id = await session.scalar(
            select(AgentSession.workspace_id).where(AgentSession.id == run.session_id)
        )
        if workspace_id is None:
            continue
        cancelled += await cancel_open_tool_calls(
            session, workspace_id=workspace_id, turn_id=run.turn_id, now=now
        )
        cancelled += await cancel_pending_approvals(
            session, workspace_id=workspace_id, turn_id=run.turn_id, now=now
        )
    return cancelled


register_handler("noop", noop_handler)
register_handler(RUN_TURN_JOB, run_turn_handler)
register_handler(CLEANUP_STREAM_JOB, cleanup_stream_handler)
register_handler("projection.catch_up", projection_catch_up_handler)
register_handler("projection.rebuild", projection_rebuild_handler)
register_handler("event_log.apply_retention", retention_handler)
register_handler("sandbox.cleanup", sandbox_cleanup_handler)
