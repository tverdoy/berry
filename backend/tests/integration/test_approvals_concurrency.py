"""Параллельные решения по одному запросу подтверждения: выигрывает ровно одно.

Решение атомарно: конкурирующие решения не переписывают решение человека, второе
получает 409, а в таблице и в журнале остаётся первое решение.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass

import httpx
import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    STREAM_APPROVAL_RESOLVED,
    TURN_RUNNING,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
)
from app.core.errors import ConflictError
from app.events.models import Event
from app.identity.models import Workspace
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.tools.approvals import (
    DECISION_APPROVE,
    DECISION_DENY,
    create_approval,
    decide_approval,
)
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_KIND_BUILTIN,
)
from app.tools.models import AgentToolCall, ToolApproval
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import ClientFactory, bootstrap_owner, csrf_headers, first_workspace_id

ARGUMENTS = {"command": "cat /etc/shadow"}

# Таймаут ожидания конкурирующих решений: тест не должен висеть.
RACE_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class Owner:
    """Владелец workspace: он решает запросы подтверждения."""

    client: httpx.AsyncClient
    csrf: str
    user_id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID


@pytest.fixture
async def owner(client_factory: ClientFactory) -> Owner:
    """Владелец с проектом: через API, как это делает человек."""

    client = await client_factory()
    csrf = await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)
    response = await client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201, response.text
    project_id = uuid.UUID(str(response.json()["id"]))
    me = await client.get("/api/auth/me")
    user_id = uuid.UUID(str(me.json()["user"]["id"]))
    return Owner(
        client=client,
        csrf=csrf,
        user_id=user_id,
        workspace_id=workspace_id,
        project_id=project_id,
    )


@pytest.fixture
async def decider_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """Пользователь, принимающий решение: владелец workspace (D4)."""

    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    assert workspace.created_by is not None
    return workspace.created_by


async def _seed_approval(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> ToolApproval:
    """Сессия, ход, вызов тулза и запрос подтверждения (D4)."""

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
    return approval


async def _reload(db_session: AsyncSession, approval_id: uuid.UUID) -> ToolApproval:
    """Читает запрос заново: решение могли принять в другой транзакции."""

    result = await db_session.execute(
        select(ToolApproval)
        .where(ToolApproval.id == approval_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _decisions(db_session: AsyncSession) -> list[Event]:
    """События журнала о решении: их должно быть ровно одно."""

    result = await db_session.execute(
        select(Event).where(Event.type.in_([EVENT_APPROVAL_APPROVED, EVENT_APPROVAL_DENIED]))
    )
    return list(result.scalars().all())


async def _stream(db_session: AsyncSession) -> list[dict[str, object]]:
    """События потока о решении: их должно быть ровно одно."""

    result = await db_session.execute(
        select(AgentStreamEvent).where(AgentStreamEvent.type == STREAM_APPROVAL_RESOLVED)
    )
    return [dict(item.data) for item in result.scalars().all()]


def _event_type(status: str) -> str:
    """Тип события аудита по итоговому статусу запроса."""

    return EVENT_APPROVAL_APPROVED if status == APPROVAL_APPROVED else EVENT_APPROVAL_DENIED


async def test_parallel_approve_and_deny_resolve_approval_once(
    owner: Owner,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Параллельные подтверждение и отклонение: одно решение и один 409."""

    workspace_id = owner.workspace_id
    project_id = owner.project_id
    approval = await _seed_approval(db_session, workspace_id=workspace_id, project_id=project_id)
    base = f"/api/workspaces/{workspace_id}/projects/{project_id}/approvals/{approval.id}"

    responses = await asyncio.wait_for(
        asyncio.gather(
            owner.client.post(
                f"{base}/approve",
                headers=csrf_headers(owner.csrf),
                json={"comment": "можно"},
            ),
            owner.client.post(
                f"{base}/deny",
                headers=csrf_headers(owner.csrf),
                json={"comment": "не нужно"},
            ),
        ),
        timeout=RACE_TIMEOUT_SECONDS,
    )

    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response for response in responses if response.status_code == 200)
    loser = next(response for response in responses if response.status_code == 409)
    assert loser.json()["error"]["code"] == "conflict"

    body = winner.json()
    assert body["status"] in (APPROVAL_APPROVED, APPROVAL_DENIED)

    stored = await _reload(db_session, approval.id)
    assert stored.status == body["status"]
    assert stored.decided_by == owner.user_id
    assert stored.comment == body["comment"]
    assert stored.decided_at is not None

    events = await _decisions(db_session)
    assert len(events) == 1
    assert events[0].type == _event_type(body["status"])
    assert events[0].payload["decided_by"] == str(owner.user_id)

    stream = await _stream(db_session)
    assert len(stream) == 1
    assert stream[0]["status"] == body["status"]


async def test_parallel_approvals_resolve_approval_once(
    owner: Owner,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Два параллельных подтверждения: одно решение и один 409."""

    workspace_id = owner.workspace_id
    project_id = owner.project_id
    approval = await _seed_approval(db_session, workspace_id=workspace_id, project_id=project_id)
    base = f"/api/workspaces/{workspace_id}/projects/{project_id}/approvals/{approval.id}"

    responses = await asyncio.wait_for(
        asyncio.gather(
            *[
                owner.client.post(
                    f"{base}/approve",
                    headers=csrf_headers(owner.csrf),
                    json={"comment": f"можно-{index}"},
                )
                for index in range(2)
            ]
        ),
        timeout=RACE_TIMEOUT_SECONDS,
    )

    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response for response in responses if response.status_code == 200)
    body = winner.json()
    assert body["status"] == APPROVAL_APPROVED

    stored = await _reload(db_session, approval.id)
    assert stored.status == APPROVAL_APPROVED
    assert stored.comment == body["comment"]

    events = await _decisions(db_session)
    assert len(events) == 1
    assert events[0].type == EVENT_APPROVAL_APPROVED


async def test_parallel_service_decisions_conflict(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    decider_id: uuid.UUID,
    request_context: None,
) -> None:
    """Два решения сервиса одновременно: одно проходит, второе получает конфликт."""

    approval = await _seed_approval(db_session, workspace_id=workspace_id, project_id=project_id)
    barrier = asyncio.Barrier(2)

    async def decide(decision: str) -> str:
        async with session_factory() as session:
            stored = await session.get(ToolApproval, approval.id)
            assert stored is not None
            # Оба решения читают `pending` до того, как кто-то обновит строку.
            await barrier.wait()
            try:
                await decide_approval(
                    session,
                    workspace_id=workspace_id,
                    approval=stored,
                    decision=decision,
                    decided_by=decider_id,
                )
            except ConflictError:
                await session.rollback()
                return "conflict"
            await session.commit()
            return "decided"

    outcomes = await asyncio.wait_for(
        asyncio.gather(decide(DECISION_APPROVE), decide(DECISION_DENY)),
        timeout=RACE_TIMEOUT_SECONDS,
    )

    assert sorted(outcomes) == ["conflict", "decided"]
    stored = await _reload(db_session, approval.id)
    assert stored.status in (APPROVAL_APPROVED, APPROVAL_DENIED)
    assert stored.decided_by == decider_id
    events = await _decisions(db_session)
    assert len(events) == 1
