"""Маршруты уведомлений офиса: права, области токенов, отметка прочитанным (D10, D13).

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющие
запросы требуют CSRF, участник видит только свои уведомления, отметка прочитанным
уменьшает счётчик и не публикует событий. Отдельно проверяется связка перехода задачи
в `blocked` и `done` с созданием уведомлений.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.contracts import (
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_NEW,
)
from app.office.events import NOTIFICATION_CREATED
from app.office.models import Notification, Task
from app.office.notifications import (
    create_notifications,
    get_recipient_resolver,
    set_recipient_resolver,
)
from app.office.tasks import change_task_status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

# Тип события отказа в доступе: публикуется policy-слоем.
ACCESS_DENIED = "identity.access_denied"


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
    """Проект workspace команды: уведомления создаются по проекту."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _create_task(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> Task:
    """Задача проекта: уведомление ссылается на неё."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_NEW,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def _seed_notifications(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
) -> list[Notification]:
    """Уведомления о завершении задачи: получатели — участники с правом task.write."""

    created = await create_notifications(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        kind=NOTIFICATION_TASK_DONE,
        task_id=task_id,
    )
    await db_session.commit()
    return created


async def _foreign_notification(db_session: AsyncSession) -> Notification:
    """Уведомление в чужом workspace: участник нашей команды его не видит."""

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

    created = await create_notifications(
        db_session,
        workspace_id=workspace.id,
        project_id=project.id,
        kind=NOTIFICATION_TASK_DONE,
        task_id=task.id,
    )
    await db_session.commit()
    return created[0]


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


async def test_list_returns_own_notifications_newest_first(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Участник видит только свои уведомления, от новых к старым."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )

    own = [notification for notification in created if notification.user_id == team.owner.user_id]
    foreign = [item for item in created if item.user_id != team.owner.user_id]
    assert own
    assert foreign

    # Время создания в одной транзакции совпадает, поэтому порядок задаётся явно.
    for index, notification in enumerate(own):
        notification.created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=index)
    await db_session.commit()

    response = await team.owner.client.get("/api/notifications")

    assert response.status_code == 200, response.text
    items = response.json()["notifications"]
    assert [item["id"] for item in items] == [str(item.id) for item in reversed(own)]
    # Уведомления другого участника в выдаче нет.
    assert not {item["id"] for item in items} & {str(item.id) for item in foreign}
    first = items[0]
    assert first["kind"] == NOTIFICATION_TASK_DONE
    assert first["task_id"] == str(task.id)
    assert first["read_at"] is None
    assert first["created_at"]


async def test_unread_count_counts_own_unread_notifications(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Счётчик отдаёт число непрочитанных уведомлений участника."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    own = [notification for notification in created if notification.user_id == team.owner.user_id]

    response = await team.owner.client.get("/api/notifications/unread-count")

    assert response.status_code == 200, response.text
    assert response.json()["unread_count"] == len(own)


async def test_mark_read_sets_time_decreases_counter_and_publishes_no_event(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Отметка прочитанным ставит время чтения, счётчик уменьшается, событий нет."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    notification = next(item for item in created if item.user_id == team.owner.user_id)
    events_before = await read_events(db_session, event_type=NOTIFICATION_CREATED)

    response = await team.owner.client.post(
        f"/api/notifications/{notification.id}/read",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_at"] is not None
    assert body["kind"] == NOTIFICATION_TASK_DONE
    assert body["task_id"] == str(task.id)

    count = await team.owner.client.get("/api/notifications/unread-count")
    assert count.status_code == 200, count.text
    assert count.json()["unread_count"] == 0

    events_after = await read_events(db_session, event_type=NOTIFICATION_CREATED)
    assert len(events_after) == len(events_before)


async def test_mark_read_of_foreign_notification_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Чужое уведомление недоступно: 404, время чтения не ставится."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    foreign = next(item for item in created if item.user_id == team.owner.user_id)
    member = team.by_role("member")

    response = await member.client.post(
        f"/api/notifications/{foreign.id}/read",
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    read_at = await db_session.scalar(
        select(Notification.read_at).where(Notification.id == foreign.id)
    )
    assert read_at is None


async def test_read_all_marks_own_notifications_read(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Массовая отметка закрывает свои уведомления и не трогает чужие."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    own = [notification for notification in created if notification.user_id == team.owner.user_id]
    foreign = next(item for item in created if item.user_id != team.owner.user_id)

    response = await team.owner.client.post(
        "/api/notifications/read-all",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json()["marked"] == len(own)

    count = await team.owner.client.get("/api/notifications/unread-count")
    assert count.json()["unread_count"] == 0

    foreign_read_at = await db_session.scalar(
        select(Notification.read_at).where(Notification.id == foreign.id)
    )
    assert foreign_read_at is None


async def test_mutation_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D13)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    created = await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    notification = next(item for item in created if item.user_id == team.owner.user_id)

    response = await team.owner.client.post(f"/api/notifications/{notification.id}/read")

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_read_all_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Массовая отметка без CSRF-токена отклоняется."""

    team = await create_team(client_factory)

    response = await team.owner.client.post("/api/notifications/read-all")

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_token_without_notification_scope_is_denied(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области notifications отклоняется: 403 и событие отказа."""

    team = await create_team(client_factory)
    token = await _issue_token(team, scopes=["workspaces:read"])

    read = await team.owner.client.get("/api/notifications", headers=_bearer(token))
    assert read.status_code == 403, read.text
    assert read.json()["error"]["code"] == "permission_denied"

    write = await team.owner.client.post("/api/notifications/read-all", headers=_bearer(token))
    assert write.status_code == 403, write.text

    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert {event.payload["action"] for event in denied} == {
        "notification.read",
        "notification.write",
    }
    assert {event.payload["reason"] for event in denied} == {"missing_token_scope"}


async def test_token_with_notification_scope_works_without_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен с областью notifications работает без CSRF: токен не из браузера."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
    )
    token = await _issue_token(team, scopes=["notifications:read", "notifications:write"])

    read = await team.owner.client.get("/api/notifications", headers=_bearer(token))
    assert read.status_code == 200, read.text
    assert read.json()["notifications"]

    write = await team.owner.client.post("/api/notifications/read-all", headers=_bearer(token))
    assert write.status_code == 200, write.text
    assert write.json()["marked"] == 1


async def test_notification_of_other_workspace_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Уведомление чужого workspace недоступно: 404 без раскрытия workspace."""

    team = await create_team(client_factory)
    foreign = await _foreign_notification(db_session)

    response = await team.owner.client.post(
        f"/api/notifications/{foreign.id}/read",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_notifications_are_listed_across_all_workspaces(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Участник с несколькими workspace видит уведомления по всем своим workspace."""

    team = await create_team(client_factory)
    first_project = await _create_project(team)
    first_task = await _create_task(
        db_session, workspace_id=team.workspace_id, project_id=first_project
    )
    await _seed_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=first_project,
        task_id=first_task.id,
    )

    response = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Второй workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    second_workspace_id = uuid.UUID(str(response.json()["id"]))

    project_response = await team.owner.client.post(
        f"/api/workspaces/{second_workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project_response.status_code == 201, project_response.text
    second_project = uuid.UUID(str(project_response.json()["id"]))

    second_task = await _create_task(
        db_session, workspace_id=second_workspace_id, project_id=second_project
    )
    await _seed_notifications(
        db_session,
        workspace_id=second_workspace_id,
        project_id=second_project,
        task_id=second_task.id,
    )

    listed = await team.owner.client.get("/api/notifications")
    assert listed.status_code == 200, listed.text
    task_ids = {item["task_id"] for item in listed.json()["notifications"]}
    assert task_ids == {str(first_task.id), str(second_task.id)}

    count = await team.owner.client.get("/api/notifications/unread-count")
    assert count.json()["unread_count"] == 2


async def test_task_transition_to_blocked_notifies_participants_with_task_write(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Блокировка задачи создаёт уведомление участникам с правом task.write."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)

    await change_task_status(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        new_status=TASK_BLOCKED,
    )
    await db_session.commit()

    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
        .scalars()
        .all()
    )
    assert {notification.kind for notification in notifications} == {NOTIFICATION_TASK_BLOCKED}
    assert {notification.user_id for notification in notifications} == {
        team.owner.user_id,
        team.by_role("member").user_id,
    }

    # Переход без смены статуса уведомлений не создаёт: дублей нет.
    await change_task_status(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        new_status=TASK_BLOCKED,
    )
    await db_session.commit()
    repeated = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
        .scalars()
        .all()
    )
    assert len(repeated) == len(notifications)


async def test_task_transition_to_done_notifies_participants_with_task_write(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Завершение задачи создаёт уведомление вида task_done."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    task = await _create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)

    await change_task_status(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        new_status=TASK_DONE,
    )
    await db_session.commit()

    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
        .scalars()
        .all()
    )
    assert {notification.kind for notification in notifications} == {NOTIFICATION_TASK_DONE}
    assert {notification.user_id for notification in notifications} == {
        team.owner.user_id,
        team.by_role("member").user_id,
    }

    listed = await team.owner.client.get("/api/notifications")
    assert listed.status_code == 200, listed.text
    items = listed.json()["notifications"]
    assert [item["kind"] for item in items] == [NOTIFICATION_TASK_DONE]
    assert items[0]["task_id"] == str(task.id)
