"""Приёмка задачи: запрос подтверждения, решение человека, срок и отмена (D5, D6, D7).

Проверяется тулз `request_acceptance`: запрос создаётся в транзакции вызова и переводит
задачу в `awaiting_acceptance`, подтверждение переводит задачу в `done`, отклонение
возвращает модели `acceptance_denied` с комментарием и возвращает задачу в `in_progress`,
истечение срока поднимает `ApprovalExpired` с кодом записи вызова `approval_timeout`,
отмена задачи отменяет ожидающее подтверждение, а роль без тулза получает
`tool_not_found`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.approvals import DECISION_APPROVE, DECISION_DENY, decide_approval
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    ERROR_ACCEPTANCE_DENIED,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_TASK_DONE,
    STEP_RUNNING,
    STEP_WAITING_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
    TASK_DONE,
    TASK_IN_PROGRESS,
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
from app.office.models import Approval, Notification, Task, TaskStep
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.roles import get_role
from app.office.tasks import cancel_task
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.tools.contracts import (
    ApprovalExpired,
    ToolCallRequest,
    ToolCancelled,
    ToolRunContext,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.registry import build_registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import read_events

# Описание результата и комментарий человека: в журнал они попасть не должны.
SUMMARY = "Проверил сценарий входа: всё работает, прошу принять."
DENIED_COMMENT = "Не воспроизводится сценарий с неверным паролем"


@dataclass(slots=True)
class OfficeTeam:
    """Workspace с участниками ролей owner, admin, member и viewer."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    users: dict[str, uuid.UUID]


@dataclass(slots=True)
class StepGraph:
    """Задача со шагом, сессией роли и ходом."""

    task_id: uuid.UUID
    step_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID


@pytest.fixture(autouse=True)
def recipient_resolver() -> Iterator[None]:
    """Резолвер получателей: слой идентичности, как в точках композиции."""

    previous = get_recipient_resolver()
    set_recipient_resolver(ProjectRecipientResolver())
    try:
        yield
    finally:
        set_recipient_resolver(previous)


