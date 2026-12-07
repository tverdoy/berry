"""Integration-тесты восстановления после падения воркера и пересборки проекций."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    AgentSession,
    AgentTurn,
)
from app.agent.turns import RUN_TURN_JOB, complete_turn, mark_running
from app.coo.analysis import ANALYSIS_JOB
from app.coo.contracts import ANALYSIS_SUCCEEDED, TRIGGER_PERIODIC
from app.coo.models import CooAnalysis
from app.core.config import get_settings
from app.core.db import session_scope
from app.events.models import Event
from app.events.projections import catch_up, rebuild, workspace_activity_projection
from app.events.publisher import publish
from app.office.approvals import create_approval, wait_for_decision
from app.office.contracts import (
    APPROVAL_CANCELLED,
    ERROR_NO_HANDOFF,
    STEP_FAILED,
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_SUCCEEDED,
    TASK_BLOCKED,
    TASK_IN_PROGRESS,
    TASK_NEW,
)
from app.office.events import (
    TASK_STEP_FINISHED as EVENT_TASK_STEP_FINISHED,
)
from app.office.events import (
    TASK_STEP_STATUS_CHANGED as EVENT_TASK_STEP_STATUS_CHANGED,
)
from app.office.models import Approval, Task, TaskStep
from app.office.recover import (
    RECOVER_INTERVAL_SECONDS,
    RECOVER_JOB,
    TURN_EXECUTOR_LOST_CODE,
    recover_steps,
)
from app.office.roles import ROLE_ANALYST
from app.office.steps import STEP_REASON_TURN_STARTED
from app.tools.contracts import TOOL_CALL_PENDING_APPROVAL, TOOL_KIND_BUILTIN, ToolCancelled
from app.tools.models import AgentToolCall
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.handlers import cancel_lost_turn_calls
from app.worker.models import STATUS_DONE, STATUS_FAILED, STATUS_RUNNING, Job
from app.worker.pool import TurnPools
from app.worker.queue import (
    AGENT_QUEUE,
    PERIODIC_JOBS,
    claim,
    enqueue,
    get_handler,
    periodic_intervals,
    process_next,
)
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import read_events

PROJECTION = workspace_activity_projection


def _make_pools(monkeypatch: pytest.MonkeyPatch, *, active: int = 1, waiting: int = 1) -> TurnPools:
    """Реестр пулов с заданными лимитами: лимиты берутся из настроек."""

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_max_concurrent_turns", active)
    monkeypatch.setattr(settings, "agent_max_concurrent_waiting_turns", waiting)
    return TurnPools()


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

    # Воркер берёт задачу и падает: lease остаётся просроченным.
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

    # Здоровый воркер забирает просроченную задачу и выполняет её.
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

    # Две задачи догоня подряд: вторая не должна применить события повторно.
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

    # Состояние проекции потеряно: пересборка с начала журнала восстанавливает его.
    await PROJECTION.reset(db_session)
    await db_session.commit()
    assert await PROJECTION.read_state(db_session) == []

    applied = await rebuild(db_session, PROJECTION, use_snapshot=False)
    await db_session.commit()

    assert applied == 4
    assert await PROJECTION.read_state(db_session) == state_before
    assert await _events_count(db_session) == events_before


async def _step_graph(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    step_status: str = STEP_RUNNING,
    turn_status: str = TURN_RUNNING,
    job_status: str = STATUS_FAILED,
    with_turn: bool = True,
) -> tuple[Task, TaskStep, AgentTurn | None, Job | None]:
    """Задача со шагом аналитика, сессией роли, ходом и задачей хода в очереди."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_IN_PROGRESS,
        current_role=ROLE_ANALYST,
    )
    session.add(task)
    await session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key=ROLE_ANALYST, status=step_status)
    session.add(step)
    await session.flush()
    if not with_turn:
        await session.commit()
        return task, step, None, None

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    session.add(agent_session)
    await session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=turn_status)
    session.add(turn)
    await session.flush()
    job = await enqueue(
        session,
        type=RUN_TURN_JOB,
        payload={"turn_id": str(turn.id)},
        queue=AGENT_QUEUE,
        max_attempts=1,
    )
    job.status = job_status
    if job_status == STATUS_RUNNING:
        job.attempts = 1
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
    turn.job_id = job.id
    step.session_id = agent_session.id
    step.turn_id = turn.id
    await session.commit()
    return task, step, turn, job


async def test_recover_finishes_step_whose_turn_completed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход шага завершён, шаг активен: восстановление закрывает шаг по итогу хода (D15)."""

    task, step, _, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_SUCCEEDED,
    )
    task_id, step_id = task.id, step.id

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 1
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_FAILED
    assert stored.error_code == ERROR_NO_HANDOFF
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_BLOCKED
    assert len(await read_events(db_session, event_type=EVENT_TASK_STEP_FINISHED)) == 1


async def test_recover_finishes_step_with_lost_executor(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Исполнитель хода потерян: шаг отказывает с кодом причины хода, задача блокируется."""

    task, step, turn, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        job_status=STATUS_FAILED,
    )
    assert turn is not None
    task_id, step_id, turn_id = task.id, step.id, turn.id

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 1
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_FAILED
    assert stored.error_code == TURN_EXECUTOR_LOST_CODE
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_BLOCKED
    lost_turn = await db_session.get(AgentTurn, turn_id, populate_existing=True)
    assert lost_turn is not None
    assert lost_turn.error_code == TURN_EXECUTOR_LOST_CODE


