"""Маршруты MCP-серверов проекта: права, конфликты, секреты и проверка (D14).

Значения заголовков и переменных окружения API не возвращает ни одной роли:
в ответе только имена. События аудита публикуются в той же транзакции, что и
изменение сервера.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from app.identity.models import Project, User, Workspace
from app.tools.events import MCP_SERVER_CREATED, MCP_SERVER_DELETED, MCP_SERVER_UPDATED
from app.tools.mcp.service import McpToolService, create_server
from scripts.fake_mcp_server import create_app
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

SECRET_HEADER = "Bearer s3cret-value"
SECRET_ENV = "env-s3cret"


@pytest_asyncio.fixture
async def team(client_factory: ClientFactory) -> Team:
    """Команда workspace: владелец, участник и наблюдатель."""

    return await create_team(client_factory)


@pytest_asyncio.fixture
async def project_id(team: Team) -> uuid.UUID:
    """Проект workspace для маршрутов MCP."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


def _base(team: Team, project_id: uuid.UUID) -> str:
    """Адрес списка MCP-серверов проекта."""

    return f"/api/workspaces/{team.workspace_id}/projects/{project_id}/mcp-servers"


async def _create_server(team: Team, project_id: uuid.UUID, **payload: object) -> httpx.Response:
    """Создаёт MCP-сервер от имени владельца."""

    body: dict[str, object] = {
        "name": "Фиктивный",
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
    }
    body.update(payload)
    return await team.owner.client.post(
        _base(team, project_id), json=body, headers=csrf_headers(team.owner.csrf)
    )


