"""Integration-тесты восстановления после падения воркера, проекций и периодического COO."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_FAILED,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import WORKER_INTERRUPTED_CODE, recover_expired_turns
from app.agent.turns import RUN_TURN_JOB
from app.coo.analysis import ANALYSIS_JOB
from app.coo.contracts import ANALYSIS_SUCCEEDED, TRIGGER_PERIODIC
from app.coo.models import CooAnalysis
from app.core.config import get_settings
from app.events.models import Event
from app.events.projections import catch_up, rebuild, workspace_activity_projection
from app.events.publisher import publish
from app.office.approvals import create_approval
from app.office.contracts import APPROVAL_CANCELLED, TASK_NEW
from app.office.models import Approval, Task
from app.office.roles import ROLE_ANALYST
from app.tools.contracts import TOOL_CALL_PENDING_APPROVAL, TOOL_KIND_BUILTIN
from app.tools.models import AgentToolCall
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.handlers import cancel_lost_turn_calls
from app.worker.models import STATUS_DONE, Job
from app.worker.queue import (
    PERIODIC_JOBS,
    claim,
    enqueue,
    get_handler,
    periodic_intervals,
    process_next,
)
from app.workflow.recover import RECOVER_INTERVAL_SECONDS, RECOVER_JOB
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import read_events

PROJECTION = workspace_activity_projection


async def _publish_events(session: AsyncSession, workspace_id: uuid.UUID, count: int) -> None:
    for index in range(count):
        await publish(
            session,
            event_type="office.project_created",
            payload={"entity_id": f"p-{index}", "name": f"Проект {index}"},
            idempotency_key=f"recovery-{workspace_id}-{index}",
            workspace_id=workspace_id,
        )
    await session.commit()


async def _events_count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Event))).scalar_one())


async def test_job_with_expired_lease_is_reclaimed_and_completed(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    event_types: None,
    request_context: None,
) -> None:
    workspace_id = uuid.uuid4()
    await _publish_events(db_session, workspace_id, 3)
    events_before = await _events_count(db_session)

    job = await enqueue(
        db_session,
        type="projection.rebuild",
        payload={"projection": PROJECTION.name, "use_snapshot": False},
    )
    await db_session.commit()

    async with session_factory() as crashed:
        claimed = await claim(crashed, worker_id="crashed-worker")
        assert claimed is not None
        assert claimed.id == job.id
        await crashed.commit()

    await db_session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()

    assert await process_next("healthy-worker") is True

    async with session_factory() as check:
        row = await check.get(Job, job.id)
        assert row is not None
        assert row.status == STATUS_DONE
        assert row.attempts == 2
        assert await _events_count(check) == events_before
        state = await PROJECTION.read_state(check)

    assert len(state) == 1
    assert state[0]["workspace_key"] == str(workspace_id)
    assert state[0]["event_count"] == 3


async def test_repeated_catch_up_does_not_duplicate_events(
    db_session: AsyncSession,
    event_types: None,
    request_context: None,
) -> None:
    workspace_id = uuid.uuid4()
    await _publish_events(db_session, workspace_id, 3)
    events_before = await _events_count(db_session)

    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state_before = await PROJECTION.read_state(db_session)

    await enqueue(db_session, type="projection.catch_up")
    await enqueue(db_session, type="projection.catch_up")
    await db_session.commit()

    assert await process_next("worker-1") is True
    assert await process_next("worker-2") is True

    assert await _events_count(db_session) == events_before
    assert await PROJECTION.read_state(db_session) == state_before


async def test_rebuild_after_state_loss_matches_original(
    db_session: AsyncSession,
    event_types: None,
    request_context: None,
) -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    await _publish_events(db_session, first, 2)
    await _publish_events(db_session, second, 2)
    events_before = await _events_count(db_session)

    await catch_up(db_session, PROJECTION)
    await db_session.commit()
    state_before = await PROJECTION.read_state(db_session)
    assert len(state_before) == 2

    await PROJECTION.reset(db_session)
    await db_session.commit()
    assert await PROJECTION.read_state(db_session) == []

    applied = await rebuild(db_session, PROJECTION, use_snapshot=False)
    await db_session.commit()

    assert applied == 4
    assert await PROJECTION.read_state(db_session) == state_before
    assert await _events_count(db_session) == events_before


async def test_recover_expired_turn_cancels_open_approvals_and_calls(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Падение воркера во время активного хода: `recover_expired_turns` закрывает ход и approval."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_ANALYST,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(
        session_id=agent_session.id,
        status=TURN_RUNNING,
        lease_owner="dead-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=10),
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
        arguments={"command": "ls"},
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        timeout_seconds=60,
    )
    await db_session.commit()

    recovered = await recover_expired_turns(db_session)
    await cancel_lost_turn_calls(db_session, now=datetime.now(UTC))
    await db_session.commit()

    assert recovered == 1
    stored_turn = await db_session.get(AgentTurn, turn.id, populate_existing=True)
    assert stored_turn is not None
    assert stored_turn.status == TURN_FAILED
    assert stored_turn.error_code == WORKER_INTERRUPTED_CODE
    stored_approval = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored_approval is not None
    assert stored_approval.status == APPROVAL_CANCELLED


def test_execution_recover_is_periodic_and_registered() -> None:
    """Единая задача `execution.recover` ставится раз в 30 секунд и имеет обработчик."""

    assert PERIODIC_JOBS[RECOVER_JOB] == RECOVER_INTERVAL_SECONDS == 30
    assert get_handler(RECOVER_JOB) is not None
    assert get_handler(RUN_TURN_JOB) is not None


def test_coo_analyze_is_periodic_and_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Задача `coo.analyze` ставится с интервалом из настройки и имеет обработчик (D11)."""

    settings = get_settings()
    assert ANALYSIS_JOB in PERIODIC_JOBS
    assert periodic_intervals()[ANALYSIS_JOB] == settings.coo_analysis_interval_seconds
    assert get_handler(ANALYSIS_JOB) is not None

    changed = settings.model_copy(update={"coo_analysis_interval_seconds": 60})
    monkeypatch.setattr("app.worker.queue.get_settings", lambda: changed)
    assert periodic_intervals()[ANALYSIS_JOB] == 60