async def test_recover_keeps_step_in_final_state(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг в итоговом состоянии восстановление не трогает (D15)."""

    task, step, _, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        step_status=STEP_SUCCEEDED,
        turn_status=TURN_SUCCEEDED,
    )
    task_id, step_id = task.id, step.id
    events_before = len(await read_events(db_session))

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 0
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_SUCCEEDED
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_IN_PROGRESS
    assert len(await read_events(db_session)) == events_before


async def test_recover_keeps_step_with_live_executor(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход с живым исполнителем и шаг без хода восстановление не трогает (D15)."""

    _, step, _, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        job_status=STATUS_RUNNING,
    )
    _, waiting, _, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        step_status=STEP_QUEUED,
        with_turn=False,
    )
    step_id, waiting_id = step.id, waiting.id
    events_before = len(await read_events(db_session))

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 0
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_RUNNING
    without_turn = await db_session.get(TaskStep, waiting_id, populate_existing=True)
    assert without_turn is not None
    assert without_turn.status == STEP_QUEUED
    assert len(await read_events(db_session)) == events_before


async def test_worker_run_turn_marks_step_running_and_closes_it(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Воркер переводит шаг в running и закрывает его по итогу хода (D3, D15)."""

    task, step, turn, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        step_status=STEP_QUEUED,
        turn_status=TURN_QUEUED,
        job_status="queued",
    )
    assert turn is not None
    task_id, step_id = task.id, step.id

    @asynccontextmanager
    async def fake_wiring(**_: object) -> AsyncIterator[None]:
        yield None

    async def fake_execute_turn(*, turn_id: uuid.UUID, **_: object) -> str:
        async with session_scope() as session:
            stored = await session.get(AgentTurn, turn_id)
            assert stored is not None
            await mark_running(session, turn=stored)
            await complete_turn(session, turn=stored)
        return TURN_SUCCEEDED

    monkeypatch.setattr("app.worker.handlers.turn_wiring", fake_wiring)
    monkeypatch.setattr("app.worker.handlers.execute_turn", fake_execute_turn)

    assert await process_next("worker-step", queues=(AGENT_QUEUE,)) is True

    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_FAILED
    assert stored.error_code == ERROR_NO_HANDOFF
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_BLOCKED

    changed = await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED)
    assert [event.payload["reason"] for event in changed] == [STEP_REASON_TURN_STARTED]
    assert len(await read_events(db_session, event_type=EVENT_TASK_STEP_FINISHED)) == 1


async def _wait_until(condition: Callable[[], bool], *, limit: float = 5.0) -> None:
    """Ждёт выполнения условия: опрос состояния, а не фиксированная пауза."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("условие не выполнилось за отведённое время")
        await asyncio.sleep(0.02)


async def test_lost_executor_during_wait_cancels_approval_and_frees_slot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Исполнитель потерян во время ожидания: подтверждение отменено, слот освобождён (D8, D17).

    Ход ждал подтверждения человека, когда задача хода отказала: ожидающее подтверждение
    отменяется, ход отказывает с кодом потери исполнителя, а слот пула ожидания
    освобождается.
    """

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    _, step, turn, _ = await _step_graph(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        step_status=STEP_RUNNING,
        turn_status=TURN_QUEUED,
        job_status=STATUS_FAILED,
    )
    assert turn is not None
    assert step.session_id is not None

    call = AgentToolCall(
        session_id=step.session_id,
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
        session_id=step.session_id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        timeout_seconds=60,
    )
    await db_session.commit()

    slot = await pools.try_reserve_active()
    assert slot is not None
    pools.bind(slot, turn.id)

    waiter = asyncio.create_task(
        wait_for_decision(
            approval_id=approval.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await _wait_until(lambda: pools.waiting_count == 1)

    # Исполнитель потерян: задача хода отказала, ждать решения больше некому.
    await cancel_lost_turn_calls(db_session, now=datetime.now(UTC))
    await db_session.commit()
    stored_approval = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored_approval is not None
    assert stored_approval.status == APPROVAL_CANCELLED

    # Восстановление отказывает ход с кодом потери исполнителя и закрывает шаг.
    recovered = await recover_steps(db_session)
    await db_session.commit()
    assert recovered == 1
    lost_turn = await db_session.get(AgentTurn, turn.id, populate_existing=True)
    assert lost_turn is not None
    assert lost_turn.error_code == TURN_EXECUTOR_LOST_CODE

    # Ожидание прерывается, слот пула ожидания освобождается.
    with pytest.raises(ToolCancelled):
        await asyncio.wait_for(waiter, timeout=10)
    assert pools.waiting_count == 0
    pools.release(slot)
    assert pools.active_count == 0


def test_office_recover_is_periodic_and_registered() -> None:
    """Задача `office.recover` ставится раз в минуту и имеет обработчик (D15)."""

    assert PERIODIC_JOBS[RECOVER_JOB] == RECOVER_INTERVAL_SECONDS
    assert get_handler(RECOVER_JOB) is not None


def test_coo_analyze_is_periodic_and_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Задача `coo.analyze` ставится с интервалом из настройки и имеет обработчик (D11)."""

    settings = get_settings()
    assert ANALYSIS_JOB in PERIODIC_JOBS
    assert periodic_intervals()[ANALYSIS_JOB] == settings.coo_analysis_interval_seconds
    assert get_handler(ANALYSIS_JOB) is not None

    # Интервал задаёт настройка: её значение меняет период запуска.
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


def test_turn_executor_lost_code_matches_agent_runtime() -> None:
    """Код потери исполнителя у шага и у хода один и тот же."""

    from app.agent.runtime import WORKER_INTERRUPTED_CODE

    assert TURN_EXECUTOR_LOST_CODE == WORKER_INTERRUPTED_CODE
