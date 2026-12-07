"""Ожидание человека в шаге: переходы статусов, события и наблюдаемость (D5, D11).

Проверяется подключение вопроса и приёмки к шагу: шаг уходит в `waiting_human`, задача —
в `blocked_on_human` или `awaiting_acceptance`, ответ человека и решение по приёмке
возвращают шаг в `running`, а тексты задачи, вопроса, ответа и значения payload handoff не
попадают в события, метрики, логи и спаны.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.core.config import Settings
from app.core.errors import ValidationError
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.observability.diagnostics import clear_span_buffer, span_records
from app.observability.tracing import configure_tracing
from app.office.approvals import DECISION_APPROVE, decide_approval
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    QUESTION_ANSWERED,
    QUESTION_PENDING,
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_SUCCEEDED,
    STEP_WAITING_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.events import (
    TASK_STEP_RESUMED as EVENT_TASK_STEP_RESUMED,
)
from app.office.events import (
    TASK_STEP_STATUS_CHANGED as EVENT_TASK_STEP_STATUS_CHANGED,
)
from app.office.models import Approval, Question, Task, TaskStep
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.questions import answer_question, create_question
from app.office.roles import ROLE_ANALYST, ROLE_TEAM_LEAD
from app.office.runner import step_span
from app.office.steps import (
    STEP_REASON_ACCEPTANCE,
    STEP_REASON_QUESTION,
    STEP_REASON_TURN_STARTED,
    finish_step,
    mark_step_running,
    resume_step,
    wait_for_human,
)
from app.office.tools.request_acceptance import RequestAcceptanceTool
from app.tools.contracts import ToolRunContext
from prometheus_client import REGISTRY, generate_latest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import TEST_DATABASE_URL
from tests.helpers import read_events

# Тексты задачи, handoff, вопроса, ответа и описания результата: в наблюдаемость не попадают.
TASK_TITLE = "Секретное название задачи офиса"
HANDOFF_VALUE = "Секретная цель handoff"
QUESTION_TEXT = "Секретный вопрос роли человеку"
ANSWER_TEXT = "Секретный ответ человека"
SUMMARY = "Секретное описание результата приёмки"

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="INFO",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)


@dataclass(slots=True)
class Team:
    """Workspace с участниками ролей owner, admin, member и viewer."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    users: dict[str, uuid.UUID]


@dataclass(slots=True)
class Graph:
    """Задача со шагом аналитика, сессией роли и ходом."""

    task_id: uuid.UUID
    step_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID


@pytest.fixture(scope="module", autouse=True)
def enable_tracing() -> None:
    """Включает трассировку для модуля: провайдер создаётся один раз на процесс."""

    configure_tracing(TRACED_SETTINGS)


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
async def team(db_session: AsyncSession) -> Team:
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

    return Team(workspace_id=workspace.id, project_id=project.id, users=users)


@pytest.fixture
async def graph(db_session: AsyncSession, team: Team) -> Graph:
    """Задача со шагом аналитика в `queued`, сессией роли и ходом."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title=TASK_TITLE,
        description=TASK_TITLE,
        status=TASK_IN_PROGRESS,
        current_role=ROLE_ANALYST,
    )
    db_session.add(task)
    await db_session.flush()

    step = TaskStep(
        task_id=task.id,
        seq=1,
        role_key=ROLE_ANALYST,
        status=STEP_QUEUED,
        from_role=ROLE_TEAM_LEAD,
        input_payload={"summary": HANDOFF_VALUE, "payload": {"goal": HANDOFF_VALUE}},
    )
    db_session.add(step)
    await db_session.flush()

    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()

    turn = AgentTurn(session_id=role_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()

    step.session_id = role_session.id
    step.turn_id = turn.id
    await db_session.flush()
    await db_session.commit()

    return Graph(
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
    )


async def _task_and_step(session: AsyncSession, graph: Graph) -> tuple[Task, TaskStep]:
    """Задача и шаг графа: сервисы шага и вопроса работают с ними."""

    task = await session.get(Task, graph.task_id, populate_existing=True)
    step = await session.get(TaskStep, graph.step_id, populate_existing=True)
    assert task is not None
    assert step is not None
    return task, step


async def _ask(session: AsyncSession, *, team: Team, graph: Graph) -> Question:
    """Создаёт вопрос роли человеку: шаг и задача уходят в ожидание."""

    task, step = await _task_and_step(session, graph)
    return await create_question(
        session,
        workspace_id=team.workspace_id,
        task=task,
        step=step,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        question=QUESTION_TEXT,
        context="Что уже сделано",
    )


def _context(team: Team, graph: Graph) -> ToolRunContext:
    """Контекст вызова тулза из шага задачи."""

    return ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        tool_call_id=uuid.uuid4(),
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


async def test_turn_start_moves_queued_step_to_running(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Ход шага начат: `queued` -> `running`, событие с причиной `turn_started` (D3)."""

    _, step = await _task_and_step(db_session, graph)
    await mark_step_running(db_session, workspace_id=team.workspace_id, step=step)
    await db_session.commit()

    assert step.status == STEP_RUNNING
    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["previous_status"] == STEP_QUEUED
    assert payload["status"] == STEP_RUNNING
    assert payload["reason"] == STEP_REASON_TURN_STARTED
    assert payload["role_key"] == ROLE_ANALYST
    assert payload["seq"] == 1
    assert TASK_TITLE not in str(payload)
    assert HANDOFF_VALUE not in str(payload)


