"""Integration-тесты маршрутов артефактов офиса: состав, порядок и границы (D13).

Проверяется тонкий HTTP-слой: право `artifact.read` проверяется до операции, список
артефактов идёт в порядке появления, ответ содержит вид, название, содержимое, адрес и
метаданные, а артефакт и задача чужого workspace не раскрываются (404). Отсутствие
области прав у токена даёт 403 с событием отказа, а чтение не публикует событий.
"""

from __future__ import annotations

import uuid

import pytest
from app.office.artifacts import create_artifact
from app.office.contracts import ARTIFACT_LINK, ARTIFACT_REPORT, ARTIFACT_SPEC
from app.office.models import Task
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

# Тип события отказа в доступе: публикуется policy-слоем.
ACCESS_DENIED = "identity.access_denied"

TITLE = "Спецификация API заказов"
CONTENT = "Секретное содержимое артефакта: token=super-secret-value"
URL = "https://example.test/specs/orders"


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


async def _create_project(team: Team, *, name: str = "Product") -> str:
    """Проект workspace команды: артефакты принадлежат его задачам."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_task(team: Team, project_id: str, *, title: str = "Собрать отчёт") -> str:
    """Задача проекта: её артефакты читает маршрут офиса."""

    response = await team.owner.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": title},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_artifact(
    db_session: AsyncSession,
    team: Team,
    *,
    task_id: str,
    kind: str = ARTIFACT_SPEC,
    title: str = TITLE,
    content: str | None = CONTENT,
    url: str | None = None,
    metadata: dict[str, object] | None = None,
) -> str:
    """Артефакт задачи: создаётся сервисом офиса, читается через API."""

    task = await db_session.get(Task, uuid.UUID(task_id))
    assert task is not None
    artifact = await create_artifact(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        kind=kind,
        title=title,
        content=content,
        url=url,
        metadata=metadata,
    )
    await db_session.commit()
    return str(artifact.id)


async def _foreign_task(team: Team) -> str:
    """Задача в другом workspace: её артефакты участнику команды недоступны."""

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
        json={"title": "Чужая задача"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert task.status_code == 201, task.text
    return str(task.json()["id"])


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    """Personal access token участника: сырое значение возвращается один раз."""

    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def test_task_artifacts_are_listed_in_creation_order(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Список артефактов задачи идёт в порядке появления (D9, D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    first = await _create_artifact(db_session, team, task_id=task_id)
    second = await _create_artifact(
        db_session,
        team,
        task_id=task_id,
        kind=ARTIFACT_REPORT,
        title="Отчёт по продажам",
        content=None,
        url=URL,
    )
    third = await _create_artifact(
        db_session,
        team,
        task_id=task_id,
        kind=ARTIFACT_LINK,
        title="Ссылка на документацию",
        content=None,
        url=URL,
    )

    response = await team.owner.client.get(f"/api/tasks/{task_id}/artifacts")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body["artifacts"]] == [first, second, third]
    assert [item["kind"] for item in body["artifacts"]] == [
        ARTIFACT_SPEC,
        ARTIFACT_REPORT,
        ARTIFACT_LINK,
    ]
    assert [item["title"] for item in body["artifacts"]] == [
        TITLE,
        "Отчёт по продажам",
        "Ссылка на документацию",
    ]


async def test_task_artifacts_response_contains_artifact_fields(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ответ списка содержит вид, название, содержимое, адрес, метаданные и время."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(
        db_session, team, task_id=task_id, metadata={"language": "ru"}
    )

    response = await team.owner.client.get(f"/api/tasks/{task_id}/artifacts")

    assert response.status_code == 200, response.text
    artifacts = response.json()["artifacts"]
    assert len(artifacts) == 1
    item = artifacts[0]
    assert item["id"] == artifact_id
    assert item["kind"] == ARTIFACT_SPEC
    assert item["title"] == TITLE
    assert item["content"] == CONTENT
    assert item["url"] is None
    assert item["metadata"] == {"language": "ru"}
    assert item["created_at"]


async def test_single_artifact_returns_its_fields(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Один артефакт отдаётся теми же полями, что и элемент списка."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(
        db_session, team, task_id=task_id, metadata={"language": "ru"}
    )

    response = await team.owner.client.get(f"/api/artifacts/{artifact_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == artifact_id
    assert body["kind"] == ARTIFACT_SPEC
    assert body["title"] == TITLE
    assert body["content"] == CONTENT
    assert body["url"] is None
    assert body["metadata"] == {"language": "ru"}
    assert body["created_at"]


async def test_artifact_with_url_has_no_content(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Артефакт-ссылка отдаёт адрес, содержимое остаётся пустым."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(
        db_session,
        team,
        task_id=task_id,
        kind=ARTIFACT_LINK,
        title="Ссылка на документацию",
        content=None,
        url=URL,
    )

    response = await team.owner.client.get(f"/api/artifacts/{artifact_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"] == URL
    assert body["content"] is None


async def test_empty_task_artifact_list_is_empty(
    client_factory: ClientFactory,
) -> None:
    """У задачи без артефактов список пустой, а не 404."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)

    response = await team.owner.client.get(f"/api/tasks/{task_id}/artifacts")

    assert response.status_code == 200, response.text
    assert response.json() == {"artifacts": []}


