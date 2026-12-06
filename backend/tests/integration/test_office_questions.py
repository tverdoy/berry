"""Вопросы роли человеку: создание, ответ, срок, отмена и запрет второго вопроса (D5, D11).

Проверяется сервис вопросов: вопрос создаётся со сроком и событиями журнала и
потока, ответ человека переводит вопрос в `answered`, истечение срока — в
`expired`, отмена хода — в `cancelled`, второй ожидающий вопрос в шаге
отклоняется, а текст вопроса и ответа в журнал и метрики не попадает. Отдельно
проверяется тулз `ask_human`: вне шага задачи он отклоняется, в шаге создаёт
вопрос и возвращает модели ответ.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    STREAM_QUESTION_ANSWERED,
    STREAM_QUESTION_ASKED,
    TURN_RUNNING,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
)
from app.core.errors import ConflictError
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.contracts import (
    ERROR_QUESTION_ALREADY_PENDING,
    NOTIFICATION_QUESTION_ASKED,
    QUESTION_ANSWERED,
    QUESTION_CANCELLED,
    QUESTION_EXPIRED,
    QUESTION_PENDING,
    STEP_QUEUED,
    TASK_NEW,
)
from app.office.events import (
    QUESTION_ANSWERED as EVENT_QUESTION_ANSWERED,
)
from app.office.events import (
    QUESTION_ASKED as EVENT_QUESTION_ASKED,
)
from app.office.events import (
    QUESTION_CANCELLED as EVENT_QUESTION_CANCELLED,
)
from app.office.events import (
    QUESTION_EXPIRED as EVENT_QUESTION_EXPIRED,
)
from app.office.models import Notification, Question, Task, TaskStep
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.questions import (
    answer_question,
    cancel_pending_questions,
    create_question,
    list_project_questions,
    wait_for_answer,
)
from app.office.tasks import OfficeValidationError, office_code_of
from app.office.tools.ask_human import AskHumanTool
from app.tools.contracts import QuestionExpired, ToolCancelled, ToolRunContext
from prometheus_client import REGISTRY, generate_latest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import read_events

# Тексты вопроса и ответа: в журнал и метрики они попасть не должны.
QUESTION_TEXT = "Какой вариант разметки выбрать?"
ANSWER_TEXT = "Выбирай второй вариант"

# Поля события вопроса в журнале: только идентификаторы, статус и длина (D11).
EVENT_FIELDS = {
    "entity_type",
    "entity_id",
    "workspace_id",
    "project_id",
    "task_id",
    "step_id",
    "session_id",
    "turn_id",
    "status",
    "expires_at",
}


@dataclass(slots=True)
class OfficeTeam:
    """Workspace с участниками ролей owner, admin, member и viewer."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    users: dict[str, uuid.UUID]