async def test_repeated_mark_step_running_publishes_nothing(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Повторный перевод шага в `running` не публикует второе событие (D3)."""

    _, step = await _task_and_step(db_session, graph)
    await mark_step_running(db_session, workspace_id=team.workspace_id, step=step)
    await mark_step_running(db_session, workspace_id=team.workspace_id, step=step)
    await db_session.commit()

    assert step.status == STEP_RUNNING
    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED)
    assert len(events) == 1


async def test_question_moves_step_and_task_to_waiting(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Вопрос роли: шаг в `waiting_human`, задача в `blocked_on_human` (D5)."""

    task, step = await _task_and_step(db_session, graph)
    question = await _ask(db_session, team=team, graph=graph)
    await db_session.commit()

    assert question.status == QUESTION_PENDING
    assert step.status == STEP_WAITING_HUMAN
    assert task.status == TASK_BLOCKED_ON_HUMAN

    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED)
    assert [event.payload["reason"] for event in events] == [STEP_REASON_QUESTION]
    assert events[0].payload["status"] == STEP_WAITING_HUMAN
    assert QUESTION_TEXT not in str(events[0].payload)


async def test_answer_returns_step_to_running_and_task_to_in_progress(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Ответ человека: шаг снова в `running`, задача в `in_progress` (D5)."""

    task, step = await _task_and_step(db_session, graph)
    question = await _ask(db_session, team=team, graph=graph)
    await db_session.commit()
    answered = await answer_question(
        db_session,
        question=question,
        answer=ANSWER_TEXT,
        answered_by=team.users["admin"],
    )
    await db_session.commit()

    assert answered.status == QUESTION_ANSWERED
    assert step.status == STEP_RUNNING
    assert task.status == TASK_IN_PROGRESS

    resumed = await read_events(db_session, event_type=EVENT_TASK_STEP_RESUMED)
    assert len(resumed) == 1
    assert resumed[0].payload["previous_status"] == STEP_WAITING_HUMAN
    assert resumed[0].payload["status"] == STEP_RUNNING


async def test_wait_for_human_rejects_unknown_reason(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Неизвестная причина ожидания человека — 400, шаг не меняется (D5)."""

    _, step = await _task_and_step(db_session, graph)

    with pytest.raises(ValidationError) as excinfo:
        await wait_for_human(
            db_session,
            workspace_id=team.workspace_id,
            step=step,
            reason="unknown",
        )
    await db_session.commit()

    assert excinfo.value.status_code == 400
    assert step.status == STEP_QUEUED
    assert await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED) == []


async def test_resume_step_keeps_step_that_does_not_wait_for_human(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Шаг, который не ждёт человека, ответом не возвращается: событий нет (D5)."""

    _, step = await _task_and_step(db_session, graph)
    await mark_step_running(db_session, workspace_id=team.workspace_id, step=step)
    await resume_step(db_session, workspace_id=team.workspace_id, step=step)
    await db_session.commit()

    assert step.status == STEP_RUNNING
    assert await read_events(db_session, event_type=EVENT_TASK_STEP_RESUMED) == []


async def test_wait_for_human_keeps_finished_step(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Шаг в итоговом статусе не уходит в ожидание человека и событий не публикует (D5)."""

    _, step = await _task_and_step(db_session, graph)
    await finish_step(db_session, workspace_id=team.workspace_id, step=step, status=STEP_SUCCEEDED)
    await wait_for_human(
        db_session,
        workspace_id=team.workspace_id,
        step=step,
        reason=STEP_REASON_ACCEPTANCE,
    )
    await db_session.commit()

    assert step.status == STEP_SUCCEEDED
    assert await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED) == []


