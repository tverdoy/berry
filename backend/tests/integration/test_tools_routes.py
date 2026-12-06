"""Integration-тесты маршрутов тулзов и подтверждений: права, 404, 400, 409.

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющие
запросы требуют CSRF, решение по запросу идемпотентно (D4, D13, D14).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.events.models import Event
from app.identity.models import Project, User, Workspace
from app.office.events import APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolSpec,
)
from app.tools.events import TOOL_POLICY_UPDATED
from app.tools.models import AgentToolCall, ProjectToolPolicy, ToolApproval
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Member, Team, create_team, csrf_headers

CATALOG = (
    ToolSpec(
        name="fs_read",
        description="Чтение файла",
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_ALLOWED,
    ),
    ToolSpec(
        name="shell_exec",
        description="Команда в песочнице",
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=True,
    ),
)


async def _create_project(team: Team) -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_approval(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> ToolApproval:
    """Запрос подтверждения по вызову тулза: его решает человек (D4)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Ход с тулзом",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="shell_exec",
        kind=TOOL_KIND_BUILTIN,
        arguments={"command": "ls"},
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = ToolApproval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "ls"},
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


def _approvals_url(team: Team, project_id: str) -> str:
    return f"/api/workspaces/{team.workspace_id}/projects/{project_id}/approvals"


async def test_owner_lists_pending_approvals(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Список запросов проекта отдаёт ожидающие запросы с аргументами (D14)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )

    response = await team.owner.client.get(_approvals_url(team, project_id))

    assert response.status_code == 200, response.text
    approvals = response.json()["approvals"]
    assert [item["id"] for item in approvals] == [str(approval.id)]
    assert approvals[0]["tool_name"] == "shell_exec"
    assert approvals[0]["arguments"] == {"command": "ls"}
    assert approvals[0]["status"] == APPROVAL_PENDING


async def test_member_reads_approvals(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Право `approval.read` есть у всех ролей workspace (D13)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )

    response = await team.by_role("member").client.get(_approvals_url(team, project_id))

    assert response.status_code == 200, response.text


async def test_unknown_status_filter_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Неизвестный статус фильтра отвечает 400."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(f"{_approvals_url(team, project_id)}?status=unknown")

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_owner_approves_request(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Подтверждение переводит запрос в approved и публикует событие аудита."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )

    response = await team.owner.client.post(
        f"{_approvals_url(team, project_id)}/{approval.id}/approve",
        json={"comment": "можно"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == APPROVAL_APPROVED
    assert body["comment"] == "можно"
    assert body["decided_by"] == str(team.owner.user_id)

    events = (
        (await db_session.execute(select(Event).where(Event.type == EVENT_APPROVAL_APPROVED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["status"] == APPROVAL_APPROVED


async def test_second_decision_conflicts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Повторное решение по запросу отвечает 409 (D4)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )
    url = f"{_approvals_url(team, project_id)}/{approval.id}/approve"
    first = await team.owner.client.post(
        url, json={"comment": "можно"}, headers=csrf_headers(team.owner.csrf)
    )
    assert first.status_code == 200, first.text

    second = await team.owner.client.post(
        url, json={"comment": "ещё раз"}, headers=csrf_headers(team.owner.csrf)
    )

    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "conflict"


async def test_member_cannot_decide(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Решение принимают owner и admin: участник получает 403 (D13)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    approval = await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )
    member: Member = team.by_role("member")

    response = await member.client.post(
        f"{_approvals_url(team, project_id)}/{approval.id}/approve",
        json={},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_foreign_approval_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Запрос чужого workspace не раскрывается: ответ 404 (D14)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    stranger = User(username="stranger", password_hash="hash")
    db_session.add(stranger)
    await db_session.flush()
    other = Workspace(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}", created_by=stranger.id)
    db_session.add(other)
    await db_session.flush()
    other_project = Project(workspace_id=other.id, name="Other product", visibility="workspace")
    db_session.add(other_project)
    await db_session.flush()
    approval = await _create_approval(
        db_session, workspace_id=other.id, project_id=other_project.id
    )

    response = await team.owner.client.post(
        f"{_approvals_url(team, project_id)}/{approval.id}/approve",
        json={},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_decision_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Изменяющий запрос без CSRF-токена отвечает 403."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _create_approval(
        db_session, workspace_id=team.workspace_id, project_id=uuid.UUID(project_id)
    )

    response = await team.owner.client.post(
        f"{_approvals_url(team, project_id)}/{approval.id}/approve", json={}
    )

    assert response.status_code == 403, response.text


async def test_tool_catalog_lists_effective_modes(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Каталог тулзов отдаёт спецификации с эффективным режимом (D3, D14)."""

    monkeypatch.setattr("app.api.routes.tools.catalog_specs", lambda: CATALOG)
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools"
    )

    assert response.status_code == 200, response.text
    tools = {item["name"]: item for item in response.json()["tools"]}
    assert tools["fs_read"]["mode"] == TOOL_MODE_ALLOWED
    assert tools["fs_read"]["default_mode"] == TOOL_MODE_ALLOWED
    assert tools["shell_exec"]["mode"] == TOOL_MODE_APPROVAL_REQUIRED
    assert tools["shell_exec"]["approval_mandatory"] is True


async def test_tool_policy_is_changed(
    client_factory: ClientFactory, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Смена режима тулза сохраняется и публикует событие аудита (D3)."""

    monkeypatch.setattr("app.api.routes.tools.catalog_specs", lambda: CATALOG)
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/fs_read",
        json={"mode": TOOL_MODE_APPROVAL_REQUIRED},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"name": "fs_read", "mode": TOOL_MODE_APPROVAL_REQUIRED}
    policy = (
        await db_session.execute(
            select(ProjectToolPolicy).where(
                ProjectToolPolicy.project_id == uuid.UUID(project_id),
                ProjectToolPolicy.tool_name == "fs_read",
            )
        )
    ).scalar_one()
    assert policy.mode == TOOL_MODE_APPROVAL_REQUIRED
    events = (
        (await db_session.execute(select(Event).where(Event.type == TOOL_POLICY_UPDATED)))
        .scalars()
        .all()
    )
    assert len(events) == 1


async def test_unknown_tool_policy_is_rejected(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Режим неизвестного тулза отвечает 400 (D3)."""

    monkeypatch.setattr("app.api.routes.tools.catalog_specs", lambda: CATALOG)
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/unknown_tool",
        json={"mode": TOOL_MODE_ALLOWED},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text


async def test_mandatory_tool_cannot_be_allowed(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Тулз с обязательным подтверждением нельзя разрешить без него (D3)."""

    monkeypatch.setattr("app.api.routes.tools.catalog_specs", lambda: CATALOG)
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/shell_exec",
        json={"mode": TOOL_MODE_ALLOWED},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text


async def test_member_cannot_change_tool_policy(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Смена режима тулза доступна только ролям с правом `tool.manage` (D13)."""

    monkeypatch.setattr("app.api.routes.tools.catalog_specs", lambda: CATALOG)
    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    member: Member = team.by_role("member")

    response = await member.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/fs_read",
        json={"mode": TOOL_MODE_APPROVAL_REQUIRED},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403, response.text