async def test_worker_runs_coo_analysis_for_project_with_work(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Периодическая задача `coo.analyze` анализирует проект с работой в окне (D11)."""

    db_session.add(
        Task(
            workspace_id=workspace_id,
            project_id=project_id,
            title="Задача офиса",
            status=TASK_NEW,
        )
    )
    await db_session.commit()

    await enqueue(db_session, type=ANALYSIS_JOB, max_attempts=1)
    await db_session.commit()

    # В v2 `coo.analyze` ставит per-project `coo.analyze_project`, исполняем оба шага.
    assert await process_next("worker-coo") is True
    assert await process_next("worker-coo") is True

    analyses = (
        (await db_session.execute(select(CooAnalysis).where(CooAnalysis.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(analyses) == 1
    assert analyses[0].status == ANALYSIS_SUCCEEDED
    assert analyses[0].trigger == TRIGGER_PERIODIC
    assert analyses[0].findings_count == 0


async def test_worker_coo_analysis_is_idempotent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный запуск периодической задачи не создаёт второй анализ (D11)."""

    db_session.add(
        Task(
            workspace_id=workspace_id,
            project_id=project_id,
            title="Задача офиса",
            status=TASK_NEW,
        )
    )
    await db_session.commit()

    await enqueue(db_session, type=ANALYSIS_JOB, max_attempts=1)
    await db_session.commit()
    assert await process_next("worker-coo-first") is True

    await enqueue(db_session, type=ANALYSIS_JOB, max_attempts=1)
    await db_session.commit()
    assert await process_next("worker-coo-second") is True

    analyses = (
        (await db_session.execute(select(CooAnalysis).where(CooAnalysis.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(analyses) == 1
    assert len(await read_events(db_session, event_type="coo.analysis_finished")) == 1
