"""Маршруты вопросов офиса: список проекта, ответ человека, права и возврат шага (D5, D13).

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, ответ требует CSRF,
список отдаёт вопросы проекта с фильтром по статусу и лимитом, повторный ответ — 409,
пустой ответ — 400, вопрос и проект чужого workspace — 404. Отдельно проверяется возврат
шага в `running` после ответа и уведомление участникам с правом ответа.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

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
from app.office.contracts import (
    NOTIFICATION_QUESTION_ASKED,
    QUESTION_ANSWERED,
    QUESTION_PENDING,
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_WAITING_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_IN_PROGRESS,
    TASK_NEW,
)
from app.office.events import (
    QUESTION_ANSWERED as EVENT_QUESTION_ANSWERED,
)
from app.office.events import (
    TASK_STEP_RESUMED as EVENT_TASK_STEP_RESUMED,
)
from app.office.models import Notification, Question, Task, TaskStep
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.questions import create_question
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

# Тип события отказа в доступе: публикуется policy-слоем.
ACCESS_DENIED = "identity.access_denied"

# Тексты вопроса и ответа: в журнал они попасть не должны.
QUESTION_TEXT = "Какой вариант разметки выбрать?"
ANSWER_TEXT = "Выбирай второй вариант"

# Поля вопроса в ответе API: текст и контекст читает интерфейс.
QUESTION_FIELDS = {
    "id",
    "task_id",
    "step_id",
    "node_execution_id",
    "status",
    "question",
    "context",
    "answer",
    "answered_by",
    "asked_at",
    "expires_at",
    "answered_at",
}

# Поля ответа на вопрос: вопрос и обновлённые статусы шага, задачи и прогона (D8).
ANSWER_FIELDS = QUESTION_FIELDS | {"step", "task", "run"}


@dataclass(slots=True)
class QuestionGraph:
    """Задача со шагом, сессией роли и ходом: база для вопроса."""

    task_id: uuid.UUID
    step_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


@pytest.fixture(autouse=True)
def recipient_resolver() -> Iterator[None]:
    """Резолвер получателей: слой идентичности, как в точках композиции."""

    previous = get_recipient_resolver()
    set_recipient_resolver(ProjectRecipientResolver())
    try:
        yield
    finally:
        set_recipient_resolver(previous)


async def _create_project(team: Team) -> uuid.UUID:
    """Проект workspace команды: вопросы создаются по проекту."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _graph(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
    step_status: str = STEP_QUEUED,
    task_status: str = TASK_NEW,
) -> QuestionGraph:
    """Задача со шагом, сессией роли и ходом."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=task_status,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status=step_status)
    db_session.add(step)
    await db_session.flush()
    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=project_id,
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
    return QuestionGraph(
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
    )


async def _ask(
    db_session: AsyncSession,
    *,
    team: Team,
    graph: QuestionGraph,
    question: str = QUESTION_TEXT,
    context: str | None = "Что сделано и что нужно решить",
    asked_at: datetime | None = None,
) -> Question:
    """Создаёт вопрос роли человеку через сервис: маршруты только читают и отвечают."""

    task = await db_session.get(Task, graph.task_id)
    step = await db_session.get(TaskStep, graph.step_id)
    assert task is not None
    assert step is not None
    created = await create_question(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        step=step,
        session_id=graph.session_id,
        turn_id=graph.turn_id,
        question=question,
        context=context,
    )
    if asked_at is not None:
        created.asked_at = asked_at
    await db_session.commit()
    return created


async def _foreign_question(db_session: AsyncSession) -> Question:
    """Вопрос в чужом workspace: участник нашей команды его не видит."""

    user = User(username=f"other-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(
        name="Other",
        slug=f"other-{uuid.uuid4().hex[:8]}",
        created_by=user.id,
    )
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(Membership(workspace_id=workspace.id, user_id=user.id, role="owner"))
    project = Project(workspace_id=workspace.id, name="Product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()
    task = Task(
        workspace_id=workspace.id,
        project_id=project.id,
        title="Чужая задача",
        description="",
        status=TASK_NEW,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_QUEUED)
    db_session.add(step)
    await db_session.flush()
    role_session = AgentSession(
        workspace_id=workspace.id,
        project_id=project.id,
        title="Чужой шаг",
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
    question = await create_question(
        db_session,
        workspace_id=workspace.id,
        task=task,
        step=step,
        session_id=role_session.id,
        turn_id=turn.id,
        question="Чужой вопрос",
    )
    await db_session.commit()
    return question


async def _issue_token(team: Team, *, scopes: list[str]) -> str:
    """Personal access token участника: сырое значение возвращается один раз."""

    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


def _bearer(token: str) -> dict[str, str]:
    """Заголовок авторизации personal access token'ом."""

    return {"Authorization": f"Bearer {token}"}


