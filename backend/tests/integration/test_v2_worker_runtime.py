"""Интеграционные тесты Worker Runtime v2, планировщика и гигиены Postgres (Group 3, D11)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.agent.connection import ConnectionCheck
from app.agent.models import (
    SESSION_ACTIVE,
    TURN_FAILED,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import WORKER_INTERRUPTED_CODE
from app.agent.turns import RUN_TURN_JOB
from app.core.config import get_settings
from app.core.db import get_engine
from app.office.models import Approval
from app.tools.contracts import (
    APPROVAL_PENDING,
    TOOL_CALL_RUNNING,
    TOOL_KIND_BUILTIN,
)
from app.tools.mcp.service import McpToolService
from app.tools.models import AgentToolCall, McpServer, SandboxRun
from app.tools.sandbox.cleanup import cleanup_orphaned_sandboxes_detached
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков и хуков
from app.worker.handlers import sandbox_daemon_check_handler
from app.worker.models import (
    STATUS_DEAD_LETTER,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Job,
    PeriodicSchedule,
)
from app.worker.queue import (
    CLEANUP_ATTEMPTS_JOB,
    DEFAULT_QUEUE,
    GIT_SYNC_PR_JOB,
    JOBS_CLEANUP_JOB,
    WORKFLOW_QUEUE,
    claim,
    claim_next,
    cleanup_old_jobs,
    enqueue,
    ensure_periodic_jobs,
    heartbeat,
    make_worker_id,
    mark_done,
    mark_failed,
    periodic_intervals,
    process_next,
    register_handler,
    resolve_worker_id,
    run_claimed_job,
    workflow_loop,
)
from prometheus_client import REGISTRY
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import ClientFactory, create_team, csrf_headers


async def _idle_in_transaction_count(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Количество соединений к БД в `idle in transaction` (исключая собственный запрос)."""

    async with session_factory() as probe:
        result = await probe.execute(
            text(
                """
                SELECT count(*)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND pid <> pg_backend_pid()
                  AND state = 'idle in transaction'
                """
            )
        )
        return int(result.scalar_one())


async def test_poison_pill_job_dead_lettered_and_turn_hook_finalizes_orphan(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача с исчерпанными попытками и истёкшим lease уходит в dead_letter с хуком хода (3.1)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Poison-pill сессия",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()

    now = datetime.now(UTC)
    turn = AgentTurn(
        session_id=agent_session.id,
        status=TURN_RUNNING,
        lease_owner="dead-worker-1",
        lease_expires_at=now - timedelta(minutes=5),
    )
    db_session.add(turn)
    await db_session.flush()

    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="shell_exec",
        kind=TOOL_KIND_BUILTIN,
        arguments={"command": "echo hi"},
        status=TOOL_CALL_RUNNING,
    )
    db_session.add(call)
    await db_session.flush()

    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "echo hi"},
        status=APPROVAL_PENDING,
        expires_at=now + timedelta(minutes=10),
    )
    db_session.add(approval)

    poison_job = Job(
        type=RUN_TURN_JOB,
        payload={"turn_id": str(turn.id)},
        queue="agent",
        status=STATUS_RUNNING,
        attempts=1,
        max_attempts=1,
        lease_owner="dead-worker-1",
        lease_expires_at=now - timedelta(minutes=5),
    )
    db_session.add(poison_job)
    await db_session.commit()

    before_metric = (
        REGISTRY.get_sample_value("worker_dead_letter_jobs_total", {"type": RUN_TURN_JOB}) or 0.0
    )

    async with session_factory() as claim_session:
        claimed = await claim(claim_session, worker_id="healthy-worker", queues=("agent",))
        await claim_session.commit()

    assert claimed is None
    after_metric = (
        REGISTRY.get_sample_value("worker_dead_letter_jobs_total", {"type": RUN_TURN_JOB}) or 0.0
    )
    assert after_metric == before_metric + 1

    async with session_factory() as check:
        stored_job = await check.get(Job, poison_job.id)
        stored_turn = await check.get(AgentTurn, turn.id)
        stored_call = await check.get(AgentToolCall, call.id)
        stored_approval = await check.get(Approval, approval.id)

    assert stored_job is not None
    assert stored_job.status == STATUS_DEAD_LETTER
    assert stored_job.lease_owner is None
    assert stored_job.finished_at is not None
    assert stored_turn is not None
    assert stored_turn.status == TURN_FAILED
    assert stored_turn.error_code == WORKER_INTERRUPTED_CODE
    assert stored_turn.lease_owner is None
    assert stored_call is not None
    assert stored_call.status == "cancelled"
    assert stored_approval is not None
    assert stored_approval.status == "cancelled"

    # Повторный claim не зацикливается на poison-pill задаче.
    async with session_factory() as second_claim:
        assert await claim(second_claim, worker_id="healthy-worker", queues=("agent",)) is None
        await second_claim.commit()


