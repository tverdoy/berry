"""Регистрация встроенных обработчиков фоновых задач."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import execute_turn, fail_interrupted_turn, recover_expired_turns
from app.agent.stream import CLEANUP_STREAM_JOB, purge_expired
from app.agent.turns import FINAL_STATUSES as TURN_FINAL_STATUSES
from app.agent.turns import RESUME_TURN_JOB, RUN_TURN_JOB
from app.bootstrap import turn_wiring
from app.coo.analysis import (
    ANALYSIS_JOB,
    ANALYSIS_PROJECT_JOB,
    enqueue_project_analyses,
    finalize_analysis_by_turn,
    run_analysis,
)
from app.coo.contracts import TRIGGER_PERIODIC
from app.coo.projection import coo_metrics_projection
from app.core.config import get_settings
from app.core.db import get_session_factory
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
from app.identity.rate_limit import cleanup_attempts
from app.observability.metrics import record_migrations_pending, refresh_ops_metrics_from_db
from app.office.approvals import cancel_pending_approvals
from app.office.models import Approval
from app.office.questions import cancel_pending_questions
from app.tools.contracts import (
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
)
from app.tools.executor import cancel_open_tool_calls
from app.tools.models import AgentToolCall, SandboxRun
from app.tools.sandbox.cleanup import (
    REASON_ORPHANED,
    cleanup_orphaned_sandboxes_detached,
)
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver, check_sandbox_daemon
from app.worker.migrations_check import pending_migrations
from app.worker.models import Job
from app.worker.queue import (
    CLEANUP_ATTEMPTS_JOB,
    GIT_SYNC_PR_JOB,
    JOBS_CLEANUP_JOB,
    cleanup_old_jobs,
    register_dead_letter_hook,
    register_handler,
)
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
)
from app.workflow.engine import (
    EXECUTION_CANCEL_JOB,
    EXECUTION_RUN_NODE_JOB,
    EXECUTION_TICK_JOB,
    LEGACY_WORKFLOW_ADVANCE_JOB,
    LEGACY_WORKFLOW_CANCEL_JOB,
    LEGACY_WORKFLOW_NODE_JOB,
    enqueue_tick,
    execution_cancel_handler,
    execution_run_node_handler,
    execution_tick_handler,
    finish_attempt_by_turn,
)
from app.workflow.models import ExecutionRun, NodeExecution
from app.workflow.recover import (
    LEGACY_RECOVER_JOB,
    RECOVER_JOB,
    execution_recover_handler,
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
    worker_id = job.lease_owner
    if session.in_transaction():
        await session.commit()
    async with turn_wiring(turn_id=turn_id) as wiring:
        if wiring is None:
            result = await execute_turn(
                turn_id=turn_id, job_id=job_id, attempt=attempt, worker_id=worker_id
            )
        else:
            result = await execute_turn(
                turn_id=turn_id,
                job_id=job_id,
                attempt=attempt,
                worker_id=worker_id,
                registry=wiring.registry,
                executor_factory=wiring.executor_factory,
                system_prompt=wiring.system_prompt,
            )
    # Если это возобновлённый (`agent.resume_turn`) ход узла DAG, сразу закрываем узел и ставим тик.
    if result in TURN_FINAL_STATUSES:
        factory = get_session_factory()
        async with factory() as sync_session:
            execution = (
                await sync_session.execute(
                    select(NodeExecution)
                    .where(
                        NodeExecution.turn_id == turn_id,
                        NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if execution is not None:
                run = await sync_session.get(ExecutionRun, execution.run_id)
                if run is not None:
                    await finish_attempt_by_turn(sync_session, run=run, attempt=execution)
                    await enqueue_tick(sync_session, run=run, task_id=run.task_id)
                    await sync_session.commit()
            # Асинхронное обновление статуса `CooAnalysis` по завершению хода ретроспективы (D12).
            turn_row = await sync_session.get(AgentTurn, turn_id)
            finalized = await finalize_analysis_by_turn(
                sync_session,
                turn_id=turn_id,
                succeeded=(result == TURN_SUCCEEDED),
                error_code=turn_row.error_code if turn_row is not None else None,
            )
            if finalized is not None:
                await sync_session.commit()


async def cleanup_stream_handler(session: AsyncSession, _: Job) -> None:
    """Удаляет события потока сессий, срок хранения которых истёк (D2)."""

    deleted = await purge_expired(session)
    log.info("agent.stream_cleanup_job", deleted=deleted)


async def sandbox_cleanup_handler(session: AsyncSession, _: Job) -> None:
    """Убирает осиротевшие песочницы вне транзакции БД (D11, D17).

    Docker и файловый I/O выполняются без удержания соединения БД: короткие транзакции
    открываются только для выборки кандидатов и последующей фиксации статуса.
    """

    if session.in_transaction():
        await session.commit()
    settings = get_settings()
    driver = DockerSandboxDriver(
        output_max_bytes=settings.sandbox_output_max_bytes,
        sandbox_root=settings.sandbox_root,
        host_root=settings.sandbox_host_root,
        daemon=sandbox_daemon(settings),
    )
    moment = datetime.now(UTC)
    factory = get_session_factory()
    result = await cleanup_orphaned_sandboxes_detached(
        session_factory=factory, driver=driver, now=moment
    )
    async with factory() as cleanup_session:
        recovered_turns = await recover_expired_turns(cleanup_session, now=moment)
        cancelled = await cancel_lost_turn_calls(cleanup_session, now=moment)
        await cleanup_session.commit()
    log.info(
        "sandbox.cleanup_job",
        runs_stopped=result.runs_stopped,
        containers_removed=result.containers_removed,
        workspaces_removed=result.workspaces_removed,
        recovered_turns=recovered_turns,
        cancelled=cancelled,
    )


async def cleanup_attempts_handler(session: AsyncSession, _: Job) -> None:
    """Очищает устаревшие записи попыток входа (D9, D11)."""

    deleted = await cleanup_attempts(session)
    log.info("identity.cleanup_attempts_job", deleted=deleted)


async def jobs_cleanup_handler(session: AsyncSession, _: Job) -> None:
    """Батчево очищает завершённые фоновые задачи старше срока хранения (D11)."""

    if session.in_transaction():
        await session.commit()
    deleted = await cleanup_old_jobs()
    log.info("worker.jobs_cleanup_job", deleted=deleted)


async def git_sync_pr_status_handler(session: AsyncSession, _: Job) -> None:
    """Периодическая синхронизация статусов открытых PR/CI вне транзакции БД (D5, D11)."""

    from app.identity.models import Project
    from app.tools.git.providers import build_git_provider
    from app.tools.git.pull_requests import PULL_REQUEST_OPEN, update_pull_request_sync
    from app.tools.models import ProjectRepository, PullRequest
    from app.tools.sandbox.git import repository_config

    if session.in_transaction():
        await session.commit()

    factory = get_session_factory()
    # Фаза 1: короткое чтение открытых PR и настроек репозиториев.
    candidates: list[tuple[uuid.UUID, uuid.UUID | None, int, str, Any]] = []
    async with factory() as read_session:
        open_prs = list(
            (
                await read_session.execute(
                    select(PullRequest)
                    .where(PullRequest.status == PULL_REQUEST_OPEN, PullRequest.number.is_not(None))
                    .limit(50)
                )
            )
            .scalars()
            .all()
        )
        repo_cache: dict[uuid.UUID, Any] = {}
        ws_cache: dict[uuid.UUID, uuid.UUID | None] = {}
        for pr in open_prs:
            if pr.number is None:
                continue
            if pr.project_id not in repo_cache:
                repo_row = (
                    await read_session.execute(
                        select(ProjectRepository).where(
                            ProjectRepository.project_id == pr.project_id
                        )
                    )
                ).scalar_one_or_none()
                repo_cache[pr.project_id] = (
                    repository_config(repo_row) if repo_row is not None else None
                )
                proj = await read_session.get(Project, pr.project_id)
                ws_cache[pr.project_id] = proj.workspace_id if proj is not None else None
            cfg = repo_cache[pr.project_id]
            if cfg is not None:
                candidates.append((pr.id, ws_cache[pr.project_id], pr.number, pr.repository, cfg))

    if not candidates:
        return

    # Фаза 2: опрос внешних git-провайдеров полностью вне транзакции БД.
    updates: list[tuple[uuid.UUID, uuid.UUID | None, Any]] = []
    for pr_id, ws_id, pr_number, repo_slug, cfg in candidates:
        try:
            provider = build_git_provider(cfg.provider, api_base_url=cfg.api_base_url)
            sync_data = await provider.fetch_pull_request_status(
                repository=repo_slug, number=pr_number, token=cfg.token
            )
            updates.append((pr_id, ws_id, sync_data))
        except Exception as exc:
            log.warning(
                "git.sync_pr_status_error",
                pr_id=str(pr_id),
                provider=cfg.provider,
                error=type(exc).__name__,
            )

    if not updates:
        return

    # Фаза 3: короткая фиксация обновлённых статусов и публикация событий.
    updated_count = 0
    async with factory() as write_session:
        for pr_id, ws_id, sync_data in updates:
            row = await write_session.get(PullRequest, pr_id)
            if row is None:
                continue
            if await update_pull_request_sync(
                write_session,
                row=row,
                workspace_id=ws_id,
                status=sync_data.status,
                ci_status=sync_data.ci_status,
                review_summary=sync_data.review_summary,
            ):
                updated_count += 1
        await write_session.commit()
    log.info("git.sync_pr_status_finished", checked=len(candidates), updated=updated_count)


async def _dead_letter_turn_hook(session: AsyncSession, job: Job) -> None:
    """Финализирует осиротевший `AgentTurn` при переводе задачи `agent.run_turn` в `dead_letter`."""

    raw_turn_id = job.payload.get("turn_id")
    if not raw_turn_id:
        return
    try:
        turn_id = uuid.UUID(str(raw_turn_id))
    except ValueError:
        return
    turn = await session.get(AgentTurn, turn_id)
    if turn is None or turn.status not in (TURN_QUEUED, TURN_RUNNING, TURN_WAITING_HUMAN):
        return
    now = datetime.now(UTC)
    await fail_interrupted_turn(session, turn=turn)

    agent_session = await session.get(AgentSession, turn.session_id)
    if agent_session is not None:
        await cancel_open_tool_calls(
            session, workspace_id=agent_session.workspace_id, turn_id=turn.id, now=now
        )
        await cancel_pending_approvals(
            session, workspace_id=agent_session.workspace_id, turn_id=turn.id, now=now
        )
        await cancel_pending_questions(session, turn_id=turn.id)
    await finalize_analysis_by_turn(
        session,
        turn_id=turn.id,
        succeeded=False,
        error_code="dead_letter",
    )


async def _dead_letter_workflow_node_hook(session: AsyncSession, job: Job) -> None:
    """Финализирует `NodeExecution` при переводе `execution.run_node` в `dead_letter`."""

    raw_exec_id = job.payload.get("execution_id") or job.payload.get("attempt_id")
    if not raw_exec_id:
        return
    try:
        execution_id = uuid.UUID(str(raw_exec_id))
    except ValueError:
        return
    execution = await session.get(NodeExecution, execution_id)
    if execution is None or execution.status not in (ATTEMPT_QUEUED, ATTEMPT_RUNNING):
        return
    now = datetime.now(UTC)
    execution.status = ATTEMPT_FAILED
    execution.error_code = "executor_lost"
    execution.lease_owner = None
    execution.lease_expires_at = None
    execution.finished_at = now
    await session.flush()

    if execution.turn_id is not None:
        turn = await session.get(AgentTurn, execution.turn_id)
        if turn is not None and turn.status in (TURN_QUEUED, TURN_RUNNING):
            await fail_interrupted_turn(session, turn=turn)
            agent_session = await session.get(AgentSession, turn.session_id)
            if agent_session is not None:
                await cancel_open_tool_calls(
                    session, workspace_id=agent_session.workspace_id, turn_id=turn.id, now=now
                )
                await cancel_pending_approvals(
                    session, workspace_id=agent_session.workspace_id, turn_id=turn.id, now=now
                )
                await cancel_pending_questions(session, turn_id=turn.id)

    run = await session.get(ExecutionRun, execution.run_id)
    if run is not None:
        await enqueue_tick(session, run=run, task_id=run.task_id)


async def sandbox_daemon_check_handler(session: AsyncSession, _: Job) -> None:
    """Проверяет демон песочницы периодически вне транзакции БД (D7, D11).

    Задача периодическая (раз в минуту): недоступность демона обнаруживается
    без первого обращения к песочнице. Отказ проверки не поднимает задачу:
    тулзы песочницы отвечают кодом `sandbox_unavailable`.
    """

    if session.in_transaction():
        await session.commit()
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
    await refresh_ops_metrics_from_db(session)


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
        cancelled += await cancel_pending_questions(session, turn_id=turn_id)
    return cancelled


async def _lost_turn_ids(session: AsyncSession, *, now: datetime) -> list[uuid.UUID]:
    """Ходы, чьи открытые вызовы и запросы подтверждения никто не закроет."""

    open_calls = (
        select(AgentToolCall.turn_id)
        .join(AgentTurn, AgentTurn.id == AgentToolCall.turn_id)
        .where(
            AgentToolCall.status.in_((TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING)),
            AgentTurn.status.notin_((TURN_RUNNING, "waiting_human")),
        )
    )
    # Выбирается идентификатор хода, а не `Approval.turn_id`: безмодельные подтверждения
    # `human_approval` (turn_id IS NULL) и ходы в durable `waiting_human` не отменяются (D4, D7).
    pending_approvals = (
        select(AgentTurn.id)
        .join(Approval, Approval.turn_id == AgentTurn.id)
        .where(
            Approval.status == APPROVAL_PENDING,
            AgentTurn.status.notin_((TURN_RUNNING, "waiting_human")),
        )
    )
    orphaned_runs = select(SandboxRun.turn_id).where(
        SandboxRun.reason == REASON_ORPHANED,
        SandboxRun.finished_at >= now,
    )
    result = await session.execute(union(open_calls, pending_approvals, orphaned_runs))
    return [row[0] for row in result.all()]


async def coo_analyze_handler(session: AsyncSession, _: Job) -> None:
    """Периодический планировщик анализа: ставит отдельные задачи `coo.analyze_project` (D12)."""

    queued = await enqueue_project_analyses(session)
    await session.commit()
    log.info("coo.analyze_dispatch_job", projects_queued=queued)


async def coo_analyze_project_handler(session: AsyncSession, job: Job) -> None:
    """Анализ одного проекта в отдельной изолированной фоновой задаче (v2, D12)."""

    workspace_id = uuid.UUID(str(job.payload["workspace_id"]))
    project_id = uuid.UUID(str(job.payload["project_id"]))
    trigger = str(job.payload.get("trigger") or TRIGGER_PERIODIC)
    outcome = await run_analysis(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=trigger,
    )
    await session.commit()
    log.info(
        "coo.analyze_project_job",
        project_id=str(project_id),
        analysis_id=str(outcome.analysis.id),
        status=outcome.analysis.status,
        findings=len(outcome.findings),
        blocked_by_lag=outcome.blocked_by_lag,
    )


register_handler("noop", noop_handler)
register_handler(RUN_TURN_JOB, run_turn_handler)
register_handler(RESUME_TURN_JOB, run_turn_handler)
register_handler(CLEANUP_STREAM_JOB, cleanup_stream_handler)
register_handler("projection.catch_up", projection_catch_up_handler)
register_handler("projection.rebuild", projection_rebuild_handler)
register_handler("event_log.apply_retention", retention_handler)
register_handler(ENSURE_PARTITIONS_JOB, ensure_partitions_handler)
register_handler(CLEANUP_ATTEMPTS_JOB, cleanup_attempts_handler)
register_handler(JOBS_CLEANUP_JOB, jobs_cleanup_handler)
register_handler(GIT_SYNC_PR_JOB, git_sync_pr_status_handler)
register_handler("sandbox.cleanup", sandbox_cleanup_handler)
register_handler("sandbox.daemon_check", sandbox_daemon_check_handler)
register_handler("worker.migration_check", migration_check_handler)
register_handler(RECOVER_JOB, execution_recover_handler)
register_handler(LEGACY_RECOVER_JOB, execution_recover_handler)
register_handler(EXECUTION_RUN_NODE_JOB, execution_run_node_handler)
register_handler(LEGACY_WORKFLOW_NODE_JOB, execution_run_node_handler)
register_handler(EXECUTION_TICK_JOB, execution_tick_handler)
register_handler(LEGACY_WORKFLOW_ADVANCE_JOB, execution_tick_handler)
register_handler(EXECUTION_CANCEL_JOB, execution_cancel_handler)
register_handler(LEGACY_WORKFLOW_CANCEL_JOB, execution_cancel_handler)
register_handler(ANALYSIS_JOB, coo_analyze_handler)
register_handler(ANALYSIS_PROJECT_JOB, coo_analyze_project_handler)
register_dead_letter_hook(RUN_TURN_JOB, _dead_letter_turn_hook)
register_dead_letter_hook(RESUME_TURN_JOB, _dead_letter_turn_hook)
register_dead_letter_hook(EXECUTION_RUN_NODE_JOB, _dead_letter_workflow_node_hook)
register_dead_letter_hook(LEGACY_WORKFLOW_NODE_JOB, _dead_letter_workflow_node_hook)