async def _stored_step(db_session: AsyncSession, step_id: uuid.UUID) -> TaskStep:
    """Шаг после ответа через API: состояние читается заново."""

    step = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert step is not None
    return step


async def _stored_task(db_session: AsyncSession, task_id: uuid.UUID) -> Task:
    """Задача после ответа через API: состояние читается заново."""

    task = await db_session.get(Task, task_id, populate_existing=True)
    assert task is not None
    return task


async def test_list_returns_project_questions_newest_first(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Список отдаёт вопросы проекта от свежих к старым с текстом, задачей и сроком."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    first_graph = await _graph(db_session, team=team, project_id=project_id)
    second_graph = await _graph(db_session, team=team, project_id=project_id)
    older = await _ask(
        db_session,
        team=team,
        graph=first_graph,
        question="Старый вопрос",
        asked_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    newer = await _ask(
        db_session,
        team=team,
        graph=second_graph,
        asked_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    response = await team.owner.client.get(f"/api/projects/{project_id}/questions")

    assert response.status_code == 200, response.text
    items = response.json()["questions"]
    assert [item["id"] for item in items] == [str(newer.id), str(older.id)]
    first = items[0]
    assert set(first) == QUESTION_FIELDS
    assert first["task_id"] == str(second_graph.task_id)
    assert first["step_id"] == str(second_graph.step_id)
    assert first["status"] == QUESTION_PENDING
    assert first["question"] == QUESTION_TEXT
    assert first["context"] == "Что сделано и что нужно решить"
    assert first["answer"] is None
    assert first["answered_by"] is None
    assert first["answered_at"] is None
    assert first["expires_at"]


async def test_list_filters_by_status_and_limit(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Фильтр по статусу и лимит: ожидающие и отвеченные вопросы не смешиваются."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    answered_graph = await _graph(db_session, team=team, project_id=project_id)
    pending_graph = await _graph(db_session, team=team, project_id=project_id)
    answered = await _ask(
        db_session,
        team=team,
        graph=answered_graph,
        question="Отвеченный вопрос",
        asked_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    pending = await _ask(
        db_session,
        team=team,
        graph=pending_graph,
        asked_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    member = team.by_role("member")
    answer = await member.client.post(
        f"/api/questions/{answered.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(member.csrf),
    )
    assert answer.status_code == 200, answer.text

    only_pending = await team.owner.client.get(
        f"/api/projects/{project_id}/questions",
        params={"status": QUESTION_PENDING},
    )
    assert only_pending.status_code == 200, only_pending.text
    assert [item["id"] for item in only_pending.json()["questions"]] == [str(pending.id)]

    only_answered = await team.owner.client.get(
        f"/api/projects/{project_id}/questions",
        params={"status": QUESTION_ANSWERED},
    )
    assert only_answered.status_code == 200, only_answered.text
    assert [item["id"] for item in only_answered.json()["questions"]] == [str(answered.id)]

    limited = await team.owner.client.get(
        f"/api/projects/{project_id}/questions",
        params={"limit": 1},
    )
    assert limited.status_code == 200, limited.text
    assert [item["id"] for item in limited.json()["questions"]] == [str(pending.id)]

    invalid = await team.owner.client.get(
        f"/api/projects/{project_id}/questions",
        params={"status": "unknown"},
    )
    assert invalid.status_code == 400, invalid.text


async def test_list_of_foreign_project_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Проект чужого workspace не раскрывается: 404."""

    team = await create_team(client_factory)
    foreign = await _foreign_question(db_session)

    response = await team.owner.client.get(f"/api/projects/{foreign.project_id}/questions")

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_list_without_question_scope_is_denied(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области questions отклоняется: 403 и событие отказа."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    token = await _issue_token(team, scopes=["workspaces:read"])

    response = await team.owner.client.get(
        f"/api/projects/{project_id}/questions",
        headers=_bearer(token),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert {event.payload["action"] for event in denied} == {"question.read"}
    assert {event.payload["reason"] for event in denied} == {"missing_token_scope"}


async def test_answer_returns_answered_question_and_resumes_step(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ответ принят: вопрос answered, шаг возвращается в running, задача — в in_progress."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(
        db_session,
        team=team,
        project_id=project_id,
        step_status=STEP_WAITING_HUMAN,
        task_status=TASK_BLOCKED_ON_HUMAN,
    )
    question = await _ask(db_session, team=team, graph=graph)
    member = team.by_role("member")

    response = await member.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == ANSWER_FIELDS
    assert body["id"] == str(question.id)
    assert body["status"] == QUESTION_ANSWERED
    assert body["answer"] == ANSWER_TEXT
    assert body["answered_by"] == str(member.user_id)
    assert body["answered_at"] is not None
    # Ответ возвращает обновлённые статусы шага, задачи и прогона (D8).
    assert body["step"] == {"id": str(graph.step_id), "status": STEP_RUNNING}
    assert body["task"] == {"id": str(graph.task_id), "status": TASK_IN_PROGRESS}
    assert body["run"] == {"id": None, "status": None}

    step = await _stored_step(db_session, graph.step_id)
    assert step.status == STEP_RUNNING
    task = await _stored_task(db_session, graph.task_id)
    assert task.status == TASK_IN_PROGRESS

    answered_events = await read_events(db_session, event_type=EVENT_QUESTION_ANSWERED)
    assert len(answered_events) == 1
    assert answered_events[0].payload["answer_length"] == len(ANSWER_TEXT)
    assert "answer" not in answered_events[0].payload

    resumed = await read_events(db_session, event_type=EVENT_TASK_STEP_RESUMED)
    assert len(resumed) == 1
    assert resumed[0].payload["entity_id"] == str(graph.step_id)
    assert resumed[0].payload["previous_status"] == STEP_WAITING_HUMAN
    assert resumed[0].payload["status"] == STEP_RUNNING


async def test_second_answer_conflicts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Повторный ответ — 409, первый ответ не меняется."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(db_session, team=team, project_id=project_id)
    question = await _ask(db_session, team=team, graph=graph)
    member = team.by_role("member")
    first = await member.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(member.csrf),
    )
    assert first.status_code == 200, first.text

    second = await team.owner.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": "Другой ответ"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert second.status_code == 409, second.text
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.answer == ANSWER_TEXT
    assert stored.answered_by == member.user_id
    assert len(await read_events(db_session, event_type=EVENT_QUESTION_ANSWERED)) == 1


async def test_empty_answer_is_validation_error(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Пустой ответ — 400, вопрос остаётся ожидающим."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(db_session, team=team, project_id=project_id)
    question = await _ask(db_session, team=team, graph=graph)

    response = await team.owner.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": "   "},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_PENDING
    assert await read_events(db_session, event_type=EVENT_QUESTION_ANSWERED) == []


async def test_viewer_cannot_answer(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Участник без права question.answer получает 403 и событие отказа."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(db_session, team=team, project_id=project_id)
    question = await _ask(db_session, team=team, graph=graph)
    viewer = team.by_role("viewer")

    response = await viewer.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(viewer.csrf),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert {event.payload["action"] for event in denied} == {"question.answer"}
    assert {event.payload["reason"] for event in denied} == {"insufficient_role"}
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_PENDING


async def test_answer_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ответ без CSRF-токена отклоняется, вопрос остаётся ожидающим (D13)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(db_session, team=team, project_id=project_id)
    question = await _ask(db_session, team=team, graph=graph)

    response = await team.owner.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": ANSWER_TEXT},
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    stored = await db_session.get(Question, question.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_PENDING


async def test_answer_of_foreign_question_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Вопрос чужого workspace не раскрывается: 404, ответ не принимается."""

    team = await create_team(client_factory)
    foreign = await _foreign_question(db_session)

    response = await team.owner.client.post(
        f"/api/questions/{foreign.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    stored = await db_session.get(Question, foreign.id, populate_existing=True)
    assert stored is not None
    assert stored.status == QUESTION_PENDING


async def test_question_notifies_participants_with_answer_right(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Вопрос уведомляет участников с правом ответа: viewer уведомления не получает (D10)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(db_session, team=team, project_id=project_id)
    question = await _ask(db_session, team=team, graph=graph)

    notifications = list(
        (
            await db_session.execute(
                select(Notification).where(Notification.question_id == question.id)
            )
        )
        .scalars()
        .all()
    )
    assert {notification.user_id for notification in notifications} == {
        team.owner.user_id,
        team.by_role("member").user_id,
    }
    for notification in notifications:
        assert notification.kind == NOTIFICATION_QUESTION_ASKED
        assert notification.task_id == graph.task_id


async def test_answer_keeps_task_awaiting_acceptance(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ответ на вопрос не снимает ожидание приёмки: задача остаётся в `awaiting_acceptance`."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    graph = await _graph(
        db_session,
        team=team,
        project_id=project_id,
        step_status=STEP_QUEUED,
        task_status=TASK_AWAITING_ACCEPTANCE,
    )
    question = await _ask(db_session, team=team, graph=graph)

    # Вопрос перевёл шаг в ожидание человека, а задачу не тронул: приёмка уже ждёт решения.
    assert (await _stored_step(db_session, graph.step_id)).status == STEP_WAITING_HUMAN
    assert (await _stored_task(db_session, graph.task_id)).status == TASK_AWAITING_ACCEPTANCE

    response = await team.owner.client.post(
        f"/api/questions/{question.id}/answer",
        json={"answer": ANSWER_TEXT},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    step = await _stored_step(db_session, graph.step_id)
    assert step.status == STEP_RUNNING
    task = await _stored_task(db_session, graph.task_id)
    assert task.status == TASK_AWAITING_ACCEPTANCE
    resumed = await read_events(db_session, event_type=EVENT_TASK_STEP_RESUMED)
    assert len(resumed) == 1