async def test_handler_db_error_rolls_back_and_phase3_finalizes_cleanly(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
) -> None:
    """Ошибка БД в обработчике откатывает фазу 2, а фаза 3 чисто фиксирует отказ (3.1)."""

    job_type = f"test.db_fail.{uuid.uuid4().hex[:8]}"

    async def broken_db_handler(session: AsyncSession, _job: Job) -> None:
        # Деление на ноль переводит текущую транзакцию Postgres в состояние aborted.
        await session.execute(text("SELECT 1 / 0"))

    register_handler(job_type, broken_db_handler)

    job = await enqueue(db_session, type=job_type, max_attempts=1)
    await db_session.commit()
    job_id = job.id

    assert await process_next("worker-db-err") is True

    async with session_factory() as check:
        stored = await check.get(Job, job_id)
    assert stored is not None
    assert stored.status == STATUS_FAILED
    assert stored.finished_at is not None
    assert stored.lease_owner is None
    assert stored.last_error is not None
    assert "division by zero" in stored.last_error.lower()


def test_unique_per_process_worker_id() -> None:
    """Генератор worker_id создаёт уникальные идентификаторы процесса (3.2)."""

    first = make_worker_id()
    second = make_worker_id()
    assert first != second
    assert first.count("-") >= 2

    settings = get_settings()
    custom = settings.model_copy(update={"worker_id": "custom-worker-42"})
    assert resolve_worker_id(custom) == "custom-worker-42"

    auto = settings.model_copy(update={"worker_id": None})
    generated = resolve_worker_id(auto)
    assert generated
    assert generated != "custom-worker-42"


async def test_split_brain_lease_takeover_cancels_stale_worker_and_fences_finalization(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При перехвате lease heartbeat отменяет старый воркер, а fencing блокирует запись (3.2)."""

    settings = get_settings()
    monkeypatch.setattr(settings, "worker_heartbeat_seconds", 0.05)

    job_type = f"test.split_brain.{uuid.uuid4().hex[:8]}"
    handler_entered = asyncio.Event()
    handler_cancelled = asyncio.Event()

    async def slow_handler(_session: AsyncSession, _job: Job) -> None:
        handler_entered.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            handler_cancelled.set()
            raise

    register_handler(job_type, slow_handler)

    job = await enqueue(db_session, type=job_type, max_attempts=3)
    await db_session.commit()
    job_id = job.id

    # Воркер 1 забирает задачу и начинает выполнение.
    claimed_id = await claim_next("worker-stale")
    assert claimed_id == job_id
    stale_task = asyncio.create_task(run_claimed_job(job_id, "worker-stale"))
    await asyncio.wait_for(handler_entered.wait(), timeout=5.0)

    # Имитируем протухший lease и перехват задачи вторым воркером.
    async with session_factory() as steal_session:
        await steal_session.execute(
            text(
                """
                UPDATE jobs
                SET lease_owner = 'worker-fresh',
                    lease_expires_at = now() + interval '60 seconds'
                WHERE id = :id
                """
            ),
            {"id": job_id},
        )
        await steal_session.commit()

    # Heartbeat старого воркера должен заметить потерю lease и отменить обработчик.
    await asyncio.wait_for(handler_cancelled.wait(), timeout=5.0)
    await asyncio.wait_for(stale_task, timeout=5.0)

    # Прямой вызов mark_done / mark_failed от старого воркера не трогает задачу worker-fresh.
    async with session_factory() as fence_session:
        current_job = await fence_session.get(Job, job_id)
        assert current_job is not None
        assert current_job.status == STATUS_RUNNING
        assert current_job.lease_owner == "worker-fresh"
        assert await mark_done(fence_session, current_job, worker_id="worker-stale") is False
        assert (
            await mark_failed(
                fence_session, current_job, "stale failure", retry=False, worker_id="worker-stale"
            )
            is False
        )
        await fence_session.commit()

    # Свежий воркер успешно финализирует задачу.
    async with session_factory() as fresh_session:
        fresh_job = await fresh_session.get(Job, job_id)
        assert fresh_job is not None
        assert await mark_done(fresh_session, fresh_job, worker_id="worker-fresh") is True
        await fresh_session.commit()

    async with session_factory() as check:
        final_job = await check.get(Job, job_id)
    assert final_job is not None
    assert final_job.status == STATUS_DONE


async def test_heartbeat_extends_both_job_and_agent_turn_lease(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """claim() и heartbeat() синхронно обновляют lease у Job и AgentTurn (3.1, 3.2)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Lease turn",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    job = await enqueue(
        db_session,
        type=RUN_TURN_JOB,
        payload={"turn_id": str(turn.id)},
        queue="agent",
    )
    await db_session.commit()

    async with session_factory() as claim_session:
        claimed = await claim(claim_session, worker_id="worker-hb", queues=("agent",))
        await claim_session.commit()
    assert claimed is not None
    assert claimed.id == job.id

    async with session_factory() as check1:
        t1 = await check1.get(AgentTurn, turn.id)
    assert t1 is not None
    assert t1.lease_owner == "worker-hb"
    assert t1.lease_expires_at is not None
    first_expiry = t1.lease_expires_at

    await asyncio.sleep(0.05)
    async with session_factory() as hb_session:
        alive = await heartbeat(hb_session, job_id=job.id, worker_id="worker-hb", turn_id=turn.id)
        await hb_session.commit()
    assert alive is True

    async with session_factory() as check2:
        t2 = await check2.get(AgentTurn, turn.id)
    assert t2 is not None
    assert t2.lease_expires_at is not None
    assert t2.lease_expires_at > first_expiry