async def test_artifact_of_foreign_workspace_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Артефакт чужого workspace недоступен: 404 без раскрытия существования."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    foreign_task_id = await _foreign_task(team)

    task = await db_session.get(Task, uuid.UUID(foreign_task_id))
    assert task is not None
    artifact = await create_artifact(
        db_session,
        workspace_id=task.workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title="Чужой артефакт",
        content=CONTENT,
    )
    await db_session.commit()

    single = await member.client.get(f"/api/artifacts/{artifact.id}")
    listed = await member.client.get(f"/api/tasks/{foreign_task_id}/artifacts")

    assert single.status_code == 404, single.text
    assert single.json()["error"]["code"] == "not_found"
    assert listed.status_code == 404, listed.text


async def test_artifact_of_restricted_project_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ограниченный проект закрыт участнику без явного доступа: 404 (D13)."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Restricted", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201, project.text
    project_id = str(project.json()["id"])
    task_id = await _create_task(team, project_id, title="Задача закрытого проекта")
    artifact_id = await _create_artifact(db_session, team, task_id=task_id)

    listed = await member.client.get(f"/api/tasks/{task_id}/artifacts")
    single = await member.client.get(f"/api/artifacts/{artifact_id}")

    assert listed.status_code == 404, listed.text
    assert single.status_code == 404, single.text


async def test_unknown_artifact_is_not_found(client_factory: ClientFactory) -> None:
    """Неизвестный артефакт и неизвестная задача дают 404."""

    team = await create_team(client_factory, roles=())

    artifact = await team.owner.client.get(f"/api/artifacts/{uuid.uuid4()}")
    task = await team.owner.client.get(f"/api/tasks/{uuid.uuid4()}/artifacts")

    assert artifact.status_code == 404
    assert task.status_code == 404


async def test_viewer_can_read_artifacts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Право `artifact.read` есть у всех ролей workspace, включая наблюдателя."""

    team = await create_team(client_factory, roles=("viewer",))
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(db_session, team, task_id=task_id)

    listed = await viewer.client.get(f"/api/tasks/{task_id}/artifacts")
    single = await viewer.client.get(f"/api/artifacts/{artifact_id}")

    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["artifacts"]] == [artifact_id]
    assert single.status_code == 200, single.text
    assert single.json()["id"] == artifact_id


async def test_token_scope_limits_artifact_read(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области `artifacts:read` не читает артефакты: 403 и отказ в журнале."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(db_session, team, task_id=task_id)
    allowed = await _issue_token(team, scopes=["artifacts:read"], name="reader")
    denied_token = await _issue_token(team, scopes=["tasks:read"], name="wrong")

    reader = await client_factory()
    listed = await reader.get(
        f"/api/tasks/{task_id}/artifacts",
        headers={"Authorization": f"Bearer {allowed}"},
    )
    single = await reader.get(
        f"/api/artifacts/{artifact_id}",
        headers={"Authorization": f"Bearer {allowed}"},
    )
    assert listed.status_code == 200, listed.text
    assert single.status_code == 200, single.text

    outsider = await client_factory()
    refused = await outsider.get(
        f"/api/tasks/{task_id}/artifacts",
        headers={"Authorization": f"Bearer {denied_token}"},
    )
    assert refused.status_code == 403
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied[-1].payload["action"] == "artifact.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_reading_artifacts_publishes_no_events(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Чтение артефактов событий не публикует, а содержимое в журнал не попадает."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task_id = await _create_task(team, project_id)
    artifact_id = await _create_artifact(db_session, team, task_id=task_id)
    before = await read_events(db_session)

    listed = await team.owner.client.get(f"/api/tasks/{task_id}/artifacts")
    single = await team.owner.client.get(f"/api/artifacts/{artifact_id}")

    assert listed.status_code == 200, listed.text
    assert single.status_code == 200, single.text
    after = await read_events(db_session)
    assert len(after) == len(before)
    assert CONTENT not in str([event.payload for event in after])
