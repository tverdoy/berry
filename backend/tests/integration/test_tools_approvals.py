"""Integration-тесты запросов подтверждения: решение, идемпотентность, срок, отмена.

Проверяется сервис approval: запись запроса, события журнала и потока, решение
человека, истечение срока и отмена хода (D4, D10, D11).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    TURN_RUNNING,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
)
from app.core.db import session_scope
from app.core.errors import ConflictError
from app.events.models import Event
from app.identity.models import Workspace
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_CANCELLED as EVENT_APPROVAL_CANCELLED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.office.events import (
    APPROVAL_EXPIRED as EVENT_APPROVAL_EXPIRED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.tools.approvals import (
    DECISION_APPROVE,
    DECISION_DENY,
    cancel_approval,
    cancel_pending_approvals,
    create_approval,
    decide_approval,
    expire_approval,
    wait_for_decision,
)
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_KIND_BUILTIN,
    ApprovalExpired,
    ToolCancelled,
)
from app.tools.models import AgentToolCall, ToolApproval
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

ARGUMENTS = {"command": "cat /etc/shadow"}


@pytest.fixture
async def decider_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """Пользователь, принимающий решение: владелец workspace (D4)."""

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


async def _events(db_session: AsyncSession, event_type: str) -> list[dict[str, object]]:
    result = await db_session.execute(
        select(AgentStreamEvent).where(AgentStreamEvent.type == event_type)
    )
    return [dict(item.data) for item in result.scalars().all()]


async def _journal(db_session: AsyncSession, event_type: str) -> list[Event]:
    """События журнала по типу: payload проверяется на отсутствие лишних данных."""

    result = await db_session.execute(select(Event).where(Event.type == event_type))
    return list(result.scalars().all())


async def _reload(db_session: AsyncSession, approval_id: uuid.UUID) -> ToolApproval:
    """Читает запрос заново: решение могли принять в другой сессии."""

    result = await db_session.execute(
        select(ToolApproval)
        .where(ToolApproval.id == approval_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def test_approval_is_created_with_events(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Запрос создан в статусе pending, события опубликованы, аргументов в них нет."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )
    await db_session.commit()

    assert approval.status == APPROVAL_PENDING
    assert approval.expires_at > datetime.now(UTC)
    stored = await _reload(db_session, approval.id)
    assert stored is not None
    assert stored.arguments == ARGUMENTS

    events = await _journal(db_session, EVENT_APPROVAL_REQUESTED)
    assert len(events) == 1
    assert events[0].payload["tool_name"] == "shell_exec"
    assert "arguments" not in events[0].payload
    assert "command" not in str(events[0].payload)

    stream = await _events(db_session, STREAM_APPROVAL_REQUESTED)
    assert len(stream) == 1
    assert stream[0]["approval_id"] == str(approval.id)
    assert "arguments" not in stream[0]


async def test_approval_records_decision_and_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Подтверждение человека фиксируется в состоянии и в журнале."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )

    decided = await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=decider_id,
        comment="можно",
    )
    await db_session.commit()

    assert decided.status == APPROVAL_APPROVED
    assert decided.decided_by == decider_id
    assert decided.comment == "можно"
    assert decided.decided_at is not None

    events = await _journal(db_session, EVENT_APPROVAL_APPROVED)
    assert len(events) == 1
    assert events[0].payload["status"] == APPROVAL_APPROVED
    assert events[0].payload["comment_length"] == len("можно")
    assert "можно" not in str(events[0].payload)

    stream = await _events(db_session, STREAM_APPROVAL_RESOLVED)
    assert len(stream) == 1
    assert stream[0]["comment"] == "можно"


async def test_denial_is_recorded(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отклонение человека сохраняется с комментарием."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )

    decided = await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_DENY,
        decided_by=decider_id,
        comment="не нужно",
    )
    await db_session.commit()

    assert decided.status == APPROVAL_DENIED
    assert decided.comment == "не нужно"
    events = await _journal(db_session, EVENT_APPROVAL_DENIED)
    assert len(events) == 1
    assert events[0].payload["status"] == APPROVAL_DENIED


async def test_second_decision_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторное решение по решённому запросу отклоняется конфликтом (409)."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=decider_id,
    )
    await db_session.commit()

    with pytest.raises(ConflictError):
        await decide_approval(
            db_session,
            workspace_id=workspace_id,
            approval=approval,
            decision=DECISION_DENY,
            decided_by=decider_id,
        )


async def test_expired_approval_is_published(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истечение срока переводит запрос в expired и публикует событие аудита."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )

    expired = await expire_approval(db_session, workspace_id=workspace_id, approval=approval)
    await db_session.commit()

    assert expired.status == APPROVAL_EXPIRED
    assert len(await _journal(db_session, EVENT_APPROVAL_EXPIRED)) == 1


async def test_cancelled_approval_is_published(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена хода переводит запрос в cancelled и публикует событие аудита."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )

    cancelled = await cancel_approval(db_session, workspace_id=workspace_id, approval=approval)
    await db_session.commit()

    assert cancelled.status == APPROVAL_CANCELLED
    assert len(await _journal(db_session, EVENT_APPROVAL_CANCELLED)) == 1


async def test_pending_approvals_are_cancelled_with_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Завершение хода отменяет ожидающие запросы (D4, D17)."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )

    cancelled = await cancel_pending_approvals(
        db_session, workspace_id=workspace_id, turn_id=turn.id
    )
    await db_session.commit()

    assert cancelled == 1
    assert approval.status == APPROVAL_CANCELLED


async def test_wait_returns_after_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Исполнитель дожидается решения и получает подтверждение."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
    )
    await db_session.commit()

    waiting = asyncio.create_task(
        wait_for_decision(
            approval_id=approval.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            poll_seconds=0.05,
        )
    )
    await asyncio.sleep(0.1)
    async with session_scope() as scope:
        stored = await scope.get(ToolApproval, approval.id)
        assert stored is not None
        await decide_approval(
            scope,
            workspace_id=workspace_id,
            approval=stored,
            decision=DECISION_APPROVE,
            decided_by=decider_id,
        )

    decision = await asyncio.wait_for(waiting, timeout=5)

    assert decision.status == APPROVAL_APPROVED


async def test_wait_expires_after_timeout(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истечение срока поднимает ошибку и переводит запрос в expired."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
        timeout_seconds=0,
    )
    await db_session.commit()

    with pytest.raises(ApprovalExpired):
        await wait_for_decision(
            approval_id=approval.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            poll_seconds=0.05,
        )

    stored = await _reload(db_session, approval.id)
    assert stored is not None
    assert stored.status == APPROVAL_EXPIRED


async def test_wait_cancels_when_turn_is_cancelled(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена хода во время ожидания переводит запрос в cancelled."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
        deadline=datetime.now(UTC) + timedelta(minutes=5),
    )
    turn.cancel_requested = True
    await db_session.commit()

    with pytest.raises(ToolCancelled):
        await wait_for_decision(
            approval_id=approval.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            poll_seconds=0.05,
        )

    stored = await _reload(db_session, approval.id)
    assert stored is not None
    assert stored.status == APPROVAL_CANCELLED


async def test_wait_reports_cancellation_when_expiry_loses_the_race(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отмена, пришедшая раньше истечения срока, не превращается в таймаут (D4)."""

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments=ARGUMENTS,
        timeout_seconds=0,
    )
    await db_session.commit()

    async def cancelled_first(*_args: object, **_kwargs: object) -> bool:
        async with session_scope() as scope:
            stored = await scope.get(ToolApproval, approval.id)
            assert stored is not None
            await cancel_approval(scope, workspace_id=workspace_id, approval=stored)
        return False

    monkeypatch.setattr("app.tools.approvals._expire_in_own_transaction", cancelled_first)

    with pytest.raises(ToolCancelled):
        await wait_for_decision(
            approval_id=approval.id,
            turn_id=turn.id,
            workspace_id=workspace_id,
            poll_seconds=0.05,
        )

    stored = await _reload(db_session, approval.id)
    assert stored.status == APPROVAL_CANCELLED