async def test_workflow_loop_isolated_from_default_queue_and_drains_on_stop(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """workflow_loop изолирован от default и корректно завершается по SIGTERM-событию (3.2)."""

    settings = get_settings()
    monkeypatch.setattr(settings, "worker_poll_interval_seconds", 0.05)
    monkeypatch.setattr(settings, "worker_shutdown_timeout_seconds", 5.0)

    wf_type = f"test.wf_isolated.{uuid.uuid4().hex[:8]}"
    done_event = asyncio.Event()

    async def wf_handler(_session: AsyncSession, _job: Job) -> None:
        done_event.set()

    register_handler(wf_type, wf_handler)

    default_job = await enqueue(db_session, type="noop", queue=DEFAULT_QUEUE)
    wf_job = await enqueue(db_session, type=wf_type, queue=WORKFLOW_QUEUE)
    await db_session.commit()

    stop = asyncio.Event()
    loop_task = asyncio.create_task(workflow_loop("wf-worker-1", stop))
    await asyncio.wait_for(done_event.wait(), timeout=5.0)
    stop.set()
    await asyncio.wait_for(loop_task, timeout=5.0)

    async with session_factory() as check:
        stored_default = await check.get(Job, default_job.id)
        stored_wf = await check.get(Job, wf_job.id)

    assert stored_wf is not None
    assert stored_wf.status == STATUS_DONE
    assert stored_default is not None
    assert stored_default.status == STATUS_QUEUED


async def test_three_concurrent_replicas_periodic_schedules_no_duplicates_and_singleton(
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
) -> None:
    """3 реплики ставят ровно по 1 задаче каждого периодического типа и уважают singleton (3.3)."""

    now = datetime.now(UTC)

    async def replica_tick() -> list[uuid.UUID]:
        async with session_factory() as session:
            jobs = await ensure_periodic_jobs(session, now=now)
            await session.commit()
            return [job.id for job in jobs]

    results = await asyncio.gather(replica_tick(), replica_tick(), replica_tick())
    total_enqueued = sum(len(ids) for ids in results)
    expected_types = set(periodic_intervals().keys())

    # Обязательные новые периодические задачи v2 присутствуют в расписании.
    assert CLEANUP_ATTEMPTS_JOB in expected_types
    assert "events.ensure_partitions" in expected_types
    assert JOBS_CLEANUP_JOB in expected_types
    assert GIT_SYNC_PR_JOB in expected_types
    assert total_enqueued == len(expected_types)

    async with session_factory() as check:
        jobs = list((await check.execute(select(Job))).scalars().all())
        schedules = list((await check.execute(select(PeriodicSchedule))).scalars().all())

    assert len(jobs) == len(expected_types)
    assert {job.type for job in jobs} == expected_types
    assert len(schedules) == len(expected_types)
    assert all(schedule.singleton for schedule in schedules)

    # Даже если время наступило повторно, пока задачи queued/running, singleton не создаёт дубли.
    future = now + timedelta(days=2)
    async with session_factory() as second_tick:
        enqueued_while_active = await ensure_periodic_jobs(second_tick, now=future)
        await second_tick.commit()
    assert enqueued_while_active == []

    # После завершения одной задачи следующий тик ставит её заново.
    async with session_factory() as finish_session:
        await finish_session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'done', finished_at = now()
                WHERE type = :job_type
                """
            ),
            {"job_type": JOBS_CLEANUP_JOB},
        )
        await finish_session.commit()

    after_finish = future + timedelta(days=2)
    async with session_factory() as third_tick:
        enqueued_after_done = await ensure_periodic_jobs(third_tick, now=after_finish)
        await third_tick.commit()
    assert [job.type for job in enqueued_after_done] == [JOBS_CLEANUP_JOB]


async def test_batched_jobs_cleanup_deletes_over_500_and_nullifies_turn_job_id(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Батчевая очистка удаляет >500 старых jobs по <=500/tx и обнуляет agent_turns.job_id (3.3)."""

    now = datetime.now(UTC)
    old_ts = now - timedelta(days=20)
    recent_ts = now - timedelta(days=1)

    old_jobs: list[Job] = []
    for index in range(550):
        status = (
            STATUS_DONE
            if index % 3 == 0
            else (STATUS_FAILED if index % 3 == 1 else STATUS_DEAD_LETTER)
        )
        old_jobs.append(
            Job(
                type="noop",
                payload={"i": index},
                queue=DEFAULT_QUEUE,
                status=status,
                finished_at=old_ts - timedelta(seconds=index),
            )
        )
    recent_done = Job(
        type="noop",
        payload={"recent": True},
        queue=DEFAULT_QUEUE,
        status=STATUS_DONE,
        finished_at=recent_ts,
    )
    active_running = Job(
        type="noop",
        payload={"active": True},
        queue=DEFAULT_QUEUE,
        status=STATUS_RUNNING,
        lease_owner="live-worker",
        lease_expires_at=now + timedelta(minutes=1),
    )
    db_session.add_all([*old_jobs, recent_done, active_running])
    await db_session.flush()

    linked_job_id = old_jobs[0].id
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Turn с job_id",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(
        session_id=agent_session.id,
        job_id=linked_job_id,
        status=TURN_FAILED,
    )
    db_session.add(turn)
    await db_session.commit()

    deleted = await cleanup_old_jobs(
        session_factory=session_factory,
        retention_days=14,
        now=now,
        batch_size=500,
    )
    assert deleted == 550

    async with session_factory() as check:
        remaining = int((await check.execute(select(func.count()).select_from(Job))).scalar_one())
        stored_recent = await check.get(Job, recent_done.id)
        stored_active = await check.get(Job, active_running.id)
        stored_turn = await check.get(AgentTurn, turn.id)

    assert remaining == 2
    assert stored_recent is not None
    assert stored_active is not None
    assert stored_turn is not None
    assert stored_turn.job_id is None


