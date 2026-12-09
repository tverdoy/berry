"""Integration-тесты запросов подтверждения: решение, идемпотентность, срок, отмена.

Проверяется сервис approval: запись запроса, события журнала и потока, решение
человека, истечение срока и отмена хода (D4, D10, D11).
"""

from __future__ import annotations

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
from app.core.errors import ConflictError
from app.events.models import Event
from app.identity.models import Workspace
from app.office.approvals import (
    DECISION_APPROVE,
    DECISION_DENY,
    cancel_approval,
    cancel_pending_approvals,
    create_approval,
    decide_approval,
    expire_approval,
)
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
from app.office.models import Approval
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_KIND_BUILTIN,
)
from app.tools.models import AgentToolCall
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


async def _reload(db_session: AsyncSession, approval_id: uuid.UUID) -> Approval:
    """Читает запрос заново: решение могли принять в другой сессии."""

    result = await db_session.execute(
        select(Approval).where(Approval.id == approval_id).execution_options(populate_existing=True)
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
    """Решение человека по `waiting_human` ходу переводит approval и ставит `agent.resume_turn`."""

    from app.agent.models import TURN_WAITING_HUMAN
    from app.agent.turns import RESUME_TURN_JOB
    from app.worker.models import Job

    agent_session, turn, call = await _seed_call(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    turn.status = TURN_WAITING_HUMAN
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

    decided = await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=decider_id,
    )
    await db_session.commit()

    assert decided.status == APPROVAL_APPROVED
    jobs = list(
        (await db_session.execute(select(Job).where(Job.type == RESUME_TURN_JOB))).scalars().all()
    )
    assert any(job.payload.get("turn_id") == str(turn.id) for job in jobs)


async def test_wait_expires_after_timeout(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Попытка решить просроченный approval фиксирует `expired` в БД ДО возврата 409."""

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
    approval_id = approval.id
    await db_session.commit()

    with pytest.raises(ConflictError):
        await decide_approval(
            db_session,
            workspace_id=workspace_id,
            approval=approval,
            decision=DECISION_APPROVE,
            decided_by=decider_id,
        )
    await db_session.rollback()

    stored = await _reload(db_session, approval_id)
    assert stored is not None
    assert stored.status == APPROVAL_EXPIRED


async def test_wait_cancels_when_turn_is_cancelled(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена подтверждения переводит запрос в `cancelled` и публикует событие."""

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
    await db_session.commit()

    await cancel_approval(db_session, workspace_id=workspace_id, approval=approval)
    await db_session.commit()

    stored = await _reload(db_session, approval.id)
    assert stored is not None
    assert stored.status == APPROVAL_CANCELLED


async def test_expire_does_not_override_cancelled_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена, пришедшая раньше истечения срока, не превращается в `expired` (D4)."""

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
    await cancel_approval(db_session, workspace_id=workspace_id, approval=approval)
    await db_session.commit()

    await expire_approval(db_session, workspace_id=workspace_id, approval=approval)
    await db_session.commit()

    stored = await _reload(db_session, approval.id)
    assert stored.status == APPROVAL_CANCELLED
