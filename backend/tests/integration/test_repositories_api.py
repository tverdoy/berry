"""Маршруты настроек репозитория и pull request'ов: права, 404, CSRF, маска (D7, D14).

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющие
запросы требуют CSRF, значение токена наружу не отдаётся.
"""

from __future__ import annotations

import uuid

from app.tools.models import PullRequest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers

TOKEN = "ghp-api-token-value"


async def _create_project(team: Team) -> str:
    """Проект в workspace команды."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _repository_url(team: Team, project_id: str) -> str:
    return f"/api/workspaces/{team.workspace_id}/projects/{project_id}/repository"


async def test_repository_is_not_configured_by_default(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Без настроек репозитория проект отвечает configured=false."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.get(_repository_url(team, project_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is False
    assert body["token_mask"] is None


async def test_owner_configures_repository_and_gets_mask_only(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Настройка возвращает маску токена: открытое значение не отдаётся (D7, D8)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _repository_url(team, project_id),
        json={
            "url": "https://github.com/berry/tools.git",
            "default_branch": "main",
            "token": TOKEN,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["provider"] == "github"
    assert body["url"] == "https://github.com/berry/tools.git"
    assert body["default_branch"] == "main"
    assert body["token_mask"]
    assert TOKEN not in response.text

    read = await team.owner.client.get(_repository_url(team, project_id))
    assert read.status_code == 200, read.text
    assert TOKEN not in read.text
    assert read.json()["token_mask"] == body["token_mask"]


async def test_member_cannot_change_repository(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Изменение настроек доступно только владельцу и администратору (D13)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    member = team.by_role("member")

    response = await member.client.put(
        _repository_url(team, project_id),
        json={"url": "https://github.com/berry/tools.git", "default_branch": "main"},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_viewer_can_read_repository(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Чтение настроек доступно всем ролям (D13)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    viewer = team.by_role("viewer")

    response = await viewer.client.get(_repository_url(team, project_id))

    assert response.status_code == 200, response.text
    assert response.json()["configured"] is False


async def test_foreign_workspace_returns_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Чужой workspace не раскрывается: ответ 404 (D13)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.get(
        f"/api/workspaces/{uuid.uuid4()}/projects/{project_id}/repository"
    )

    assert response.status_code == 404, response.text


async def test_mutation_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D14)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _repository_url(team, project_id),
        json={"url": "https://github.com/berry/tools.git", "default_branch": "main"},
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_delete_repository_removes_settings(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Удаление настроек возвращает 204 и убирает запись."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    await team.owner.client.put(
        _repository_url(team, project_id),
        json={
            "url": "https://github.com/berry/tools.git",
            "default_branch": "main",
            "token": TOKEN,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    response = await team.owner.client.delete(
        _repository_url(team, project_id),
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 204, response.text
    read = await team.owner.client.get(_repository_url(team, project_id))
    assert read.json()["configured"] is False


async def test_url_with_embedded_credentials_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Адрес со встроенными креденшелами отклоняется с 400 (D6)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _repository_url(team, project_id),
        json={
            "url": "https://user:token@github.com/berry/tools.git",
            "default_branch": "main",
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text


async def test_local_repository_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Локальный репозиторий отклоняется с 400, пока настройка выключена (D6)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        _repository_url(team, project_id),
        json={"url": "/srv/git/remote.git", "default_branch": "main"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text


async def test_pull_requests_are_listed(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Список pull request'ов проекта отдаёт открытые агентом PR (D14)."""

    team = await create_team(client_factory)
    project_id = await _create_project(team)
    db_session.add(
        PullRequest(
            project_id=uuid.UUID(project_id),
            provider="github",
            repository="berry/tools",
            number=7,
            url="https://fake-git.test/berry/tools/pull/7",
            title="Правка",
            head_branch="agent/00000001/00000002",
            base_branch="main",
            status="open",
        )
    )
    await db_session.commit()

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/pull-requests"
    )

    assert response.status_code == 200, response.text
    rows = response.json()["pull_requests"]
    assert len(rows) == 1
    assert rows[0]["number"] == 7
    assert rows[0]["head_branch"] == "agent/00000001/00000002"
    assert rows[0]["base_branch"] == "main"