async def test_external_io_runs_outside_db_transactions(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Внешний HTTP/Docker/MCP I/O выполняется при 0 открытых транзакциях БД (3.4)."""

    # 1. sandbox_daemon_check_handler: во время проверки демона нет idle in transaction.
    observed_tx_daemon: list[int] = []

    async def fake_daemon_check(_settings: Any) -> Any:
        observed_tx_daemon.append(await _idle_in_transaction_count(session_factory))
        return None

    monkeypatch.setattr("app.worker.handlers.check_sandbox_daemon", fake_daemon_check)
    await db_session.commit()
    await sandbox_daemon_check_handler(
        db_session, Job(type="sandbox.daemon_check", payload={}, queue=DEFAULT_QUEUE)
    )
    assert observed_tx_daemon == [0]

    # 2. cleanup_orphaned_sandboxes_detached: во время Docker stop нет idle in transaction.
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Detached cleanup",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_FAILED)
    db_session.add(turn)
    await db_session.flush()
    db_session.add(
        SandboxRun(
            session_id=agent_session.id,
            turn_id=turn.id,
            status="running",
            image="alpine:3.20",
            container_name="berry-sandbox-detached-check",
            workspace_path=str(tmp_path / "nonexistent-berry-ws"),
        )
    )
    await db_session.commit()

    observed_tx_sandbox: list[int] = []

    class ProbeDockerDriver:
        async def list_sandbox_containers(self) -> list[str]:
            observed_tx_sandbox.append(await _idle_in_transaction_count(session_factory))
            return ["berry-sandbox-detached-check"]

        async def stop(self, _container_name: str) -> None:
            observed_tx_sandbox.append(await _idle_in_transaction_count(session_factory))

    result = await cleanup_orphaned_sandboxes_detached(
        session_factory=session_factory,
        driver=ProbeDockerDriver(),
    )
    assert result.runs_stopped == 1
    assert observed_tx_sandbox
    assert all(count == 0 for count in observed_tx_sandbox)

    # 3. McpToolService.discover_detached: во время сетевого discovery нет idle in transaction.
    server = McpServer(
        project_id=project_id,
        name="probe-mcp",
        transport="http",
        url="https://mcp.example.com/rpc",
        enabled=True,
    )
    db_session.add(server)
    await db_session.commit()

    observed_tx_mcp: list[int] = []

    async def fake_server_tools(
        _self: McpToolService, _server: McpServer, ctx: Any = None
    ) -> tuple[Any, ...]:
        observed_tx_mcp.append(await _idle_in_transaction_count(session_factory))
        return ()

    monkeypatch.setattr(McpToolService, "_server_tools", fake_server_tools)
    service = McpToolService(project_id=project_id, session_factory=session_factory)
    bindings = await service.discover_detached()
    assert bindings == ()
    assert observed_tx_mcp == [0]


async def test_check_endpoints_hold_no_db_transaction_during_http_io(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/providers/{id}/check и /mcp-servers/{id}/check не держат транзакцию БД на I/O (3.4)."""

    team = await create_team(client_factory)
    client = team.owner.client
    ws_id = team.workspace_id
    headers = csrf_headers(team.owner.csrf)

    # Создаём проект.
    project_resp = await client.post(
        f"/api/workspaces/{ws_id}/projects",
        json={"name": "IO Check Project"},
        headers=headers,
    )
    assert project_resp.status_code == 201
    project_id = project_resp.json()["id"]

    # Создаём провайдер и проверяем, что check_connection не держит транзакцию БД.
    provider_resp = await client.post(
        f"/api/workspaces/{ws_id}/providers",
        json={
            "name": "probe-provider",
            "type": "openai_compatible",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-test-secret-1234567890",
        },
        headers=headers,
    )
    assert provider_resp.status_code == 201, provider_resp.text
    provider_id = provider_resp.json()["id"]

    observed_tx_provider: list[int] = []

    async def fake_provider_check(**_kwargs: Any) -> ConnectionCheck:
        observed_tx_provider.append(await _idle_in_transaction_count(session_factory))
        return ConnectionCheck(ok=True)

    monkeypatch.setattr("app.api.routes.providers.check_connection", fake_provider_check)
    check_resp = await client.post(
        f"/api/workspaces/{ws_id}/providers/{provider_id}/check",
        headers=headers,
    )
    assert check_resp.status_code == 200, check_resp.text
    assert check_resp.json()["ok"] is True
    assert observed_tx_provider == [0]

    # Создаём MCP-сервер и проверяем, что check не держит транзакцию БД.
    mcp_resp = await client.post(
        f"/api/workspaces/{ws_id}/projects/{project_id}/mcp-servers",
        json={
            "name": "probe-http-mcp",
            "transport": "http",
            "url": "https://mcp.example.com/rpc",
        },
        headers=headers,
    )
    assert mcp_resp.status_code == 201, mcp_resp.text
    mcp_id = mcp_resp.json()["id"]

    observed_tx_mcp_check: list[int] = []

    async def fake_check_tools(
        _self: McpToolService, _server: McpServer, ctx: Any = None
    ) -> tuple[Any, ...]:
        observed_tx_mcp_check.append(await _idle_in_transaction_count(session_factory))
        return ()

    monkeypatch.setattr(McpToolService, "_server_tools", fake_check_tools)
    mcp_check_resp = await client.post(
        f"/api/workspaces/{ws_id}/projects/{project_id}/mcp-servers/{mcp_id}/check",
        headers=headers,
    )
    assert mcp_check_resp.status_code == 200, mcp_check_resp.text
    assert mcp_check_resp.json()["ok"] is True
    assert observed_tx_mcp_check == [0]


async def test_db_protective_timeouts_fillfactor_and_hot_path_indexes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Проверяет защитные таймауты БД, fillfactor=80 и индексы горячих путей через EXPLAIN (3.4)."""

    settings = get_settings()
    engine = get_engine()
    async with engine.connect() as conn:
        stmt_to = str((await conn.execute(text("SHOW statement_timeout"))).scalar_one())
        lock_to = str((await conn.execute(text("SHOW lock_timeout"))).scalar_one())
        idle_to = str(
            (await conn.execute(text("SHOW idle_in_transaction_session_timeout"))).scalar_one()
        )
        assert stmt_to in (
            f"{settings.db_statement_timeout_ms}ms",
            f"{settings.db_statement_timeout_ms // 1000}s",
        )
        assert lock_to in (
            f"{settings.db_lock_timeout_ms}ms",
            f"{settings.db_lock_timeout_ms // 1000}s",
        )
        assert idle_to in (
            f"{settings.db_idle_in_transaction_timeout_ms}ms",
            f"{settings.db_idle_in_transaction_timeout_ms // 1000}s",
        )

    async with session_factory() as session:
        # Проверяем fillfactor=80 на agent_sessions и personal_access_tokens.
        relopts_rows = (
            await session.execute(
                text(
                    """
                    SELECT relname, reloptions
                    FROM pg_class
                    WHERE relname IN ('agent_sessions', 'personal_access_tokens')
                    """
                )
            )
        ).all()
        relopts = {row[0]: list(row[1] or []) for row in relopts_rows}
        assert "fillfactor=80" in relopts["agent_sessions"]
        assert "fillfactor=80" in relopts["personal_access_tokens"]

        # Проверяем существование и валидность всех 8 индексов горячих путей.
        expected_indexes = {
            "ix_jobs_type_status",
            "ix_jobs_finished_at",
            "ix_agent_turns_lease",
            "ix_agent_turns_job_id",
            "ix_tasks_project_status",
            "ix_notifications_user_unread",
            "ix_approvals_status_expires",
            "ix_questions_status_expires",
        }
        index_rows = (
            await session.execute(
                text(
                    """
                    SELECT c.relname, i.indisvalid
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    WHERE c.relname = ANY(:names)
                    """
                ),
                {"names": list(expected_indexes)},
            )
        ).all()
        valid_indexes = {row[0] for row in index_rows if row[1]}
        assert valid_indexes == expected_indexes

        # Проверяем EXPLAIN для горячих запросов (с отключённым seqscan на пустых таблицах).
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        explain_queries = [
            (
                "ix_jobs_type_status",
                "EXPLAIN SELECT id FROM jobs "
                "WHERE type = 'noop' AND status IN ('queued', 'running')",
            ),
            (
                "ix_jobs_finished_at",
                "EXPLAIN SELECT id FROM jobs "
                "WHERE status IN ('done', 'failed', 'dead_letter') "
                "AND finished_at < now() ORDER BY finished_at LIMIT 10",
            ),
            (
                "ix_agent_turns_lease",
                "EXPLAIN SELECT id FROM agent_turns "
                "WHERE status = 'running' AND lease_expires_at < now()",
            ),
            (
                "ix_tasks_project_status",
                "EXPLAIN SELECT id FROM tasks "
                "WHERE project_id = '00000000-0000-0000-0000-000000000001' "
                "AND status = 'in_progress'",
            ),
            (
                "ix_notifications_user_unread",
                "EXPLAIN SELECT id FROM notifications "
                "WHERE user_id = '00000000-0000-0000-0000-000000000001' AND read_at IS NULL",
            ),
            (
                "ix_approvals_status_expires",
                "EXPLAIN SELECT id FROM approvals "
                "WHERE status = 'pending' AND expires_at < now() ORDER BY expires_at LIMIT 10",
            ),
            (
                "ix_questions_status_expires",
                "EXPLAIN SELECT id FROM questions "
                "WHERE status = 'pending' AND expires_at < now() ORDER BY expires_at LIMIT 10",
            ),
        ]
        for expected_idx, query in explain_queries:
            plan_lines = [row[0] for row in (await session.execute(text(query))).all()]
            plan = "\n".join(plan_lines)
            assert expected_idx in plan, f"Ожидался индекс {expected_idx} в плане:\n{plan}"
