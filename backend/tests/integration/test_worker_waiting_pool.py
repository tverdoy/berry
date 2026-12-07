"""Пул ожидания воркера: ход, ожидающий человека, не держит слот активного пула (D8, D9)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.core.config import get_settings
from app.identity.models import Workspace
from app.office.approvals import (
    DECISION_APPROVE,
    DECISION_DENY,
    create_approval,
    decide_approval,
    wait_for_decision,
)
from app.office.contracts import (
    APPROVAL_DENIED,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
)
from app.office.models import Approval
from app.tools.contracts import (
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_KIND_BUILTIN,
    ApprovalExpired,
    ToolCancelled,
)
from app.tools.models import AgentToolCall
from app.worker.pool import TurnPools, TurnSlot
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

ARGUMENTS = {"command": "cat /etc/shadow"}


def _make_pools(monkeypatch: pytest.MonkeyPatch, *, active: int = 1, waiting: int = 1) -> TurnPools:
    """Реестр пулов с заданными лимитами: лимиты берутся из настроек."""

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_max_concurrent_turns", active)
    monkeypatch.setattr(settings, "agent_max_concurrent_waiting_turns", waiting)
    return TurnPools()


@pytest.fixture
async def decider_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """Пользователь, принимающий решение по подтверждению."""

    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    assert workspace.created_by is not None
    return workspace.created_by


async def _seed_call(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn, AgentToolCall]:
    """Сессия, ход и вызов тулза: запрос подтверждения ссылается на вызов (D4)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Ход с тулзом",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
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
        arguments=ARGUMENTS,
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    await db_session.commit()
    return agent_session, turn, call


async def _create_approval(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    agent_session: AgentSession,
    turn: AgentTurn,
    call: AgentToolCall,
    timeout_seconds: int = 60,
) -> Approval:
    """Запрос подтверждения вызова тулза."""

    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TOOL_CALL,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
        timeout_seconds=timeout_seconds,
    )
    await db_session.commit()
    return approval


async def _wait_until(condition: Callable[[], bool], *, limit: float = 5.0) -> None:
    """Ждёт выполнения условия: опрос состояния, а не фиксированная пауза."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("условие не выполнилось за отведённое время")
        await asyncio.sleep(0.02)


async def _reserve_turn_slot(pools: TurnPools, turn_id: uuid.UUID) -> TurnSlot:
    """Резервирует слот активного пула, как это делает воркер перед взятием задачи."""

    slot = await pools.try_reserve_active()
    assert slot is not None
    pools.bind(slot, turn_id)
    return slot


async def test_waiting_for_approval_releases_active_slot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ход, ожидающий подтверждения, освобождает слот активного пула (D8)."""

    pools = _make_pools(monkeypatch, active=1, waiting=2)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=agent_session,
        turn=turn,
        call=call,
    )
    slot = await _reserve_turn_slot(pools, turn.id)
    assert pools.active_count == 1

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

    assert pools.active_count == 0
    assert pools.waiting_count == 1

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    pools.release(slot)


async def test_turn_returns_to_active_pool_after_decision(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После решения ход возвращается в активный пул, слот пула ожидания свободен (D8)."""

    pools = _make_pools(monkeypatch, active=1, waiting=2)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=agent_session,
        turn=turn,
        call=call,
    )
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

    async with session_factory() as session:
        stored = await session.get(Approval, approval.id)
        assert stored is not None
        await decide_approval(
            session,
            workspace_id=workspace_id,
            approval=stored,
            decision=DECISION_APPROVE,
            decided_by=decider_id,
        )
        await session.commit()

    decided = await asyncio.wait_for(waiter, timeout=10)
    assert decided.status != APPROVAL_PENDING

    assert pools.waiting_count == 0
    assert pools.active_count == 1
    pools.release(slot)


async def test_saturated_waiting_pool_keeps_turn_in_active_pool(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Насыщение пула ожидания: ход остаётся в активном пуле, счётчик растёт (D9)."""

    pools = _make_pools(monkeypatch, active=2, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    first_session, first_turn, first_call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    first_approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=first_session,
        turn=first_turn,
        call=first_call,
    )
    second_session, second_turn, second_call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    second_approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=second_session,
        turn=second_turn,
        call=second_call,
    )
    first_slot = await _reserve_turn_slot(pools, first_turn.id)
    second_slot = await _reserve_turn_slot(pools, second_turn.id)

    before = REGISTRY.get_sample_value("worker_waiting_pool_saturated_total") or 0.0

    first_waiter = asyncio.create_task(
        wait_for_decision(
            approval_id=first_approval.id,
            turn_id=first_turn.id,
            workspace_id=workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await _wait_until(lambda: pools.waiting_count == 1)

    second_waiter = asyncio.create_task(
        wait_for_decision(
            approval_id=second_approval.id,
            turn_id=second_turn.id,
            workspace_id=workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await _wait_until(
        lambda: (REGISTRY.get_sample_value("worker_waiting_pool_saturated_total") or 0.0) > before
    )

    # Второй ход остался в активном пуле: активный слот не освобождён.
    assert pools.waiting_count == 1
    assert pools.active_count == 1

    for waiter in (first_waiter, second_waiter):
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    pools.release(first_slot)
    pools.release(second_slot)


async def test_cancelled_turn_releases_waiting_slot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отмена хода во время ожидания освобождает слот пула ожидания (D8)."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=agent_session,
        turn=turn,
        call=call,
    )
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

    stored = await db_session.get(AgentTurn, turn.id)
    assert stored is not None
    stored.cancel_requested = True
    await db_session.commit()

    with pytest.raises(ToolCancelled):
        await asyncio.wait_for(waiter, timeout=10)

    assert pools.waiting_count == 0
    pools.release(slot)


async def test_expired_approval_releases_waiting_slot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Истечение срока ожидания освобождает слот пула ожидания (D8)."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=agent_session,
        turn=turn,
        call=call,
        timeout_seconds=1,
    )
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

    with pytest.raises(ApprovalExpired):
        await asyncio.wait_for(waiter, timeout=10)

    assert pools.waiting_count == 0
    pools.release(slot)


async def test_denied_tool_releases_waiting_slot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отказ человека по подтверждению освобождает слот пула ожидания (D8)."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await _create_approval(
        db_session,
        workspace_id=workspace_id,
        agent_session=agent_session,
        turn=turn,
        call=call,
    )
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

    async with session_factory() as session:
        stored = await session.get(Approval, approval.id)
        assert stored is not None
        await decide_approval(
            session,
            workspace_id=workspace_id,
            approval=stored,
            decision=DECISION_DENY,
            decided_by=decider_id,
        )
        await session.commit()

    decided = await asyncio.wait_for(waiter, timeout=10)
    assert decided.status == APPROVAL_DENIED

    assert pools.waiting_count == 0
    pools.release(slot)
    assert pools.active_count == 0
