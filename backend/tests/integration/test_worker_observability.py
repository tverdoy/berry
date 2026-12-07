"""Наблюдаемость воркера: время ожидания человека и размеры пулов (D8).

Метрика времени ожидания измеряет только вид ожидания и длительность: текст вопроса,
комментарий решения и содержимое переписки в ней не попадают.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.core.config import get_settings
from app.observability.metrics import record_migrations_pending
from app.office.approvals import create_approval, wait_for_decision
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    QUESTION_PENDING,
    TASK_IN_PROGRESS,
)
from app.office.models import Question, Task, TaskStep
from app.office.questions import answer_question, wait_for_answer
from app.office.roles import ROLE_ANALYST
from app.tools.contracts import TOOL_CALL_PENDING_APPROVAL, TOOL_KIND_BUILTIN
from app.tools.models import AgentToolCall
from app.worker.handlers import migration_check_handler
from app.worker.models import Job
from app.worker.pool import TurnPools, TurnSlot
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Виды ожидания, которые может записать приложение: других значений метки быть не должно.
WAIT_KINDS = {"approval", "question", "acceptance"}


def _make_pools(monkeypatch: pytest.MonkeyPatch, *, active: int = 1, waiting: int = 1) -> TurnPools:
    """Реестр пулов с заданными лимитами: лимиты берутся из настроек."""

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_max_concurrent_turns", active)
    monkeypatch.setattr(settings, "agent_max_concurrent_waiting_turns", waiting)
    return TurnPools()


def _wait_count(kind: str) -> float:
    """Число наблюдений времени ожидания по виду ожидания."""

    return REGISTRY.get_sample_value("worker_turn_wait_seconds_count", {"kind": kind}) or 0.0


async def _wait_until(condition: Callable[[], bool], *, limit: float = 5.0) -> None:
    """Ждёт выполнения условия: опрос состояния, а не фиксированная пауза."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("условие не выполнилось за отведённое время")
        await asyncio.sleep(0.02)


async def _seed_office(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn, Task, TaskStep]:
    """Сессия роли, ход, задача и шаг: основа для вопроса и приёмки."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_ANALYST,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_IN_PROGRESS,
        current_role=ROLE_ANALYST,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key=ROLE_ANALYST)
    db_session.add(step)
    await db_session.flush()
    step.session_id = agent_session.id
    step.turn_id = turn.id
    await db_session.commit()
    return agent_session, turn, task, step


async def _reserve_turn_slot(pools: TurnPools, turn_id: uuid.UUID) -> TurnSlot:
    """Резервирует слот активного пула, как это делает воркер перед взятием задачи."""

    slot = await pools.try_reserve_active()
    assert slot is not None
    pools.bind(slot, turn_id)
    return slot


async def test_wait_time_recorded_for_tool_approval(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ожидание подтверждения тулза измеряется метрикой с меткой approval."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, _, _ = await _seed_office(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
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
        kind=APPROVAL_KIND_TOOL_CALL,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "ls"},
        timeout_seconds=60,
    )
    await db_session.commit()

    before = _wait_count("approval")
    slot = await _reserve_turn_slot(pools, turn.id)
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
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    pools.release(slot)

    assert _wait_count("approval") == before + 1


async def test_wait_time_recorded_for_question(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ожидание ответа на вопрос измеряется метрикой с меткой question."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, task, step = await _seed_office(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    now = datetime.now(UTC)
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=agent_session.id,
        turn_id=turn.id,
        question="Какой вариант выбрать?",
        status=QUESTION_PENDING,
        asked_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    db_session.add(question)
    await db_session.commit()

    before = _wait_count("question")
    slot = await _reserve_turn_slot(pools, turn.id)
    waiter = asyncio.create_task(
        wait_for_answer(
            question_id=question.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await _wait_until(lambda: pools.waiting_count == 1)

    async with session_factory() as session:
        stored = await session.get(Question, question.id)
        assert stored is not None
        await answer_question(session, question=stored, answer="Первый вариант")
        await session.commit()

    await asyncio.wait_for(waiter, timeout=10)
    pools.release(slot)

    assert _wait_count("question") == before + 1


async def test_wait_time_recorded_for_task_acceptance(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ожидание приёмки задачи измеряется метрикой с меткой acceptance."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, task, step = await _seed_office(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        summary="Принять задачу?",
        timeout_seconds=60,
    )
    await db_session.commit()

    before = _wait_count("acceptance")
    slot = await _reserve_turn_slot(pools, turn.id)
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
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    pools.release(slot)

    assert _wait_count("acceptance") == before + 1


async def test_pool_gauges_match_pool_state(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Метрики размеров пулов соответствуют состоянию реестра пулов."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, _, _ = await _seed_office(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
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
        kind=APPROVAL_KIND_TOOL_CALL,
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

    assert REGISTRY.get_sample_value("worker_active_turns") == 0.0
    assert REGISTRY.get_sample_value("worker_waiting_turns") == 1.0

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    pools.release(slot)


def test_wait_metric_contains_only_kind_label() -> None:
    """Метрика времени ожидания содержит только вид ожидания: иных меток нет."""

    families = [
        family for family in REGISTRY.collect() if family.name == "worker_turn_wait_seconds"
    ]
    assert families
    for family in families:
        for sample in family.samples:
            assert set(sample.labels) <= {"kind", "le"}
            kind = sample.labels.get("kind")
            if kind is not None:
                assert kind in WAIT_KINDS


async def test_migration_check_reports_pending_migrations(
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Проверка отставания миграций: у актуальной базы неприменённых ревизий нет."""

    record_migrations_pending(5)
    await migration_check_handler(db_session, Job(type="worker.migration_check", payload={}))
    assert REGISTRY.get_sample_value("db_migrations_pending") == 0.0
