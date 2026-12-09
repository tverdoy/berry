"""Маршруты общей очереди подтверждений: состав, фильтры, решение и права (D6, D13).

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющий
запрос требует CSRF, очередь отдаёт оба вида подтверждений с полями вида, фильтры по
статусу, виду и проекту ограничивают выборку, повторное решение и истёкший срок
отвечают 409, недопустимый статус, вид и решение — 400, а подтверждение и проект
чужого workspace не раскрываются (404), в том числе подтверждение смены версии плана,
у которого нет сессии.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.identity.models import Membership, Project, User, Workspace
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
    STEP_RUNNING,
    TASK_AWAITING_ACCEPTANCE,
)
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.office.models import Approval, Task, TaskStep
from app.tools.contracts import TOOL_CALL_PENDING_APPROVAL, TOOL_KIND_BUILTIN
from app.tools.models import AgentToolCall
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Member, Team, create_team, csrf_headers, read_events
from tests.workflow_helpers import save_plan, start_run

# Тип события отказа в доступе: публикуется policy-слоем.
ACCESS_DENIED = "identity.access_denied"

# Поля подтверждения в ответе очереди: состав задаёт вид (D6, D13).
APPROVAL_FIELDS = {
    "id",
    "kind",
    "status",
    "tool_name",
    "summary",
    "task_id",
    "step_id",
    "node_execution_id",
    "requested_at",
    "expires_at",
    "decided_at",
    "decided_by",
    "comment",
    "project_id",
    "session_id",
    "turn_id",
    "run_id",
    "plan_version_id",
    "tool_call_id",
    "arguments",
}

# Поля решения по подтверждению: подтверждение и обновлённые статусы (D8).
DECISION_FIELDS = APPROVAL_FIELDS | {"step", "task", "run"}

TOOL_NAME = "shell_exec"
ARGUMENTS = {"command": "ls"}
SUMMARY = "Отчёт собран, правки внесены"

# Время запроса подтверждений: порядок очереди проверяется по нему.
FIRST_REQUEST = datetime.now(UTC) - timedelta(hours=2)
SECOND_REQUEST = datetime.now(UTC) - timedelta(hours=1)
# Срок ожидания по умолчанию: решение принимается.
DEFAULT_EXPIRY = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


async def _create_project(team: Team, *, name: str = "Product") -> uuid.UUID:
    """Проект workspace команды: подтверждения создаются по проекту."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _tool_call_approval(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
    requested_at: datetime = FIRST_REQUEST,
    expires_at: datetime | None = None,
) -> Approval:
    """Подтверждение вызова тулза: сессия, ход, вызов и запись (D6)."""

    agent_session = AgentSession(
        workspace_id=team.workspace_id,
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
        name=TOOL_NAME,
        kind=TOOL_KIND_BUILTIN,
        arguments=ARGUMENTS,
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name=TOOL_NAME,
        arguments=ARGUMENTS,
        kind=APPROVAL_KIND_TOOL_CALL,
        status=APPROVAL_PENDING,
        requested_at=requested_at,
        expires_at=expires_at or datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


async def _acceptance_approval(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
    requested_at: datetime = SECOND_REQUEST,
    expires_at: datetime | None = None,
) -> Approval:
    """Подтверждение приёмки задачи: задача, шаг, сессия роли и запись (D6)."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_AWAITING_ACCEPTANCE,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="tester", status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()
    role_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="tester",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()
    turn = AgentTurn(session_id=role_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    approval = Approval(
        session_id=role_session.id,
        turn_id=turn.id,
        task_id=task.id,
        step_id=step.id,
        summary=SUMMARY,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        status=APPROVAL_PENDING,
        requested_at=requested_at,
        expires_at=expires_at or datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


async def _foreign_workspace(db_session: AsyncSession) -> tuple[Workspace, Project]:
    """Чужой workspace с проектом: участник нашей команды их не видит."""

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
    return workspace, project


async def _foreign_approval(db_session: AsyncSession) -> Approval:
    """Подтверждение в чужом workspace: участник нашей команды его не видит."""

    workspace, project = await _foreign_workspace(db_session)
    agent_session = AgentSession(
        workspace_id=workspace.id,
        project_id=project.id,
        title="Чужой ход",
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
        name=TOOL_NAME,
        kind=TOOL_KIND_BUILTIN,
        arguments=ARGUMENTS,
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name=TOOL_NAME,
        arguments=ARGUMENTS,
        kind=APPROVAL_KIND_TOOL_CALL,
        status=APPROVAL_PENDING,
        requested_at=FIRST_REQUEST,
        expires_at=datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


async def _foreign_plan_change_approval(db_session: AsyncSession) -> tuple[Approval, Project]:
    """Подтверждение смены версии плана в чужом workspace: у него нет сессии (D7)."""

    workspace, project = await _foreign_workspace(db_session)
    task = Task(
        workspace_id=workspace.id,
        project_id=project.id,
        title="Чужая задача с планом",
        description="",
    )
    db_session.add(task)
    await db_session.flush()
    version = await save_plan(db_session, workspace_id=workspace.id, task_id=task.id)
    run = await start_run(db_session, workspace_id=workspace.id, task_id=task.id)
    approval = Approval(
        task_id=task.id,
        plan_version_id=version.id,
        run_id=None,
        execution_run_id=run.id,
        summary=SUMMARY,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        status=APPROVAL_PENDING,
        requested_at=FIRST_REQUEST,
        expires_at=datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval, project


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


async def test_queue_lists_both_kinds_with_kind_fields(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Очередь отдаёт оба вида подтверждений с полями вида (D6, D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    tool_call = await _tool_call_approval(db_session, team=team, project_id=project_id)
    acceptance = await _acceptance_approval(db_session, team=team, project_id=project_id)

    response = await team.owner.client.get("/api/approvals")

    assert response.status_code == 200, response.text
    items = response.json()["approvals"]
    assert [item["id"] for item in items] == [str(tool_call.id), str(acceptance.id)]

    call_item = items[0]
    assert set(call_item) == APPROVAL_FIELDS
    assert call_item["kind"] == APPROVAL_KIND_TOOL_CALL
    assert call_item["status"] == APPROVAL_PENDING
    assert call_item["tool_name"] == TOOL_NAME
    assert call_item["arguments"] == ARGUMENTS
    assert call_item["tool_call_id"] == str(tool_call.tool_call_id)
    assert call_item["task_id"] is None
    assert call_item["step_id"] is None
    assert call_item["summary"] is None
    assert call_item["project_id"] == str(project_id)
    assert call_item["session_id"] == str(tool_call.session_id)
    assert call_item["turn_id"] == str(tool_call.turn_id)
    assert call_item["decided_at"] is None
    assert call_item["decided_by"] is None
    assert call_item["comment"] is None
    assert call_item["requested_at"]
    assert call_item["expires_at"]

    acceptance_item = items[1]
    assert acceptance_item["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE
    assert acceptance_item["task_id"] == str(acceptance.task_id)
    assert acceptance_item["step_id"] == str(acceptance.step_id)
    assert acceptance_item["summary"] == SUMMARY
    assert acceptance_item["tool_name"] is None
    assert acceptance_item["tool_call_id"] is None
    assert acceptance_item["arguments"] is None


async def test_queue_filters_by_kind_and_project(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Фильтры по виду и проекту ограничивают очередь (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    other_project_id = await _create_project(team, name="Other")
    tool_call = await _tool_call_approval(db_session, team=team, project_id=project_id)
    await _acceptance_approval(db_session, team=team, project_id=other_project_id)

    only_tool = await team.owner.client.get(
        "/api/approvals", params={"kind": APPROVAL_KIND_TOOL_CALL}
    )
    assert only_tool.status_code == 200, only_tool.text
    assert [item["id"] for item in only_tool.json()["approvals"]] == [str(tool_call.id)]

    only_acceptance = await team.owner.client.get(
        "/api/approvals", params={"kind": APPROVAL_KIND_TASK_ACCEPTANCE}
    )
    assert only_acceptance.status_code == 200, only_acceptance.text
    assert [item["kind"] for item in only_acceptance.json()["approvals"]] == [
        APPROVAL_KIND_TASK_ACCEPTANCE
    ]

    by_project = await team.owner.client.get(
        "/api/approvals", params={"project_id": str(other_project_id)}
    )
    assert by_project.status_code == 200, by_project.text
    assert [item["project_id"] for item in by_project.json()["approvals"]] == [
        str(other_project_id)
    ]

    without_project = await team.owner.client.get("/api/approvals")
    assert without_project.status_code == 200, without_project.text
    assert len(without_project.json()["approvals"]) == 2


async def test_queue_filters_by_status_and_limit(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Фильтр по статусу и лимит: решённые подтверждения не смешиваются с ожидающими."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    tool_call = await _tool_call_approval(db_session, team=team, project_id=project_id)
    await _acceptance_approval(db_session, team=team, project_id=project_id)

    decided = await team.owner.client.post(
        f"/api/approvals/{tool_call.id}/decide",
        json={"decision": "approve", "comment": "можно"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert decided.status_code == 200, decided.text

    pending = await team.owner.client.get("/api/approvals")
    assert pending.status_code == 200, pending.text
    assert [item["kind"] for item in pending.json()["approvals"]] == [APPROVAL_KIND_TASK_ACCEPTANCE]

    approved = await team.owner.client.get("/api/approvals", params={"status": APPROVAL_APPROVED})
    assert approved.status_code == 200, approved.text
    assert [item["id"] for item in approved.json()["approvals"]] == [str(tool_call.id)]

    everything = await team.owner.client.get("/api/approvals", params={"status": "all"})
    assert everything.status_code == 200, everything.text
    assert len(everything.json()["approvals"]) == 2

    limited = await team.owner.client.get("/api/approvals", params={"limit": 1})
    assert limited.status_code == 200, limited.text
    assert len(limited.json()["approvals"]) == 1

    out_of_range = await team.owner.client.get("/api/approvals", params={"limit": 0})
    assert out_of_range.status_code == 400, out_of_range.text


async def test_queue_rejects_unknown_status_and_kind(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Недопустимый статус или вид отвечают 400 (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _tool_call_approval(db_session, team=team, project_id=project_id)

    unknown_status = await team.owner.client.get("/api/approvals", params={"status": "unknown"})
    assert unknown_status.status_code == 400, unknown_status.text
    assert unknown_status.json()["error"]["code"] == "validation_error"

    unknown_kind = await team.owner.client.get("/api/approvals", params={"kind": "unknown"})
    assert unknown_kind.status_code == 400, unknown_kind.text
    assert unknown_kind.json()["error"]["code"] == "validation_error"


async def test_queue_of_foreign_project_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Проект чужого workspace не раскрывается: 404 (D13)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_approval(db_session)
    session = await db_session.get(AgentSession, foreign.session_id)
    assert session is not None

    response = await team.owner.client.get(
        "/api/approvals", params={"project_id": str(session.project_id)}
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_queue_without_scope_is_denied(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области approvals:read отклоняется: 403 и событие отказа."""

    team = await create_team(client_factory, roles=())
    token = await _issue_token(team, scopes=["workspaces:read"])

    response = await team.owner.client.get("/api/approvals", headers=_bearer(token))

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert {event.payload["action"] for event in denied} == {"approval.read"}
    assert {event.payload["reason"] for event in denied} == {"missing_token_scope"}


async def test_member_reads_queue(client_factory: ClientFactory, db_session: AsyncSession) -> None:
    """Право `approval.read` есть у всех ролей workspace (D13)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    await _tool_call_approval(db_session, team=team, project_id=project_id)

    response = await team.by_role("member").client.get("/api/approvals")

    assert response.status_code == 200, response.text
    assert len(response.json()["approvals"]) == 1


async def test_decide_approves_tool_call(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Подтверждение вызова тулза переводит запрос в approved и публикует событие."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _tool_call_approval(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/approvals/{approval.id}/decide",
        json={"decision": "approve", "comment": "можно"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == DECISION_FIELDS
    assert body["id"] == str(approval.id)
    assert body["status"] == APPROVAL_APPROVED
    assert body["comment"] == "можно"
    assert body["decided_by"] == str(team.owner.user_id)
    assert body["decided_at"] is not None
    # Решение возвращает обновлённые статусы шага, задачи и прогона (D8).
    assert body["step"] == {"id": None, "status": None}
    assert body["task"] == {"id": None, "status": None}
    assert body["run"] == {"id": None, "status": None}

    events = await read_events(db_session, event_type=EVENT_APPROVAL_APPROVED)
    assert len(events) == 1
    assert events[0].payload["status"] == APPROVAL_APPROVED


async def test_decide_denies_acceptance(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Отклонение приёмки переводит запрос в denied и публикует событие."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _acceptance_approval(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/approvals/{approval.id}/decide",
        json={"decision": "deny", "comment": "нужны правки"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == DECISION_FIELDS
    assert body["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE
    assert body["status"] == APPROVAL_DENIED
    assert body["comment"] == "нужны правки"
    assert body["decided_by"] == str(team.owner.user_id)
    # Приёмка знает задачу и шаг: ответ возвращает их статусы (D8).
    assert body["task"]["status"] == TASK_AWAITING_ACCEPTANCE
    assert body["step"]["status"] == STEP_RUNNING

    events = await read_events(db_session, event_type=EVENT_APPROVAL_DENIED)
    assert len(events) == 1
    assert events[0].payload["status"] == APPROVAL_DENIED


async def test_second_decision_conflicts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Повторное решение по подтверждению отвечает 409 (D4)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _tool_call_approval(db_session, team=team, project_id=project_id)
    url = f"/api/approvals/{approval.id}/decide"
    first = await team.owner.client.post(
        url, json={"decision": "approve"}, headers=csrf_headers(team.owner.csrf)
    )
    assert first.status_code == 200, first.text

    second = await team.owner.client.post(
        url, json={"decision": "deny"}, headers=csrf_headers(team.owner.csrf)
    )

    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "conflict"


async def test_decision_after_expiry_conflicts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Решение по истёкшему подтверждению отвечает 409 (D4)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _tool_call_approval(
        db_session,
        team=team,
        project_id=project_id,
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    response = await team.owner.client.post(
        f"/api/approvals/{approval.id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"


async def test_member_cannot_decide(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Решение принимают owner и admin: участник получает 403 и событие отказа (D13)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    approval = await _tool_call_approval(db_session, team=team, project_id=project_id)
    member: Member = team.by_role("member")

    response = await member.client.post(
        f"/api/approvals/{approval.id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert {event.payload["action"] for event in denied} == {"approval.decide_tool"}
    assert {event.payload["reason"] for event in denied} == {"insufficient_role"}


async def test_decide_requires_csrf(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Изменяющий запрос без CSRF-токена отвечает 403."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _tool_call_approval(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/approvals/{approval.id}/decide", json={"decision": "approve"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"


async def test_invalid_decision_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Недопустимое решение отвечает 400 (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    approval = await _tool_call_approval(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/approvals/{approval.id}/decide",
        json={"decision": "maybe"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_foreign_approval_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Подтверждение чужого workspace не раскрывается: ответ 404 (D13)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_approval(db_session)

    response = await team.owner.client.post(
        f"/api/approvals/{foreign.id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_plan_change_approval_of_foreign_task_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Подтверждение смены версии плана чужой задачи не раскрывается: 404 (D7, D13).

    У подтверждения вида `plan_change` нет сессии: его workspace и проект берутся из
    задачи, поэтому граница workspace проверяется по задаче (D7).
    """

    team = await create_team(client_factory, roles=())
    foreign, project = await _foreign_plan_change_approval(db_session)
    assert foreign.session_id is None
    assert foreign.turn_id is None

    queue = await team.owner.client.get("/api/approvals")
    assert queue.status_code == 200, queue.text
    assert str(foreign.id) not in {item["id"] for item in queue.json()["approvals"]}

    read = await team.owner.client.get("/api/approvals", params={"project_id": str(project.id)})
    assert read.status_code == 404, read.text
    assert read.json()["error"]["code"] == "not_found"

    decision = await team.owner.client.post(
        f"/api/approvals/{foreign.id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert decision.status_code == 404, decision.text
    assert decision.json()["error"]["code"] == "not_found"


async def test_unknown_approval_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Неизвестный идентификатор подтверждения отвечает 404 (D13)."""

    team = await create_team(client_factory, roles=())

    response = await team.owner.client.post(
        f"/api/approvals/{uuid.uuid4()}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
