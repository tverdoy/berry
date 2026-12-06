"""Integration-тесты маршрутов задач и шагов офиса: права, 404, CSRF и области токена.

Проверяются роли owner, admin, member и viewer, отказ в доступе с событием
`identity.access_denied`, неразглашение чужого workspace и области personal access
token (D13).
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, seed_model_chain
from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

TITLE = "Собрать отчёт"
COMMENT = "Нужна сводка по продажам"


async def _seed_models(db_session: AsyncSession, team: Team) -> None:
    """Назначение модели на workspace: без него шаг не получает сессию роли и ход (D4, D8)."""

    await seed_model_chain(
        db_session,
        workspace_id=team.workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    await db_session.commit()


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_task(
    team: Team,
    project_id: str,
    *,
    title: str = TITLE,
    description: str = "За вчера",
) -> str:
    response = await team.owner.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": title, "description": description},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def _foreign_task(team: Team, *, title: str = "Чужая задача") -> tuple[str, str]:
    """Задача в другом workspace: её проект и идентификатор задачи."""

    workspace = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert workspace.status_code == 201, workspace.text
    foreign_workspace = str(workspace.json()["id"])
    project = await team.owner.client.post(
        f"/api/workspaces/{foreign_workspace}/projects",
        json={"name": "Foreign"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201, project.text
    foreign_project = str(project.json()["id"])
    task = await team.owner.client.post(
        f"/api/projects/{foreign_project}/tasks",
        json={"title": title},
        headers=csrf_headers(team.owner.csrf),
    )
    assert task.status_code == 201, task.text
    return foreign_project, str(task.json()["id"])


async def test_owner_creates_task_and_reads_board(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    created = await team.owner.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": TITLE, "description": "За вчера"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["title"] == TITLE
    assert body["description"] == "За вчера"
    assert body["status"] == "new"
    assert body["current_role"] is None
    assert body["project_id"] == project_id
    assert body["workspace_id"] == str(team.workspace_id)

    listed = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == body["id"]
    assert items[0]["title"] == TITLE
    assert items[0]["status"] == "new"
    assert items[0]["current_role"] is None
    assert items[0]["active_step"] is None
    assert items[0]["updated_at"]

    card = await team.owner.client.get(f"/api/tasks/{body['id']}")
    assert card.status_code == 200, card.text
    card_body = card.json()
    assert card_body["task"]["id"] == body["id"]
    assert card_body["steps"] == []
    assert card_body["handoffs"] == []
    assert card_body["questions"] == []
    assert card_body["approvals"] == []
    assert card_body["artifacts"] == []
    assert card_body["comments"] == []
    assert card_body["timeline"] == []


async def test_empty_title_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": "   "},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text
    listed = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert listed.json() == []
    assert not await read_events(db_session, event_type="task.created")


async def test_admin_and_member_can_create_task(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("admin", "member"))
    project_id = await _create_project(team)

    admin = await team.by_role("admin").client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": "Задача админа"},
        headers=csrf_headers(team.by_role("admin").csrf),
    )
    member = await team.by_role("member").client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": "Задача участника"},
        headers=csrf_headers(team.by_role("member").csrf),
    )

    assert admin.status_code == 201, admin.text
    assert member.status_code == 201, member.text
    listed = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert len(listed.json()) == 2


async def test_viewer_cannot_create_task(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)

    response = await viewer.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": TITLE},
        headers=csrf_headers(viewer.csrf),
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "task.create"
    assert denied[-1].payload["reason"] == "insufficient_role"
    assert denied[-1].payload["role"] == "viewer"
    listed = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert listed.json() == []


async def test_viewer_can_read_tasks(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    listed = await viewer.client.get(f"/api/projects/{project_id}/tasks")
    card = await viewer.client.get(f"/api/tasks/{task_id}")

    assert listed.status_code == 200, listed.text
    assert len(listed.json()) == 1
    assert card.status_code == 200, card.text
    assert card.json()["task"]["id"] == task_id


async def test_member_can_comment_and_cancel(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    commented = await member.client.post(
        f"/api/tasks/{task_id}/comments",
        json={"content": COMMENT},
        headers=csrf_headers(member.csrf),
    )
    assert commented.status_code == 201, commented.text
    assert commented.json()["content"] == COMMENT
    assert commented.json()["author_id"] == str(member.user_id)

    cancelled = await member.client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=csrf_headers(member.csrf),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"

    again = await member.client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=csrf_headers(member.csrf),
    )
    assert again.status_code == 409

    card = await member.client.get(f"/api/tasks/{task_id}")
    assert card.status_code == 200
    assert len(card.json()["comments"]) == 1
    assert card.json()["task"]["status"] == "cancelled"


async def test_viewer_cannot_comment(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    response = await viewer.client.post(
        f"/api/tasks/{task_id}/comments",
        json={"content": COMMENT},
        headers=csrf_headers(viewer.csrf),
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "task.write"
    assert denied[-1].payload["reason"] == "insufficient_role"
    card = await team.owner.client.get(f"/api/tasks/{task_id}")
    assert card.json()["comments"] == []


async def test_task_of_foreign_workspace_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    _, foreign_task_id = await _foreign_task(team)

    read = await member.client.get(f"/api/tasks/{foreign_task_id}")
    commented = await member.client.post(
        f"/api/tasks/{foreign_task_id}/comments",
        json={"content": COMMENT},
        headers=csrf_headers(member.csrf),
    )

    assert read.status_code == 404
    assert commented.status_code == 404


async def test_project_of_foreign_workspace_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    foreign_project_id, _ = await _foreign_task(team)

    listed = await member.client.get(f"/api/projects/{foreign_project_id}/tasks")
    created = await member.client.post(
        f"/api/projects/{foreign_project_id}/tasks",
        json={"title": TITLE},
        headers=csrf_headers(member.csrf),
    )

    assert listed.status_code == 404
    assert created.status_code == 404


async def test_unknown_task_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.get(f"/api/tasks/{uuid.uuid4()}")

    assert response.status_code == 404


async def test_token_scope_limits_task_read(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _create_task(team, project_id)
    allowed = await _issue_token(team, scopes=["tasks:read"], name="reader")
    denied_token = await _issue_token(team, scopes=["workspaces:read"], name="wrong")

    reader = await client_factory()
    response = await reader.get(
        f"/api/projects/{project_id}/tasks",
        headers={"Authorization": f"Bearer {allowed}"},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()) == 1

    outsider = await client_factory()
    refused = await outsider.get(
        f"/api/projects/{project_id}/tasks",
        headers={"Authorization": f"Bearer {denied_token}"},
    )
    assert refused.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "task.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_token_writes_task_without_csrf(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    token = await _issue_token(team, scopes=["tasks:write"], name="writer")

    api = await client_factory()
    response = await api.post(
        f"/api/tasks/{task_id}/comments",
        json={"content": COMMENT},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["content"] == COMMENT


async def test_session_write_requires_csrf(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    response = await member.client.post(
        f"/api/tasks/{task_id}/comments",
        json={"content": COMMENT},
    )

    assert response.status_code == 403
    card = await team.owner.client.get(f"/api/tasks/{task_id}")
    assert card.json()["comments"] == []


async def test_human_step_is_started_by_member(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    await _seed_models(db_session, team)

    started = await member.client.post(
        f"/api/tasks/{task_id}/steps",
        json={"role_key": "analyst", "input_payload": {"brief": "сводка"}},
        headers=csrf_headers(member.csrf),
    )

    assert started.status_code == 201, started.text
    body = started.json()
    assert body["role_key"] == "analyst"
    assert body["status"] == "queued"
    assert body["source"] == "human"
    assert body["seq"] == 1
    assert body["input_payload"] == {"brief": "сводка"}

    card = await team.owner.client.get(f"/api/tasks/{task_id}")
    assert card.status_code == 200
    assert card.json()["task"]["status"] == "in_progress"
    assert card.json()["task"]["current_role"] == "analyst"
    assert len(card.json()["steps"]) == 1
    assert len(card.json()["timeline"]) == 1

    listed = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert listed.json()[0]["active_step"] is not None
    assert listed.json()[0]["active_step"]["role_key"] == "analyst"


async def test_second_step_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    await _seed_models(db_session, team)

    first = await member.client.post(
        f"/api/tasks/{task_id}/steps",
        json={"role_key": "analyst"},
        headers=csrf_headers(member.csrf),
    )
    assert first.status_code == 201, first.text

    second = await member.client.post(
        f"/api/tasks/{task_id}/steps",
        json={"role_key": "developer"},
        headers=csrf_headers(member.csrf),
    )

    assert second.status_code == 409


async def test_unknown_role_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    response = await member.client.post(
        f"/api/tasks/{task_id}/steps",
        json={"role_key": "unknown_role"},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 400


async def test_step_of_cancelled_task_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    cancelled = await member.client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=csrf_headers(member.csrf),
    )
    assert cancelled.status_code == 200, cancelled.text

    started = await member.client.post(
        f"/api/tasks/{task_id}/steps",
        json={"role_key": "analyst"},
        headers=csrf_headers(member.csrf),
    )

    assert started.status_code == 409


async def test_comment_text_is_not_in_journal(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    commented = await member.client.post(
        f"/api/tasks/{task_id}/comments",
        json={"content": COMMENT},
        headers=csrf_headers(member.csrf),
    )
    assert commented.status_code == 201, commented.text

    events = await read_events(db_session, event_type="task.comment_added")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["task_id"] == task_id
    assert payload["content_length"] == len(COMMENT)
    assert "content" not in payload
    assert COMMENT not in str(payload)


async def test_task_text_is_not_in_journal(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _create_task(
        team,
        project_id,
        title="Секретное название",
        description="Секретное описание",
    )

    events = await read_events(db_session, event_type="task.created")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["project_id"] == project_id
    assert payload["title_length"] == len("Секретное название")
    assert "title" not in payload
    assert "Секретное название" not in str(payload)
    assert "Секретное описание" not in str(payload)
