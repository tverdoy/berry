"""Маршруты плана задачи: чтение плана, сохранение версии, права и границы workspace.

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющий запрос
требует CSRF, ответ содержит план, активную версию и историю версий, а задача без плана и
задача чужого workspace не раскрываются (404). Недостаточная роль и область токена дают
403 с событием отказа (D7, D14).
"""

from __future__ import annotations

import uuid
from typing import Any

from app.identity.models import Membership, Project, User, Workspace
from app.office.models import Task
from app.workflow.contracts import VERSION_ACTIVE
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

ACCESS_DENIED = "identity.access_denied"

# Поля ответа: контракт маршрута задан задачей и не меняется.
PLAN_FIELDS = {"id", "task_id", "created_at"}
VERSION_FIELDS = {
    "id",
    "version",
    "status",
    "definition",
    "created_at",
    "decided_at",
    "approval_id",
    "created_by_step_id",
    "created_by_execution_id",
    "created_by_user_id",
}


def _plan() -> dict[str, Any]:
    """Валидный план задачи: аналитик -> разработчик -> приёмка."""

    return {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "developer", "condition": "success"},
            {"from_key": "developer", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }


async def _create_project(team: Team, *, name: str = "Product") -> uuid.UUID:
    """Проект workspace команды: задачи плана живут в нём."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _task(db_session: AsyncSession, *, team: Team, project_id: uuid.UUID) -> Task:
    """Задача офиса: у неё читается и сохраняется план."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача с планом",
        description="",
    )
    db_session.add(task)
    await db_session.flush()
    await db_session.commit()
    return task


async def _foreign_task(db_session: AsyncSession) -> Task:
    """Задача чужого workspace: план её не раскрывается."""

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
    )
    db_session.add(task)
    await db_session.flush()
    await db_session.commit()
    return task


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


async def test_post_version_creates_version_and_get_returns_plan(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Сохранение версии отвечает версией, чтение плана — планом и историей версий."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    created = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan(), "summary": "Первый план"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert created.status_code == 201, created.text
    body = created.json()
    assert set(body) == VERSION_FIELDS
    assert body["version"] == 1
    assert body["status"] == VERSION_ACTIVE
    assert body["definition"]["start"] == "analyst"
    assert body["created_by_user_id"] == str(team.owner.user_id)
    assert body["created_by_step_id"] is None
    assert body["approval_id"] is None
    assert body["decided_at"] is None

    read = await team.owner.client.get(f"/api/tasks/{task.id}/workflow")

    assert read.status_code == 200, read.text
    payload = read.json()
    assert set(payload) == {"plan", "active_version", "versions"}
    assert set(payload["plan"]) == PLAN_FIELDS
    assert payload["plan"]["task_id"] == str(task.id)
    assert payload["active_version"] is not None
    assert payload["active_version"]["id"] == body["id"]
    assert payload["active_version"]["status"] == VERSION_ACTIVE
    assert len(payload["versions"]) == 1
    assert set(payload["versions"][0]) == VERSION_FIELDS
    assert payload["versions"][0]["version"] == 1


async def test_first_version_starts_run(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Первая версия плана запускает прогон: он читается маршрутом прогона (workflow-runs)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    created = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text

    response = await team.owner.client.get(f"/api/tasks/{task.id}/workflow/run")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run"]["status"] == "running"
    assert body["run"]["current_node_key"] == "analyst"
    assert body["run"]["version_id"] == created.json()["id"]
    assert body["attempts"] == []


async def test_get_workflow_without_plan_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """У задачи без плана чтение плана отвечает 404."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.owner.client.get(f"/api/tasks/{task.id}/workflow")

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_read_is_allowed_for_every_role(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Чтение плана доступно всем ролям workspace: право workflow.read (D14)."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    created = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text

    for member in (team.owner, team.by_role("member"), team.by_role("viewer")):
        response = await member.client.get(f"/api/tasks/{task.id}/workflow")
        assert response.status_code == 200, (member.username, response.text)
        assert response.json()["active_version"]["version"] == 1


async def test_write_is_denied_for_viewer(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Роль без права workflow.write получает 403 и событие отказа (D14)."""

    team = await create_team(client_factory, roles=("viewer",))
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.by_role("viewer").client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.by_role("viewer").csrf),
    )

    assert response.status_code == 403, response.text
    db_session.expire_all()
    events = await read_events(db_session, event_type=ACCESS_DENIED)
    assert len(events) == 1
    assert events[0].payload["action"] == "workflow.write"


async def test_write_is_allowed_for_member(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Участник с правом workflow.write сохраняет версию плана (D14)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.by_role("member").client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.by_role("member").csrf),
    )

    assert response.status_code == 201, response.text
    assert response.json()["version"] == 1


async def test_foreign_task_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Задача чужого workspace не раскрывается: 404 (D7)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_task(db_session)

    read = await team.owner.client.get(f"/api/tasks/{foreign.id}/workflow")
    assert read.status_code == 404, read.text

    created = await team.owner.client.post(
        f"/api/tasks/{foreign.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 404, created.text


async def test_token_without_workflow_scope_is_denied(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Токен без области workflows:read не читает план: 403 (D14)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
        headers=csrf_headers(team.owner.csrf),
    )
    token = await _issue_token(team, scopes=["tasks:read"])

    response = await team.owner.client.get(f"/api/tasks/{task.id}/workflow", headers=_bearer(token))

    assert response.status_code == 403, response.text
    db_session.expire_all()
    events = await read_events(db_session, event_type=ACCESS_DENIED)
    assert len(events) == 1
    assert events[0].payload["action"] == "workflow.read"


async def test_version_creation_requires_csrf(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": _plan()},
    )

    assert response.status_code == 403, response.text
