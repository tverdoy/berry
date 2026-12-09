"""Integration-тесты уведомлений офиса: получатели, чтение, счётчик и событие (D10).

Проверяются четыре вещи: состав получателей (участники проекта с правом на действие),
отсутствие уведомления у участника без права, 404 при отметке чужого уведомления
прочитанным и состав события `notification.created`.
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
    TURN_QUEUED,
    AgentSession,
    AgentTurn,
)
from app.core.context import Actor, context_scope
from app.core.errors import NotFoundError, ValidationError
from app.identity.models import Membership, Project, ProjectMember, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_QUESTION_ASKED,
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
    QUESTION_PENDING,
    STEP_QUEUED,
    TASK_NEW,
)
from app.office.events import NOTIFICATION_CREATED
from app.office.models import Approval, Notification, Question, Task, TaskStep
from app.office.notifications import (
    count_unread_notifications,
    create_notifications,
    get_recipient_resolver,
    list_notifications,
    mark_notification_read,
    set_recipient_resolver,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

# Вопрос задачи: его текст не должен попасть в журнал событий.
QUESTION_TEXT = "Какой вариант выбрать?"

# Поля события уведомления: только вид и идентификаторы (D11).
EVENT_FIELDS = {
    "entity_type",
    "entity_id",
    "workspace_id",
    "project_id",
    "user_id",
    "kind",
    "task_id",
    "question_id",
    "approval_id",
    "imp_id",
}


@dataclass(slots=True)
class OfficeTeam:
    """Workspace с участниками всех ролей и проектом."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    users: dict[str, uuid.UUID]


@dataclass(slots=True)
class TaskGraph:
    """Задача со шагом, сессией роли, ходом, вопросом и подтверждением приёмки."""

    task_id: uuid.UUID
    step_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    question_id: uuid.UUID
    approval_id: uuid.UUID


@pytest.fixture(autouse=True)
def office_context() -> Iterator[None]:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""

    with context_scope(
        correlation_id="office-notifications-test",
        actor=Actor(type="user", id="tester"),
    ):
        yield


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

    return OfficeTeam(
        workspace_id=workspace.id,
        project_id=project.id,
        users=users,
    )


@pytest.fixture
async def task_graph(db_session: AsyncSession, team: OfficeTeam) -> TaskGraph:
    """Задача с шагом, сессией роли, ходом, вопросом и подтверждением приёмки."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Задача офиса",
        description="",
        status=TASK_NEW,
    )
    db_session.add(task)
    await db_session.flush()

    step = TaskStep(task_id=task.id, seq=1, role_key="developer", status=STEP_QUEUED)
    db_session.add(step)
    await db_session.flush()

    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()

    turn = AgentTurn(session_id=role_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()

    now = datetime.now(UTC)
    question = Question(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
        question=QUESTION_TEXT,
        status=QUESTION_PENDING,
        asked_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db_session.add(question)
    await db_session.flush()

    approval = Approval(
        session_id=role_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        summary="Готово к приёмке",
        status=APPROVAL_PENDING,
        requested_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db_session.add(approval)
    await db_session.flush()

    return TaskGraph(
        task_id=task.id,
        step_id=step.id,
        session_id=role_session.id,
        turn_id=turn.id,
        question_id=question.id,
        approval_id=approval.id,
    )


async def _stored_notifications(db_session: AsyncSession) -> list[Notification]:
    return list((await db_session.execute(select(Notification))).scalars().all())


async def test_question_notification_reaches_participants_with_answer_right(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Вопрос получают участники с правом question.answer, остальные — нет."""

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_graph.task_id,
        question_id=task_graph.question_id,
    )

    recipients = {notification.user_id for notification in created}
    assert recipients == {
        team.users["owner"],
        team.users["admin"],
        team.users["member"],
    }
    # У участника без права question.answer уведомления нет.
    assert team.users["viewer"] not in recipients

    stored = await _stored_notifications(db_session)
    assert {notification.user_id for notification in stored} == recipients
    for notification in stored:
        assert notification.kind == NOTIFICATION_QUESTION_ASKED
        assert notification.task_id == task_graph.task_id
        assert notification.question_id == task_graph.question_id
        assert notification.read_at is None