@pytest.fixture
async def team(db_session: AsyncSession) -> OfficeTeam:
    """Workspace с участниками ролей owner, admin, member и viewer."""

    users: dict[str, uuid.UUID] = {}
    for role in ("owner", "admin", "member", "viewer"):
        user = User(username=f"{role}-{uuid.uuid4().hex[:8]}", password_hash="hash")
        db_session.add(user)
        await db_session.flush()
        users[role] = user.id

    workspace = Workspace(
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        created_by=users["owner"],
    )
    db_session.add(workspace)
    await db_session.flush()

    for role, user_id in users.items():
        db_session.add(Membership(workspace_id=workspace.id, user_id=user_id, role=role))
    await db_session.flush()

    project = Project(workspace_id=workspace.id, name="Product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()

    return OfficeTeam(workspace_id=workspace.id, project_id=project.id, users=users)


@pytest.fixture
async def graph(db_session: AsyncSession, team: OfficeTeam) -> StepGraph:
    """Задача со шагом тестировщика, сессией роли и ходом."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Задача офиса",
        description="",
        status=TASK_IN_PROGRESS,
        current_role="tester",
    )
    db_session.add(task)
    await db_session.flush()

    step = TaskStep(task_id=task.id, seq=1, role_key="tester", status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()

    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="tester",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()

    turn = AgentTurn(session_id=role_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()

    return StepGraph(
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
    )


def _context(
    team: OfficeTeam, graph: StepGraph, *, deadline: datetime | None = None
) -> ToolRunContext:
    """Контекст вызова тулза из шага задачи."""

    return ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        tool_call_id=uuid.uuid4(),
        deadline=deadline,
    )


async def _wait_for_approval(
    session_factory: async_sessionmaker[AsyncSession], *, turn_id: uuid.UUID
) -> Approval:
    """Ждёт появления запроса приёмки: тулз создаёт его в своей транзакции."""

    for _ in range(100):
        async with session_factory() as scope:
            result = await scope.execute(select(Approval).where(Approval.turn_id == turn_id))
            approval = result.scalars().first()
        if approval is not None:
            return approval
        await asyncio.sleep(0.05)
    raise AssertionError("Запрос приёмки не создан")


async def _decide(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    team: OfficeTeam,
    approval_id: uuid.UUID,
    decision: str,
    decided_by: uuid.UUID,
    comment: str | None = None,
) -> Approval:
    """Решение человека по запросу приёмки в отдельной транзакции."""

    async with session_factory() as scope:
        approval = await scope.get(Approval, approval_id)
        assert approval is not None
        decided = await decide_approval(
            scope,
            workspace_id=team.workspace_id,
            approval=approval,
            decision=decision,
            decided_by=decided_by,
            comment=comment,
        )
        await scope.commit()
        return decided


async def test_request_moves_task_to_awaiting_acceptance_and_notifies(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Запрос приёмки создан: задача ждёт человека, участники с правом решения уведомлены."""

    calling = asyncio.create_task(
        RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    )
    approval = await _wait_for_approval(session_factory, turn_id=graph.turn_id)

    assert approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE
    assert approval.status == APPROVAL_PENDING
    assert approval.summary == SUMMARY
    assert approval.task_id == graph.task_id
    assert approval.step_id == graph.step_id
    assert approval.tool_call_id is None

    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_AWAITING_ACCEPTANCE

    notifications = list(
        (
            await db_session.execute(
                select(Notification).where(Notification.approval_id == approval.id)
            )
        )
        .scalars()
        .all()
    )
    assert {notification.user_id for notification in notifications} == {
        team.users["owner"],
        team.users["admin"],
    }
    for notification in notifications:
        assert notification.kind == NOTIFICATION_ACCEPTANCE_REQUESTED

    requested = await read_events(db_session, event_type=EVENT_APPROVAL_REQUESTED)
    assert len(requested) == 1
    assert requested[0].payload["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE
    assert "summary" not in requested[0].payload

    await _decide(
        session_factory,
        team=team,
        approval_id=approval.id,
        decision=DECISION_APPROVE,
        decided_by=team.users["owner"],
    )
    await asyncio.wait_for(calling, timeout=10)


async def test_approved_acceptance_moves_task_to_done(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Подтверждение приёмки: модель получает успех, задача переходит в done."""

    calling = asyncio.create_task(
        RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    )
    approval = await _wait_for_approval(session_factory, turn_id=graph.turn_id)
    await _decide(
        session_factory,
        team=team,
        approval_id=approval.id,
        decision=DECISION_APPROVE,
        decided_by=team.users["admin"],
        comment="Принято",
    )

    result = await asyncio.wait_for(calling, timeout=10)

    assert result.is_error is False
    assert APPROVAL_APPROVED in result.content
    assert str(approval.id) in result.content

    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_DONE
    stored = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored is not None
    assert stored.status == APPROVAL_APPROVED
    assert stored.decided_by == team.users["admin"]

    approved = await read_events(db_session, event_type=EVENT_APPROVAL_APPROVED)
    assert len(approved) == 1
    assert approved[0].payload["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE
    assert "comment" not in approved[0].payload

    done_notifications = list(
        (
            await db_session.execute(
                select(Notification).where(
                    Notification.task_id == graph.task_id,
                    Notification.kind == NOTIFICATION_TASK_DONE,
                )
            )
        )
        .scalars()
        .all()
    )
    assert done_notifications


async def test_denied_acceptance_returns_error_and_resumes_task(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Отклонение: модель получает acceptance_denied с комментарием, ход продолжается."""

    calling = asyncio.create_task(
        RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    )
    approval = await _wait_for_approval(session_factory, turn_id=graph.turn_id)
    # Ожидание человека переводит шаг в waiting_human (задача 8.2).
    async with session_factory() as scope:
        waiting = await scope.get(TaskStep, graph.step_id)
        assert waiting is not None
        assert waiting.status == STEP_WAITING_HUMAN
    await _decide(
        session_factory,
        team=team,
        approval_id=approval.id,
        decision=DECISION_DENY,
        decided_by=team.users["owner"],
        comment=DENIED_COMMENT,
    )

    result = await asyncio.wait_for(calling, timeout=10)

    assert result.is_error is True
    assert result.error_code == ERROR_ACCEPTANCE_DENIED
    assert DENIED_COMMENT in result.content

    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_IN_PROGRESS
    step = await db_session.get(TaskStep, graph.step_id, populate_existing=True)
    assert step is not None
    assert step.status == STEP_RUNNING

    denied = await read_events(db_session, event_type=EVENT_APPROVAL_DENIED)
    assert len(denied) == 1
    assert denied[0].payload["comment_length"] == len(DENIED_COMMENT)
    assert DENIED_COMMENT not in str(denied[0].payload)


async def test_expired_acceptance_fails_turn_with_approval_timeout(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Истёкший срок приёмки: подтверждение expired, ход отказывает с approval_timeout."""

    deadline = datetime.now(UTC) - timedelta(seconds=1)

    with pytest.raises(ApprovalExpired) as excinfo:
        await RequestAcceptanceTool().execute(
            {"summary": SUMMARY}, _context(team, graph, deadline=deadline)
        )

    assert excinfo.value.call_error_code == "approval_timeout"
    assert excinfo.value.code == "approval_expired"

    approvals = list(
        (await db_session.execute(select(Approval).where(Approval.turn_id == graph.turn_id)))
        .scalars()
        .all()
    )
    assert [approval.status for approval in approvals] == [APPROVAL_EXPIRED]
    expired = await read_events(db_session, event_type=EVENT_APPROVAL_EXPIRED)
    assert len(expired) == 1
    assert expired[0].payload["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE


async def test_cancelled_task_cancels_pending_acceptance(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Отмена задачи при ожидании приёмки: подтверждение cancelled, вызов отменён."""

    calling = asyncio.create_task(
        RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    )
    approval = await _wait_for_approval(session_factory, turn_id=graph.turn_id)

    async with session_factory() as scope:
        task = await scope.get(Task, graph.task_id)
        assert task is not None
        await cancel_task(
            scope,
            workspace_id=team.workspace_id,
            task=task,
            cancelled_by=team.users["owner"],
        )
        await scope.commit()

    with pytest.raises(ToolCancelled):
        await asyncio.wait_for(calling, timeout=10)

    stored = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored is not None
    assert stored.status == APPROVAL_CANCELLED
    cancelled = await read_events(db_session, event_type=EVENT_APPROVAL_CANCELLED)
    assert len(cancelled) == 1
    assert cancelled[0].payload["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE


async def test_tool_outside_step_is_invalid_arguments(
    db_session: AsyncSession,
    team: OfficeTeam,
    request_context: None,
) -> None:
    """Вне шага задачи приёмка не запрашивается: invalid_arguments."""

    session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Основная сессия",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="tester",
    )
    db_session.add(session)
    await db_session.flush()
    turn = AgentTurn(session_id=session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()

    ctx = ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        session_id=session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
    )
    result = await RequestAcceptanceTool().execute({"summary": SUMMARY}, ctx)

    assert result.is_error is True
    assert result.error_code == "invalid_arguments"
    assert list((await db_session.execute(select(Approval))).scalars().all()) == []


async def test_empty_summary_is_invalid_arguments(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Пустое описание результата: invalid_arguments, запрос не создаётся."""

    result = await RequestAcceptanceTool().execute({"summary": "   "}, _context(team, graph))

    assert result.is_error is True
    assert result.error_code == "invalid_arguments"
    assert list((await db_session.execute(select(Approval))).scalars().all()) == []
    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_IN_PROGRESS


async def test_role_without_acceptance_tool_gets_tool_not_found(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Роль без request_acceptance в наборе получает tool_not_found (D2)."""

    analyst = get_role("analyst")
    assert analyst is not None
    registry = await build_registry(
        db_session,
        project_id=team.project_id,
        builtins={"request_acceptance": RequestAcceptanceTool()},
        role=analyst.to_context(),
    )
    assert registry.get("request_acceptance") is None

    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            session_id=graph.session_id,
            turn_id=graph.turn_id,
            registry=registry,
        )
    )
    try:
        outcome = await executor.execute(
            ToolCallRequest(
                name="request_acceptance",
                arguments={"summary": SUMMARY},
                iteration=1,
                position=1,
                call_id=f"call_{uuid.uuid4().hex}",
            )
        )
    finally:
        await executor.aclose()

    assert outcome.error_code == "tool_not_found"
    assert list((await db_session.execute(select(Approval))).scalars().all()) == []
    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_IN_PROGRESS
