"""Приёмка задачи v2: durable suspend, создание подтверждения, решение человека, срок и отмена.

В v2 тулз `request_acceptance` не блокирует слот воркера polling-циклом: при валидном вызове
он поднимает `TurnSuspendRequested(wait_kind="task_acceptance")`, а `OfficeApprovalService`
атомарно создаёт `Approval(kind="task_acceptance")`, переводит задачу в `awaiting_acceptance`
и уведомляет участников с правом решения. Подтверждение переводит задачу в `done`, отклонение
возвращает задачу в `in_progress`, просрочка переводит запрос в `expired`, отмена задачи
отменяет ожидающее подтверждение, а роль без тулза получает `tool_not_found`.
"""

from __future__ import annotations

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
from app.core.errors import ConflictError
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.approvals import DECISION_APPROVE, DECISION_DENY, decide_approval
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_TASK_DONE,
    STEP_RUNNING,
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
from app.office.tools.provider import OfficeApprovalBackend
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.tools.contracts import (
    ToolCallRequest,
    ToolRunContext,
    TurnSuspendRequested,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.registry import build_registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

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
    previous = get_recipient_resolver()
    set_recipient_resolver(ProjectRecipientResolver())
    try:
        yield
    finally:
        set_recipient_resolver(previous)


@pytest.fixture
async def team(db_session: AsyncSession) -> OfficeTeam:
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
    return ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        tool_call_id=uuid.uuid4(),
        deadline=deadline,
    )


async def _create_acceptance(
    db_session: AsyncSession,
    *,
    team: OfficeTeam,
    graph: StepGraph,
    deadline: datetime | None = None,
) -> Approval:
    approval_id = await OfficeApprovalBackend().create_acceptance_approval(
        db_session,
        workspace_id=team.workspace_id,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        summary=SUMMARY,
        deadline=deadline,
    )
    await db_session.commit()
    approval = await db_session.get(Approval, approval_id, populate_existing=True)
    assert approval is not None
    return approval


async def test_request_suspends_and_moves_task_to_awaiting_acceptance(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """`request_acceptance` сигнализирует durable suspend, сервис переводит задачу в приёмку."""

    with pytest.raises(TurnSuspendRequested) as excinfo:
        await RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    assert excinfo.value.wait_kind == APPROVAL_KIND_TASK_ACCEPTANCE
    assert excinfo.value.extra["summary"] == SUMMARY

    approval = await _create_acceptance(db_session, team=team, graph=graph)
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


async def test_approved_acceptance_moves_task_to_done(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Подтверждение приёмки: `approved`, задача переходит в `done` (`change_task_status`)."""

    from app.office.tasks import change_task_status

    approval = await _create_acceptance(db_session, team=team, graph=graph)
    await decide_approval(
        db_session,
        workspace_id=team.workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=team.users["admin"],
        comment="Принято",
    )
    task = await db_session.get(Task, graph.task_id)
    assert task is not None
    await change_task_status(
        db_session, workspace_id=team.workspace_id, task=task, new_status=TASK_DONE
    )
    await db_session.commit()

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


async def test_denied_acceptance_records_comment_length_without_leak(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Отклонение: статус `denied`, комментарий сохранён, в журнал идёт только его длина."""

    approval = await _create_acceptance(db_session, team=team, graph=graph)
    await decide_approval(
        db_session,
        workspace_id=team.workspace_id,
        approval=approval,
        decision=DECISION_DENY,
        decided_by=team.users["owner"],
        comment=DENIED_COMMENT,
    )
    await db_session.commit()

    stored = await db_session.get(Approval, approval.id, populate_existing=True)
    assert stored is not None
    assert stored.comment == DENIED_COMMENT

    denied = await read_events(db_session, event_type=EVENT_APPROVAL_DENIED)
    assert len(denied) == 1
    assert denied[0].payload["comment_length"] == len(DENIED_COMMENT)
    assert DENIED_COMMENT not in str(denied[0].payload)


async def test_expired_acceptance_commits_expired_before_409(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Истёкший срок приёмки фиксирует `expired` и `approval.expired` до ответа 409."""

    deadline = datetime.now(UTC) - timedelta(seconds=1)
    approval = await _create_acceptance(db_session, team=team, graph=graph, deadline=deadline)

    approval_id = approval.id
    with pytest.raises(ConflictError):
        await decide_approval(
            db_session,
            workspace_id=team.workspace_id,
            approval=approval,
            decision=DECISION_APPROVE,
            decided_by=team.users["owner"],
        )

    db_session.expire_all()
    stored = await db_session.get(Approval, approval_id, populate_existing=True)
    assert stored is not None
    assert stored.status == APPROVAL_EXPIRED
    expired = await read_events(db_session, event_type=EVENT_APPROVAL_EXPIRED)
    assert len(expired) == 1
    assert expired[0].payload["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE


async def test_cancelled_task_cancels_pending_acceptance(
    db_session: AsyncSession,
    team: OfficeTeam,
    graph: StepGraph,
    request_context: None,
) -> None:
    """Отмена задачи при ожидании приёмки переводит подтверждение в `cancelled`."""

    approval = await _create_acceptance(db_session, team=team, graph=graph)
    task = await db_session.get(Task, graph.task_id)
    assert task is not None
    await cancel_task(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        cancelled_by=team.users["owner"],
    )
    await db_session.commit()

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
    """Вне задачи приёмка не запрашивается: `invalid_arguments`."""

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
    """Пустое описание результата: `invalid_arguments`, запрос не создаётся."""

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
    """Роль без `request_acceptance` в наборе получает `tool_not_found`."""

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