async def test_question_does_not_touch_task_in_final_status(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Задача в итоговом статусе вопросом не переводится (D3, D5)."""

    task, _ = await _task_and_step(db_session, graph)
    task.status = TASK_DONE
    await db_session.flush()

    question = await _ask(db_session, team=team, graph=graph)
    await db_session.commit()

    assert question.status == QUESTION_PENDING
    assert task.status == TASK_DONE


async def test_acceptance_moves_step_to_waiting_and_approval_resumes(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: Team,
    graph: Graph,
    request_context: None,
) -> None:
    """Приёмка: шаг ждёт человека, подтверждение возвращает шаг в `running`, задача — `done`."""

    calling = asyncio.create_task(
        RequestAcceptanceTool().execute({"summary": SUMMARY}, _context(team, graph))
    )
    approval = await _wait_for_approval(session_factory, turn_id=graph.turn_id)

    assert approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE
    async with session_factory() as scope:
        waiting_step = await scope.get(TaskStep, graph.step_id)
        waiting_task = await scope.get(Task, graph.task_id)
        assert waiting_step is not None
        assert waiting_task is not None
        assert waiting_step.status == STEP_WAITING_HUMAN
        assert waiting_task.status == TASK_AWAITING_ACCEPTANCE

    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STATUS_CHANGED)
    assert [event.payload["reason"] for event in events] == [STEP_REASON_ACCEPTANCE]

    async with session_factory() as scope:
        stored = await scope.get(Approval, approval.id)
        assert stored is not None
        await decide_approval(
            scope,
            workspace_id=team.workspace_id,
            approval=stored,
            decision=DECISION_APPROVE,
            decided_by=team.users["owner"],
        )
        await scope.commit()

    result = await asyncio.wait_for(calling, timeout=10)
    assert result.is_error is False

    step = await db_session.get(TaskStep, graph.step_id, populate_existing=True)
    task = await db_session.get(Task, graph.task_id, populate_existing=True)
    assert step is not None
    assert task is not None
    assert step.status == STEP_RUNNING
    assert task.status == TASK_DONE

    resumed = await read_events(db_session, event_type=EVENT_TASK_STEP_RESUMED)
    assert len(resumed) == 1
    assert resumed[0].payload["status"] == STEP_RUNNING


async def test_step_span_carries_identifiers_without_content(
    db_session: AsyncSession, team: Team, graph: Graph, request_context: None
) -> None:
    """Спан `office.step` содержит идентификаторы шага и не содержит содержимого (D11)."""

    _, step = await _task_and_step(db_session, graph)
    clear_span_buffer()

    with step_span(step=step) as span:
        trace_id = f"{span.get_span_context().trace_id:032x}"

    spans = [record for record in span_records([trace_id]) if record["name"] == "office.step"]
    assert len(spans) == 1
    attributes = spans[0]["attributes"]
    assert attributes["office.task_id"] == str(graph.task_id)
    assert attributes["office.step_id"] == str(graph.step_id)
    assert attributes["office.step_seq"] == 1
    assert attributes["office.role_key"] == ROLE_ANALYST
    assert attributes["office.session_id"] == str(graph.session_id)
    assert attributes["office.turn_id"] == str(graph.turn_id)
    assert TASK_TITLE not in str(attributes)
    assert HANDOFF_VALUE not in str(attributes)
    assert QUESTION_TEXT not in str(attributes)


async def test_step_waiting_keeps_texts_out_of_events_metrics_logs_and_spans(
    db_session: AsyncSession,
    team: Team,
    graph: Graph,
    request_context: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ожидание человека не выносит тексты задачи, handoff, вопроса и ответа в наблюдаемость."""

    caplog.set_level(logging.INFO)
    _, step = await _task_and_step(db_session, graph)
    clear_span_buffer()

    question = await _ask(db_session, team=team, graph=graph)
    await db_session.commit()
    with step_span(step=step) as span:
        trace_id = f"{span.get_span_context().trace_id:032x}"
    await answer_question(
        db_session,
        question=question,
        answer=ANSWER_TEXT,
        answered_by=team.users["admin"],
    )
    await db_session.commit()

    secrets = (TASK_TITLE, HANDOFF_VALUE, QUESTION_TEXT, ANSWER_TEXT)

    events = await read_events(db_session)
    assert events
    for event in events:
        for secret in secrets:
            assert secret not in str(event.payload)

    exposition = generate_latest(REGISTRY).decode("utf-8")
    spans = span_records([trace_id])
    assert spans
    for secret in secrets:
        assert secret not in exposition
        assert secret not in caplog.text
        for record in spans:
            assert secret not in str(record["attributes"])