async def test_acceptance_notification_reaches_only_approvers(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Приёмку получают только участники с правом approval.decide."""

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
        task_id=task_graph.task_id,
        approval_id=task_graph.approval_id,
    )

    recipients = {notification.user_id for notification in created}
    assert recipients == {team.users["owner"], team.users["admin"]}
    # У member нет права решать приёмку.
    assert team.users["member"] not in recipients

    for notification in await _stored_notifications(db_session):
        assert notification.kind == NOTIFICATION_ACCEPTANCE_REQUESTED
        assert notification.approval_id == task_graph.approval_id
        assert notification.question_id is None


async def test_task_notifications_reach_participants_with_task_write(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Блокировку и завершение получают участники с правом task.write."""

    for kind in (NOTIFICATION_TASK_BLOCKED, NOTIFICATION_TASK_DONE):
        created = await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind=kind,
            task_id=task_graph.task_id,
        )
        recipients = {notification.user_id for notification in created}
        assert recipients == {
            team.users["owner"],
            team.users["admin"],
            team.users["member"],
        }
        assert team.users["viewer"] not in recipients


async def test_notification_created_event_contains_identifiers_only(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Событие создания уведомления содержит вид, получателя и идентификаторы."""

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_graph.task_id,
        question_id=task_graph.question_id,
    )

    events = await read_events(db_session, event_type=NOTIFICATION_CREATED)
    assert len(events) == len(created)
    assert {event.payload["user_id"] for event in events} == {
        str(notification.user_id) for notification in created
    }
    for event in events:
        payload = event.payload
        assert set(payload) <= EVENT_FIELDS
        assert payload["kind"] == NOTIFICATION_QUESTION_ASKED
        assert payload["task_id"] == str(task_graph.task_id)
        assert payload["question_id"] == str(task_graph.question_id)
        assert payload["approval_id"] is None
        assert payload["workspace_id"] == str(team.workspace_id)
        # Текст вопроса в журнал не попадает.
        assert QUESTION_TEXT not in str(payload)


async def test_list_returns_only_own_notifications_from_newest_to_oldest(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Участник видит только свои уведомления, от новых к старым."""

    await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_graph.task_id,
        question_id=task_graph.question_id,
    )
    await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_TASK_DONE,
        task_id=task_graph.task_id,
    )

    owner_id = team.users["owner"]
    own = list(
        (await db_session.execute(select(Notification).where(Notification.user_id == owner_id)))
        .scalars()
        .all()
    )
    assert len(own) == 2
    # Время создания в одной транзакции совпадает, поэтому порядок задаётся явно.
    own[0].created_at = datetime(2026, 1, 1, tzinfo=UTC)
    own[1].created_at = datetime(2026, 1, 2, tzinfo=UTC)
    await db_session.flush()

    mine = await list_notifications(db_session, user_id=owner_id)
    assert [notification.id for notification in mine] == [own[1].id, own[0].id]
    assert {notification.user_id for notification in mine} == {owner_id}

    # Уведомления других участников в выдаче нет.
    other = await list_notifications(db_session, user_id=team.users["viewer"])
    assert other == []


async def test_unread_count_counts_own_unread_notifications(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Счётчик считает непрочитанные уведомления участника."""

    await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_TASK_BLOCKED,
        task_id=task_graph.task_id,
    )

    assert await count_unread_notifications(db_session, user_id=team.users["owner"]) == 1
    assert await count_unread_notifications(db_session, user_id=team.users["member"]) == 1
    # У участника без права на действие уведомлений нет.
    assert await count_unread_notifications(db_session, user_id=team.users["viewer"]) == 0


async def test_mark_read_sets_time_and_publishes_no_event(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Отметка прочитанным ставит время чтения, счётчик уменьшается, событий нет."""

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_TASK_DONE,
        task_id=task_graph.task_id,
    )
    notification = created[0]
    assert notification.read_at is None
    events_before = await read_events(db_session, event_type=NOTIFICATION_CREATED)

    marked = await mark_notification_read(
        db_session,
        notification_id=notification.id,
        user_id=notification.user_id,
    )

    assert marked.read_at is not None
    assert await count_unread_notifications(db_session, user_id=notification.user_id) == 0
    events_after = await read_events(db_session, event_type=NOTIFICATION_CREATED)
    assert len(events_after) == len(events_before)