@dataclass(slots=True)
class TaskGraph:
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
async def task_graph(db_session: AsyncSession, team: OfficeTeam) -> TaskGraph:
    """Задача со шагом, сессией роли и ходом: база для проверок вопросов."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Задача офиса",
        description="",
        status=TASK_NEW,
    )
    db_session.add(task)
    await db_session.flush()

    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_QUEUED)
    db_session.add(step)
    await db_session.flush()

    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="analyst",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()

    turn = AgentTurn(session_id=role_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()

    return TaskGraph(
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
    )


async def _graph_objects(db_session: AsyncSession, graph: TaskGraph) -> tuple[Task, TaskStep]:
    """Задача и шаг графа: сервис вопросов работает с ними."""

    task = await db_session.get(Task, graph.task_id)
    step = await db_session.get(TaskStep, graph.step_id)
    assert task is not None
    assert step is not None
    return task, step


async def _ask(
    db_session: AsyncSession,
    *,
    team: OfficeTeam,
    graph: TaskGraph,
    question: str = QUESTION_TEXT,
    context: str | None = "Что сделано и что нужно решить",
    timeout_seconds: int | None = None,
) -> Question:
    """Создаёт вопрос роли человеку."""

    task, step = await _graph_objects(db_session, graph)
    created = await create_question(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        step=step,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        question=question,
        context=context,
        timeout_seconds=timeout_seconds,
    )
    await db_session.commit()
    return created


async def _stream_events(db_session: AsyncSession, event_type: str) -> list[dict[str, object]]:
    result = await db_session.execute(
        select(AgentStreamEvent).where(AgentStreamEvent.type == event_type)
    )
    return [dict(item.data) for item in result.scalars().all()]


async def _stored_questions(db_session: AsyncSession) -> list[Question]:
    result = await db_session.execute(select(Question))
    return list(result.scalars().all())


async def test_question_is_created_with_events_and_notification(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Вопрос создан в статусе pending: события опубликованы, уведомление ушло (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    assert question.status == QUESTION_PENDING
    assert question.question == QUESTION_TEXT
    assert question.workspace_id == team.workspace_id
    assert question.project_id == team.project_id
    assert question.task_id == task_graph.task_id
    assert question.step_id == task_graph.step_id
    assert question.session_id == task_graph.session_id
    assert question.turn_id == task_graph.turn_id
    assert question.expires_at > datetime.now(UTC)

    events = await read_events(db_session, event_type=EVENT_QUESTION_ASKED)
    assert len(events) == 1
    payload = events[0].payload
    assert set(payload) == EVENT_FIELDS
    assert payload["entity_id"] == str(question.id)
    assert payload["task_id"] == str(task_graph.task_id)
    assert payload["step_id"] == str(task_graph.step_id)
    assert payload["turn_id"] == str(task_graph.turn_id)
    assert payload["status"] == QUESTION_PENDING
    assert payload["expires_at"] == question.expires_at.isoformat()

    stream = await _stream_events(db_session, STREAM_QUESTION_ASKED)
    assert len(stream) == 1
    assert stream[0]["question_id"] == str(question.id)
    assert stream[0]["question"] == QUESTION_TEXT

    notifications = list((await db_session.execute(select(Notification))).scalars().all())
    recipients = {notification.user_id for notification in notifications}
    assert recipients == {team.users["owner"], team.users["admin"], team.users["member"]}
    assert team.users["viewer"] not in recipients
    for notification in notifications:
        assert notification.kind == NOTIFICATION_QUESTION_ASKED
        assert notification.question_id == question.id


async def test_answer_moves_question_to_answered(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Ответ человека переводит вопрос в answered и публикует события (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    answered = await answer_question(
        db_session,
        question=question,
        answer=ANSWER_TEXT,
        answered_by=team.users["admin"],
    )
    await db_session.commit()

    assert answered.status == QUESTION_ANSWERED
    assert answered.answer == ANSWER_TEXT
    assert answered.answered_by == team.users["admin"]
    assert answered.answered_at is not None

    events = await read_events(db_session, event_type=EVENT_QUESTION_ANSWERED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(question.id)
    assert payload["status"] == QUESTION_ANSWERED
    assert payload["answered_by"] == str(team.users["admin"])
    assert payload["answer_length"] == len(ANSWER_TEXT)
    assert "answer" not in payload

    stream = await _stream_events(db_session, STREAM_QUESTION_ANSWERED)
    assert len(stream) == 1
    assert stream[0]["question_id"] == str(question.id)
    assert stream[0]["answer"] == ANSWER_TEXT


async def test_second_answer_conflicts(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Повторный ответ отклоняется: 409, ответ не меняется (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)
    await answer_question(
        db_session,
        question=question,
        answer=ANSWER_TEXT,
        answered_by=team.users["admin"],
    )
    await db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        await answer_question(
            db_session,
            question=question,
            answer="Другой ответ",
            answered_by=team.users["owner"],
        )
    await db_session.commit()

    assert excinfo.value.status_code == 409
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.answer == ANSWER_TEXT
    assert len(await read_events(db_session, event_type=EVENT_QUESTION_ANSWERED)) == 1


async def test_second_pending_question_in_step_conflicts(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Второй ожидающий вопрос в шаге: 409 с кодом question_already_pending (D5)."""

    await _ask(db_session, team=team, graph=task_graph)
    task, step = await _graph_objects(db_session, task_graph)

    with pytest.raises(ConflictError) as excinfo:
        await create_question(
            db_session,
            workspace_id=team.workspace_id,
            task=task,
            step=step,
            session_id=task_graph.session_id,
            turn_id=task_graph.turn_id,
            question="Второй вопрос",
        )
    await db_session.commit()

    assert excinfo.value.status_code == 409
    assert office_code_of(excinfo.value) == ERROR_QUESTION_ALREADY_PENDING
    questions = await _stored_questions(db_session)
    assert len(questions) == 1
    assert questions[0].status == QUESTION_PENDING


