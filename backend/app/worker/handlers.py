"""Регистрация встроенных обработчиков фоновых задач."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import TURN_RUNNING, AgentSession, AgentTurn
from app.agent.runtime import execute_turn
from app.agent.stream import CLEANUP_STREAM_JOB, purge_expired
from app.agent.turns import RUN_TURN_JOB
from app.coo.analysis import ANALYSIS_JOB, analyze_projects
from app.coo.projection import coo_metrics_projection
from app.core.config import get_settings
from app.core.logging import get_logger
from app.events.partitions import ENSURE_PARTITIONS_JOB, ensure_event_partitions
from app.events.projections import (
    catch_up,
    rebuild,
    register_projection,
    registered_projections,
    workspace_activity_projection,
)
from app.events.retention import apply_retention
from app.observability.metrics import record_migrations_pending
from app.office.approvals import cancel_pending_approvals
from app.office.models import Approval
from app.office.recover import RECOVER_JOB, recover_steps
from app.office.runner import close_step_turn, start_step_turn, step_turn_span
from app.tools.contracts import (
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
)
from app.tools.executor import cancel_open_tool_calls
from app.tools.models import AgentToolCall, SandboxRun
from app.tools.sandbox.cleanup import REASON_ORPHANED, cleanup_orphaned_sandboxes
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver, check_sandbox_daemon
from app.tools.wiring import turn_wiring
from app.worker.migrations_check import pending_migrations
from app.worker.models import Job
from app.worker.queue import register_handler
from app.workflow import recover as workflow_recover  # noqa: F401 - регистрация обработчика
from app.workflow.engine import (
    WORKFLOW_ADVANCE_JOB,
    WORKFLOW_NODE_JOB,
    workflow_advance_handler,
    workflow_node_handler,
)

log = get_logger(__name__)

register_projection(workspace_activity_projection)
register_projection(coo_metrics_projection)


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
    """Применяет политику удержания event log через DETACH PARTITION CONCURRENTLY."""

    result = await apply_retention(session)
    log.info(
        "event_log.retention_job",
        deleted=result.deleted,
        detached_partitions=len(result.detached_partitions),
        protected_by_projections=result.protected_by_projections,
    )


async def ensure_partitions_handler(session: AsyncSession, _: Job) -> None:
    """Заблаговременно создаёт будущие месячные партиции журнала событий."""

    created = await ensure_event_partitions(session, months_back=0, months_ahead=3)
    log.info("event_log.ensure_partitions_job", created_count=len(created))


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
    # Ход шага задачи: шаг переходит в running, исполняется в спане office.step и
    # закрывается по итогу хода. Сбой исполнителя шаг не закрывает: это делает
    # периодическая задача office.recover (D3, D11, D15).
    async with step_turn_span(turn_id=turn_id):
        await start_step_turn(turn_id=turn_id)
        async with turn_wiring(turn_id=turn_id) as wiring:
            if wiring is None:
                await execute_turn(turn_id=turn_id, job_id=job_id, attempt=attempt)
            else:
                await execute_turn(
                    turn_id=turn_id,
                    job_id=job_id,
                    attempt=attempt,
                    registry=wiring.registry,
                    executor_factory=wiring.executor_factory,
                    system_prompt=wiring.system_prompt,
                )
        await close_step_turn(turn_id=turn_id)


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
        daemon=sandbox_daemon(settings),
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


async def sandbox_daemon_check_handler(_: AsyncSession, __: Job) -> None:
    """Проверяет демон песочницы периодически: результат в логе и метриках (D7).

    Задача периодическая (раз в минуту): недоступность демона обнаруживается
    без первого обращения к песочнице. Отказ проверки не поднимает задачу:
    тулзы песочницы отвечают кодом `sandbox_unavailable`.
    """

    await check_sandbox_daemon(get_settings())


async def migration_check_handler(session: AsyncSession, _: Job) -> None:
    """Проверяет отставание схемы базы от ожидаемой ревизии миграций (D8).

    Задача периодическая (раз в минуту): расхождение схемы и кода видно по метрике
    и алерту, а не только по неуспешному readiness.
    """

    try:
        pending = await pending_migrations(session)
    except Exception:
        log.exception("worker.migration_check_failed")
        return
    record_migrations_pending(pending)


async def cancel_lost_turn_calls(session: AsyncSession, *, now: datetime) -> int:
    """Отменяет открытые вызовы и запросы approval ходов с потерянным исполнителем (D17).

    Ход, чей воркер пал, уже не дождётся решения: его вызовы тулзов и ожидающие
    запросы подтверждения переводятся в отмену, чтобы никто не ждал ответа, которого
    не будет. Песочница создаётся лениво, поэтому у хода, потерянного на ожидании
    подтверждения, записи песочницы может не быть: отбор идёт по завершённым ходам с
    открытыми вызовами и запросами и по осиротевшим песочницам.
    """

    cancelled = 0
    for turn_id in await _lost_turn_ids(session, now=now):
        workspace_id = await session.scalar(
            select(AgentSession.workspace_id)
            .join(AgentTurn, AgentTurn.session_id == AgentSession.id)
            .where(AgentTurn.id == turn_id)
        )
        if workspace_id is None:
            continue
        cancelled += await cancel_open_tool_calls(
            session, workspace_id=workspace_id, turn_id=turn_id, now=now
        )
        cancelled += await cancel_pending_approvals(
            session, workspace_id=workspace_id, turn_id=turn_id, now=now
        )
    return cancelled


async def _lost_turn_ids(session: AsyncSession, *, now: datetime) -> list[uuid.UUID]:
    """Ходы, чьи открытые вызовы и запросы подтверждения никто не закроет."""

    open_calls = (
        select(AgentToolCall.turn_id)
        .join(AgentTurn, AgentTurn.id == AgentToolCall.turn_id)
        .where(
            AgentToolCall.status.in_((TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING)),
            AgentTurn.status != TURN_RUNNING,
        )
    )
    # Выбирается идентификатор хода, а не `Approval.turn_id`: у подтверждения версии плана
    # хода может не быть, а внутреннее соединение такие строки отбрасывает (D7).
    pending_approvals = (
        select(AgentTurn.id)
        .join(Approval, Approval.turn_id == AgentTurn.id)
        .where(Approval.status == APPROVAL_PENDING, AgentTurn.status != TURN_RUNNING)
    )
    orphaned_runs = select(SandboxRun.turn_id).where(
        SandboxRun.reason == REASON_ORPHANED,
        SandboxRun.finished_at >= now,
    )
    result = await session.execute(union(open_calls, pending_approvals, orphaned_runs))
    return [row[0] for row in result.all()]


async def office_recover_handler(session: AsyncSession, _: Job) -> None:
    """Закрывает шаги, чей ход завершён или потерял исполнителя (D15).

    Задача периодическая (раз в минуту): шаг, оставшийся активным после падения воркера,
    не должен держать задачу без движения. Транзакцию коммитит обработчик: состояние
    шага, события и уведомление о блокировке публикуются вместе.
    """

    recovered = await recover_steps(session)
    await session.commit()
    log.info("office.recover_job", recovered=recovered)


async def coo_analyze_handler(session: AsyncSession, _: Job) -> None:
    """Периодический анализ COO по проектам с работой в окне (D11).

    Задача периодическая (раз в `BERRY_COO_ANALYSIS_INTERVAL_SECONDS`): COO работает сам,
    без запроса человека. Транзакцию коммитит обработчик: состояние анализов, находки и
    события журнала публикуются вместе.
    """

    outcomes = await analyze_projects(session)
    await session.commit()
    log.info(
        "coo.analyze_job",
        analyses=len(outcomes),
        findings=sum(len(outcome.findings) for outcome in outcomes),
    )


register_handler("noop", noop_handler)
register_handler(RUN_TURN_JOB, run_turn_handler)
register_handler(CLEANUP_STREAM_JOB, cleanup_stream_handler)
register_handler("projection.catch_up", projection_catch_up_handler)
register_handler("projection.rebuild", projection_rebuild_handler)
register_handler("event_log.apply_retention", retention_handler)
register_handler(ENSURE_PARTITIONS_JOB, ensure_partitions_handler)
register_handler("sandbox.cleanup", sandbox_cleanup_handler)
register_handler("sandbox.daemon_check", sandbox_daemon_check_handler)
register_handler("worker.migration_check", migration_check_handler)
register_handler(RECOVER_JOB, office_recover_handler)
register_handler(WORKFLOW_NODE_JOB, workflow_node_handler)
register_handler(WORKFLOW_ADVANCE_JOB, workflow_advance_handler)
register_handler(ANALYSIS_JOB, coo_analyze_handler)