async def test_mark_read_of_foreign_notification_is_not_found(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Чужое уведомление недоступно: 404 без раскрытия существования."""

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_TASK_DONE,
        task_id=task_graph.task_id,
    )
    foreign, own = created[0], created[1]

    with pytest.raises(NotFoundError) as exc_info:
        await mark_notification_read(
            db_session,
            notification_id=foreign.id,
            user_id=own.user_id,
        )
    assert exc_info.value.status_code == 404
    assert foreign.read_at is None


async def test_mark_read_of_unknown_notification_is_not_found(
    db_session: AsyncSession, team: OfficeTeam
) -> None:
    """Несуществующее уведомление отвечает так же, как чужое."""

    with pytest.raises(NotFoundError) as exc_info:
        await mark_notification_read(
            db_session,
            notification_id=uuid.uuid4(),
            user_id=team.users["owner"],
        )
    assert exc_info.value.status_code == 404


async def test_restricted_project_notifies_only_its_participants(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """В ограниченном проекте уведомление получают только его участники."""

    restricted = Project(
        workspace_id=team.workspace_id,
        name=f"Secret-{uuid.uuid4().hex[:8]}",
        visibility="restricted",
    )
    db_session.add(restricted)
    await db_session.flush()

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=restricted.id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_graph.task_id,
        question_id=task_graph.question_id,
    )

    recipients = {notification.user_id for notification in created}
    # Управляющие имеют доступ ко всем проектам workspace.
    assert recipients == {team.users["owner"], team.users["admin"]}
    # У member есть право question.answer, но нет доступа к ограниченному проекту.
    assert team.users["member"] not in recipients
    assert team.users["viewer"] not in recipients


async def test_explicit_project_member_receives_notification(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Явный участник ограниченного проекта получает уведомление."""

    restricted = Project(
        workspace_id=team.workspace_id,
        name=f"Secret-{uuid.uuid4().hex[:8]}",
        visibility="restricted",
    )
    db_session.add(restricted)
    await db_session.flush()
    db_session.add(ProjectMember(project_id=restricted.id, user_id=team.users["member"]))
    await db_session.flush()

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=restricted.id,
        kind=NOTIFICATION_QUESTION_ASKED,
        task_id=task_graph.task_id,
        question_id=task_graph.question_id,
    )

    recipients = {notification.user_id for notification in created}
    assert recipients == {
        team.users["owner"],
        team.users["admin"],
        team.users["member"],
    }
    assert team.users["viewer"] not in recipients


async def test_create_notifications_without_resolver_fails(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Без зарегистрированного резолвера уведомление не создаётся молча."""

    set_recipient_resolver(None)

    with pytest.raises(RuntimeError):
        await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind=NOTIFICATION_TASK_DONE,
            task_id=task_graph.task_id,
        )

    assert await _stored_notifications(db_session) == []


async def test_create_notifications_requires_question_and_approval(
    db_session: AsyncSession, team: OfficeTeam, task_graph: TaskGraph
) -> None:
    """Уведомление о вопросе требует вопрос, уведомление о приёмке — подтверждение."""

    with pytest.raises(ValidationError):
        await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind=NOTIFICATION_QUESTION_ASKED,
            task_id=task_graph.task_id,
        )

    with pytest.raises(ValidationError):
        await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
            task_id=task_graph.task_id,
        )

    with pytest.raises(ValidationError):
        await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind="unknown_kind",
            task_id=task_graph.task_id,
        )

    assert await _stored_notifications(db_session) == []