async def test_empty_question_is_invalid_arguments(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Пустой текст вопроса: 400 с кодом invalid_arguments, вопрос не создан (D5)."""

    task, step = await _graph_objects(db_session, task_graph)

    with pytest.raises(OfficeValidationError) as excinfo:
        await create_question(
            db_session,
            workspace_id=team.workspace_id,
            task=task,
            step=step,
            session_id=task_graph.session_id,
            turn_id=task_graph.turn_id,
            question="   ",
        )
    await db_session.commit()

    assert excinfo.value.status_code == 400
    assert office_code_of(excinfo.value) == "invalid_arguments"
    assert await _stored_questions(db_session) == []


async def test_wait_returns_after_answer(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    task_graph: TaskGraph,
    request_context: None,
) -> None:
    """Ожидание ответа заканчивается ответом человека: вопрос возвращается (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    waiting = asyncio.create_task(
        wait_for_answer(
            question_id=question.id,
            turn_id=task_graph.turn_id,
            workspace_id=team.workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await asyncio.sleep(0.1)
    async with session_factory() as scope:
        stored = await scope.get(Question, question.id)
        assert stored is not None
        await answer_question(
            scope,
            question=stored,
            answer=ANSWER_TEXT,
            answered_by=team.users["admin"],
        )
        await scope.commit()

    answered = await asyncio.wait_for(waiting, timeout=5)

    assert answered.status == QUESTION_ANSWERED
    assert answered.answer == ANSWER_TEXT


async def test_wait_expires_after_timeout(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    task_graph: TaskGraph,
    request_context: None,
) -> None:
    """Истечение срока поднимает ошибку и переводит вопрос в expired (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph, timeout_seconds=0)

    with pytest.raises(QuestionExpired):
        await wait_for_answer(
            question_id=question.id,
            turn_id=task_graph.turn_id,
            workspace_id=team.workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )

    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_EXPIRED
    events = await read_events(db_session, event_type=EVENT_QUESTION_EXPIRED)
    assert len(events) == 1
    assert events[0].payload["status"] == QUESTION_EXPIRED


async def test_wait_cancels_when_turn_is_cancelled(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    task_graph: TaskGraph,
    request_context: None,
) -> None:
    """Отмена хода во время ожидания переводит вопрос в cancelled (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)
    turn = await db_session.get(AgentTurn, task_graph.turn_id)
    assert turn is not None
    turn.cancel_requested = True
    await db_session.commit()

    with pytest.raises(ToolCancelled):
        await wait_for_answer(
            question_id=question.id,
            turn_id=task_graph.turn_id,
            workspace_id=team.workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )

    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_CANCELLED
    events = await read_events(db_session, event_type=EVENT_QUESTION_CANCELLED)
    assert len(events) == 1
    assert events[0].payload["status"] == QUESTION_CANCELLED


async def test_cancel_pending_questions_cancels_waiting_questions(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Завершение хода отменяет его ожидающие вопросы (D5)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    cancelled = await cancel_pending_questions(db_session, turn_id=task_graph.turn_id)
    await db_session.commit()

    assert cancelled == 1
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_CANCELLED


async def test_question_and_answer_text_absent_from_events_and_metrics(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    task_graph: TaskGraph,
    request_context: None,
) -> None:
    """Текст вопроса и ответа не попадают в журнал, метрики и спаны (D11)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    waiting = asyncio.create_task(
        wait_for_answer(
            question_id=question.id,
            turn_id=task_graph.turn_id,
            workspace_id=team.workspace_id,
            session_factory=session_factory,
            poll_seconds=0.05,
        )
    )
    await asyncio.sleep(0.1)
    async with session_factory() as scope:
        stored = await scope.get(Question, question.id)
        assert stored is not None
        await answer_question(
            scope,
            question=stored,
            answer=ANSWER_TEXT,
            answered_by=team.users["admin"],
        )
        await scope.commit()
    await asyncio.wait_for(waiting, timeout=5)

    events = await read_events(
        db_session,
        types=(
            EVENT_QUESTION_ASKED,
            EVENT_QUESTION_ANSWERED,
            EVENT_QUESTION_EXPIRED,
            EVENT_QUESTION_CANCELLED,
        ),
    )
    assert events
    for event in events:
        assert QUESTION_TEXT not in str(event.payload)
        assert ANSWER_TEXT not in str(event.payload)

    # Метрика вопросов: только метка результата, без текста вопроса и ответа.
    sample = REGISTRY.get_sample_value("office_questions_total", {"result": QUESTION_ANSWERED})
    assert sample is not None
    assert sample >= 1
    exposition = generate_latest(REGISTRY).decode("utf-8")
    assert QUESTION_TEXT not in exposition
    assert ANSWER_TEXT not in exposition


async def test_list_project_questions_filters_by_status(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph, request_context: None
) -> None:
    """Список вопросов проекта: фильтр по статусу и лимит (D13)."""

    question = await _ask(db_session, team=team, graph=task_graph)

    pending = await list_project_questions(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        status=QUESTION_PENDING,
    )
    assert [item.id for item in pending] == [question.id]

    answered = await list_project_questions(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        status=QUESTION_ANSWERED,
    )
    assert answered == []

    # Чужой workspace не раскрывается.
    other = await list_project_questions(
        db_session,
        workspace_id=uuid.uuid4(),
        project_id=team.project_id,
    )
    assert other == []


async def test_ask_human_tool_outside_step_is_invalid_arguments(
    db_session: AsyncSession, team: OfficeTeam, request_context: None
) -> None:
    """Вне шага задачи тулз отклоняется: invalid_arguments (D5)."""

    session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Основная сессия",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="analyst",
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
    result = await AskHumanTool().execute({"question": QUESTION_TEXT}, ctx)

    assert result.is_error is True
    assert result.error_code == "invalid_arguments"
    assert await _stored_questions(db_session) == []


async def test_ask_human_tool_returns_answer_to_model(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    team: OfficeTeam,
    task_graph: TaskGraph,
    request_context: None,
) -> None:
    """Тулз создаёт вопрос, ждёт ответа и возвращает его модели (D5)."""

    await db_session.commit()
    ctx = ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        session_id=task_graph.session_id,
        turn_id=task_graph.turn_id,
        tool_call_id=uuid.uuid4(),
    )
    calling = asyncio.create_task(
        AskHumanTool().execute({"question": QUESTION_TEXT, "context": "Контекст"}, ctx)
    )

    question = await _wait_for_question(session_factory, turn_id=task_graph.turn_id)
    async with session_factory() as scope:
        stored = await scope.get(Question, question.id)
        assert stored is not None
        await answer_question(
            scope,
            question=stored,
            answer=ANSWER_TEXT,
            answered_by=team.users["member"],
        )
        await scope.commit()

    result = await asyncio.wait_for(calling, timeout=10)

    assert result.is_error is False
    assert ANSWER_TEXT in result.content
    assert str(question.id) in result.content


async def _wait_for_question(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    turn_id: uuid.UUID,
) -> Question:
    """Ждёт появления вопроса хода: тулз создаёт его в своей транзакции."""

    for _ in range(100):
        async with session_factory() as scope:
            result = await scope.execute(select(Question).where(Question.turn_id == turn_id))
            question = result.scalars().first()
        if question is not None:
            return question
        await asyncio.sleep(0.05)
    raise AssertionError("Вопрос хода не создан")