async def test_owner_creates_server_and_sees_only_secret_names(
    team: Team, project_id: uuid.UUID
) -> None:
    """Созданный сервер отдаёт имена секретов, но не их значения."""

    response = await _create_server(
        team,
        project_id,
        headers={"Authorization": SECRET_HEADER},
        env={"TOKEN": SECRET_ENV},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["header_names"] == ["Authorization"]
    assert body["env_names"] == ["TOKEN"]
    assert body["requires_approval"] is True
    assert SECRET_HEADER not in response.text
    assert SECRET_ENV not in response.text


async def test_created_server_publishes_audit_event(
    team: Team, project_id: uuid.UUID, db_session: AsyncSession
) -> None:
    """Изменение сервера публикует событие аудита без значений секретов."""

    await _create_server(
        team, project_id, headers={"Authorization": SECRET_HEADER}, env={"TOKEN": SECRET_ENV}
    )

    events = await read_events(db_session, event_type=MCP_SERVER_CREATED)

    assert len(events) == 1
    payload = events[0].payload
    assert payload["name"] == "Фиктивный"
    assert payload["transport"] == "http"
    assert payload["requires_approval"] is True
    assert SECRET_HEADER not in str(payload)
    assert SECRET_ENV not in str(payload)


async def test_member_can_read_servers_but_not_change_them(
    team: Team, project_id: uuid.UUID
) -> None:
    """Чтение доступно всем ролям, изменение — владельцу и администратору."""

    await _create_server(team, project_id)
    member = team.by_role("member")

    listing = await member.client.get(_base(team, project_id))
    created = await member.client.post(
        _base(team, project_id),
        json={"name": "Ещё", "transport": "http", "url": "https://mcp.example.com/mcp"},
        headers=csrf_headers(member.csrf),
    )

    assert listing.status_code == 200, listing.text
    assert len(listing.json()["servers"]) == 1
    assert created.status_code == 403, created.text
    assert created.json()["error"]["code"] == "permission_denied"


async def test_viewer_cannot_change_servers(team: Team, project_id: uuid.UUID) -> None:
    """Наблюдатель не управляет MCP-серверами."""

    await _create_server(team, project_id)
    viewer = team.by_role("viewer")

    response = await viewer.client.post(
        _base(team, project_id),
        json={"name": "Ещё", "transport": "http", "url": "https://mcp.example.com/mcp"},
        headers=csrf_headers(viewer.csrf),
    )

    assert response.status_code == 403, response.text


async def test_duplicate_name_returns_conflict(team: Team, project_id: uuid.UUID) -> None:
    """Повторное название сервера в проекте отклоняется."""

    await _create_server(team, project_id)

    response = await _create_server(team, project_id)

    assert response.status_code == 409, response.text


async def test_disabled_approval_returns_bad_request(team: Team, project_id: uuid.UUID) -> None:
    """Отключение обязательного подтверждения отклоняется."""

    response = await _create_server(team, project_id, requires_approval=False)

    assert response.status_code == 400, response.text


async def test_private_address_returns_bad_request(
    team: Team, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Приватный адрес сервера отклоняется."""

    async def resolve_loopback(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", resolve_loopback)

    response = await _create_server(team, project_id, url="http://127.0.0.1:8003/mcp")

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "mcp_forbidden_address"


async def test_patch_replaces_secret_set_entirely(team: Team, project_id: uuid.UUID) -> None:
    """Набор секретов заменяется целиком, отсутствующий объект не меняется."""

    created = await _create_server(
        team, project_id, headers={"Authorization": SECRET_HEADER}, env={"TOKEN": SECRET_ENV}
    )
    server_id = created.json()["id"]

    replaced = await team.owner.client.patch(
        f"{_base(team, project_id)}/{server_id}",
        json={"headers": {"X-Api-Key": "another-value"}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["header_names"] == ["X-Api-Key"]
    assert body["env_names"] == ["TOKEN"]
    assert "another-value" not in replaced.text
    assert SECRET_HEADER not in replaced.text


async def test_patch_publishes_audit_event(
    team: Team, project_id: uuid.UUID, db_session: AsyncSession
) -> None:
    """Изменение сервера публикует событие аудита."""

    created = await _create_server(team, project_id)

    response = await team.owner.client.patch(
        f"{_base(team, project_id)}/{created.json()['id']}",
        json={"enabled": False},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    events = await read_events(db_session, event_type=MCP_SERVER_UPDATED)
    assert len(events) == 1
    assert events[0].payload["changed_fields"] == ["enabled"]


async def test_foreign_workspace_server_is_not_found(
    team: Team, project_id: uuid.UUID, db_session: AsyncSession
) -> None:
    """Сервер чужого workspace не виден и не изменяется."""

    user = User(username="outsider", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    project = Project(workspace_id=workspace.id, name="Other product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()
    foreign = await create_server(
        db_session,
        project_id=project.id,
        name="Чужой",
        transport="http",
        url="https://mcp.example.com/mcp",
    )
    await db_session.commit()

    response = await team.owner.client.patch(
        f"{_base(team, project_id)}/{foreign.id}",
        json={"enabled": False},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_delete_removes_server(
    team: Team, project_id: uuid.UUID, db_session: AsyncSession
) -> None:
    """Удаление сервера убирает его из списка и публикует событие аудита."""

    created = await _create_server(team, project_id)

    response = await team.owner.client.delete(
        f"{_base(team, project_id)}/{created.json()['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 204, response.text
    listing = await team.owner.client.get(_base(team, project_id))
    assert listing.json()["servers"] == []
    events = await read_events(db_session, event_type=MCP_SERVER_DELETED)
    assert len(events) == 1


async def test_check_reports_tools(
    team: Team, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка подключения возвращает тулзы сервера."""

    def factory(*, project_id: uuid.UUID) -> McpToolService:
        return McpToolService(
            project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
        )

    monkeypatch.setattr("app.api.routes.mcp_servers.build_mcp_service", factory)
    created = await _create_server(team, project_id)

    response = await team.owner.client.post(
        f"{_base(team, project_id)}/{created.json()['id']}/check",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert [tool["name"] for tool in body["tools"]] == ["echo", "sum"]
    assert body["error_code"] is None


async def test_member_cannot_check_connection(
    team: Team, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка подключения MCP требует права mcp.manage (owner/admin), member получает 403."""

    def factory(*, project_id: uuid.UUID) -> McpToolService:
        return McpToolService(
            project_id=project_id, http_transport=httpx.ASGITransport(app=create_app())
        )

    monkeypatch.setattr("app.api.routes.mcp_servers.build_mcp_service", factory)
    created = await _create_server(team, project_id)
    member = team.by_role("member")

    response = await member.client.post(
        f"{_base(team, project_id)}/{created.json()['id']}/check",
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403, response.text


async def test_check_reports_error_for_unavailable_server(
    team: Team, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Недоступный сервер даёт в проверке код ошибки без значений секретов."""

    def factory(*, project_id: uuid.UUID) -> McpToolService:
        return McpToolService(project_id=project_id, http_transport=_BrokenTransport())

    monkeypatch.setattr("app.api.routes.mcp_servers.build_mcp_service", factory)
    created = await _create_server(team, project_id, headers={"Authorization": SECRET_HEADER})

    response = await team.owner.client.post(
        f"{_base(team, project_id)}/{created.json()['id']}/check",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "mcp_unavailable"
    assert body["tools"] == []
    assert SECRET_HEADER not in response.text


async def test_mutation_without_csrf_is_denied(team: Team, project_id: uuid.UUID) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется."""

    response = await team.owner.client.post(
        _base(team, project_id),
        json={"name": "Без CSRF", "transport": "http", "url": "https://mcp.example.com/mcp"},
    )

    assert response.status_code == 403, response.text


class _BrokenTransport(httpx.AsyncBaseTransport):
    """Транспорт без соединения: сервер недоступен."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("соединение отклонено", request=request)


async def test_env_name_with_shell_metacharacters_is_rejected(
    team: Team, project_id: uuid.UUID
) -> None:
    """Имя переменной окружения проверяется: имя-команда не принимается."""

    response = await _create_server(
        team, project_id, transport="stdio", command="server", env={"X; id > /tmp/pwn; Y": "value"}
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_secret_value_longer_than_limit_is_rejected(
    team: Team, project_id: uuid.UUID
) -> None:
    """Значение секрета длиннее лимита не принимается."""

    response = await _create_server(team, project_id, headers={"Authorization": "x" * 5000})

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_too_many_arguments_are_rejected(team: Team, project_id: uuid.UUID) -> None:
    """Число аргументов сервера ограничено."""

    response = await _create_server(team, project_id, args=[f"arg-{index}" for index in range(100)])

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_check_for_stdio_server_without_turn_reports_code(
    team: Team, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка stdio-сервера без контекста хода поднимает одноразовый контейнер (v2, D6)."""

    from app.tools.sandbox.driver import CommandResult, DockerSandboxDriver

    class OfflineRunner:
        async def run(self, *_args: object, **_kwargs: object) -> CommandResult:
            return CommandResult(returncode=1, stdout=b"", stderr=b"cannot connect to docker")

        async def spawn(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("spawn не вызывается при недоступном демоне")

    monkeypatch.setattr(
        "app.api.routes.mcp_servers.build_mcp_service",
        lambda *, project_id: McpToolService(
            project_id=project_id,
            docker_driver=DockerSandboxDriver(runner=OfflineRunner()),  # type: ignore[arg-type]
        ),
    )
    created = await _create_server(team, project_id, transport="stdio", command="server", url=None)
    assert created.status_code == 201, created.text

    response = await team.owner.client.post(
        f"{_base(team, project_id)}/{created.json()['id']}/check",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "mcp_unavailable"
    assert body["tools"] == []
