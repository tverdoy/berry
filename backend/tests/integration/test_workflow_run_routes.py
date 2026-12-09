"""Маршруты прогона: чтение, перезапуск и изменение бюджета, права и границы workspace.

Проверяется тонкий HTTP-слой: право проверяется до доменной операции, изменяющий запрос
требует CSRF, ответ содержит прогон и попытки, а прогона нет и задача чужого workspace не
раскрываются (404). Недостаточная роль и область токена дают 403 с событием отказа
(D10, D12, D14).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from app.agent.models import TURN_QUEUED, AgentSession, AgentTurn, AgentUsage
from app.identity.models import Membership, Project, User, Workspace
from app.office.models import Task
from app.office.roles import ROLES
from app.workflow import attempts, budgets, plans, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_NO_ROUTE,
    RUN_FAILED,
    RUN_RUNNING,
)
from app.workflow.models import ExecutionRun, WorkflowVersion
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

ACCESS_DENIED = "identity.access_denied"
BUDGET_CHANGED = "workflow.budget_changed"

# Поля ответа: контракт маршрута задан задачей и не меняется.
RUN_FIELDS = {
    "id",
    "task_id",
    "plan_id",
    "version_id",
    "playbook_slug",
    "status",
    "current_node_key",
    "waiting_nodes_count",
    "iterations",
    "rework_count",
    "spent_cost_usd",
    "spent_tokens",
    "limits",
    "error_code",
    "started_at",
    "finished_at",
}
ATTEMPT_FIELDS = {
    "id",
    "node_key",
    "node_type",
    "role_key",
    "attempt_number",
    "visit_seq",
    "retry_seq",
    "plan_version_id",
    "fanout_group_id",
    "git_branch",
    "head_commit_sha",
    "status",
    "outcome",
    "error_code",
    "step_id",
    "session_id",
    "turn_id",
    "started_at",
    "finished_at",
}
LIMIT_KEYS = {"cost_usd", "tokens", "max_iterations", "max_rework"}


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
    """Проект workspace команды: задачи прогона живут в нём."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _task(db_session: AsyncSession, *, team: Team, project_id: uuid.UUID) -> Task:
    """Задача офиса: у неё читается и меняется прогон."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача с прогоном",
        description="",
    )
    db_session.add(task)
    await db_session.flush()
    await db_session.commit()
    return task


async def _foreign_task(db_session: AsyncSession) -> Task:
    """Задача чужого workspace: прогон её не раскрывается."""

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


async def _run(
    db_session: AsyncSession, *, team: Team, project_id: uuid.UUID
) -> tuple[Task, ExecutionRun, WorkflowVersion]:
    """Задача с активной версией плана и прогоном: их читают маршруты прогона."""

    task = await _task(db_session, team=team, project_id=project_id)
    version = await plans.save_version(
        db_session,
        workspace_id=team.workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=frozenset(ROLES),
    )
    run = await runs.create_run(db_session, workspace_id=team.workspace_id, task_id=task.id)
    await db_session.commit()
    return task, run, version


async def _attempt_with_usage(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
    run: ExecutionRun,
    version: WorkflowVersion,
    node_key: str,
    cost: Decimal,
    tokens: int,
) -> Any:
    """Попытка ноды с записью расхода: расход прогона считается по ней (D12)."""

    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node(node_key)
    assert node is not None
    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"brief": "текст задачи"}
    )
    agent_session = AgentSession(
        workspace_id=team.workspace_id, project_id=project_id, title="Роль", kind="role"
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    attempt.session_id = agent_session.id
    attempt.turn_id = turn.id
    db_session.add(
        AgentUsage(
            session_id=agent_session.id,
            turn_id=turn.id,
            provider_type="openai",
            model_identifier="test-model",
            input_tokens=tokens,
            output_tokens=0,
            cost=cost,
        )
    )
    await db_session.flush()
    # Накопленный расход прогона пересчитывается по записям расхода ходов (D12).
    await budgets.refresh_run_spend(db_session, run=run)
    await db_session.commit()
    return attempt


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


async def test_get_run_returns_run_and_attempts(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Чтение прогона отдаёт прогон по контракту и список его попыток."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, run, version = await _run(db_session, team=team, project_id=project_id)
    await _attempt_with_usage(
        db_session,
        team=team,
        project_id=project_id,
        run=run,
        version=version,
        node_key="analyst",
        cost=Decimal("0.250000"),
        tokens=100,
    )

    response = await team.owner.client.get(f"/api/tasks/{task.id}/workflow/run")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"run", "attempts"}
    assert set(payload["run"]) == RUN_FIELDS
    assert payload["run"]["id"] == str(run.id)
    assert payload["run"]["task_id"] == str(task.id)
    assert payload["run"]["status"] == RUN_RUNNING
    assert payload["run"]["current_node_key"] == "analyst"
    assert payload["run"]["iterations"] == 1
    assert payload["run"]["rework_count"] == 0
    assert payload["run"]["error_code"] is None
    assert isinstance(payload["run"]["spent_cost_usd"], str)
    assert set(payload["run"]["limits"]) == LIMIT_KEYS
    assert len(payload["attempts"]) == 1
    assert set(payload["attempts"][0]) == ATTEMPT_FIELDS
    assert payload["attempts"][0]["node_key"] == "analyst"
    assert payload["attempts"][0]["node_type"] == "agent"
    assert payload["attempts"][0]["role_key"] == "analyst"
    assert payload["attempts"][0]["attempt_number"] == 1
    assert payload["attempts"][0]["status"] == "queued"


async def test_get_run_without_run_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """У задачи без прогона чтение прогона отвечает 404."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.owner.client.get(f"/api/tasks/{task.id}/workflow/run")

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_get_run_of_foreign_task_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Задача чужого workspace не раскрывается: 404 (D7)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_task(db_session)

    response = await team.owner.client.get(f"/api/tasks/{foreign.id}/workflow/run")

    assert response.status_code == 404, response.text


async def test_read_is_allowed_for_every_role(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Чтение прогона доступно всем ролям workspace: право workflow.read (D14)."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    for member in (team.owner, team.by_role("member"), team.by_role("viewer")):
        response = await member.client.get(f"/api/tasks/{task.id}/workflow/run")
        assert response.status_code == 200, (member.username, response.text)
        assert response.json()["run"]["status"] == RUN_RUNNING


async def test_restart_creates_new_run_from_stop_node(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Перезапуск остановленного прогона создаёт прогон с ноды остановки (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, run, version = await _run(db_session, team=team, project_id=project_id)
    attempt = await _attempt_with_usage(
        db_session,
        team=team,
        project_id=project_id,
        run=run,
        version=version,
        node_key="developer",
        cost=Decimal("1.500000"),
        tokens=1200,
    )
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_FAILED, error_code=ERROR_NO_ROUTE
    )
    await runs.fail_run(db_session, run=run, error_code=ERROR_NO_ROUTE)
    await db_session.commit()

    response = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert set(payload) == {"run", "attempts"}
    assert set(payload["run"]) == RUN_FIELDS
    assert payload["run"]["id"] != str(run.id)
    assert payload["run"]["status"] == RUN_RUNNING
    assert payload["run"]["current_node_key"] == "developer"
    # Накопленный расход сохраняется: перезапуск не обходит бюджет (D12).
    assert payload["run"]["spent_cost_usd"] == "1.500000"
    assert payload["run"]["spent_tokens"] == 1200
    assert len(payload["attempts"]) == 1
    assert payload["attempts"][0]["node_key"] == "developer"
    assert payload["attempts"][0]["attempt_number"] == 1


async def test_restart_of_active_run_is_conflict(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Активный прогон перезапустить нельзя: 409 (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"


async def test_restart_without_run_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """У задачи без прогона перезапуск отвечает 404."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_restart_of_foreign_task_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Перезапуск прогона чужой задачи не раскрывается: 404 (D7)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_task(db_session)

    response = await team.owner.client.post(
        f"/api/tasks/{foreign.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_restart_requires_csrf(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(f"/api/tasks/{task.id}/workflow/restart")

    assert response.status_code == 403, response.text


async def test_change_budget_updates_limits_and_keeps_spend(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Изменение бюджета обновляет лимиты и не меняет накопленный расход (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, run, _ = await _run(db_session, team=team, project_id=project_id)
    run.spent_cost_usd = Decimal("1.500000")
    run.spent_tokens = 1200
    await db_session.commit()

    response = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 12.5, "tokens": 100000}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"run"}
    assert set(body["run"]) == RUN_FIELDS
    limits = body["run"]["limits"]
    assert set(limits) == LIMIT_KEYS
    assert limits["cost_usd"] == 12.5
    assert limits["tokens"] == 100000
    assert body["run"]["spent_cost_usd"] == "1.500000"
    assert body["run"]["spent_tokens"] == 1200

    db_session.expire_all()
    events = await read_events(db_session, event_type=BUDGET_CHANGED)
    assert len(events) == 1
    assert events[0].payload["limits"]["cost_usd"] == 12.5
    assert events[0].payload["previous_limits"]["cost_usd"] != 12.5
    assert events[0].payload["changed_by"] == str(team.owner.user_id)


async def test_change_budget_keeps_limits_of_absent_keys(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Ключа в теле нет — лимит не меняется: остальные лимиты сохраняются (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    first = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 7.5, "max_rework": 3}},
        headers=csrf_headers(team.owner.csrf),
    )
    assert first.status_code == 200, first.text

    second = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"tokens": 500000}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert second.status_code == 200, second.text
    limits = second.json()["run"]["limits"]
    assert limits["cost_usd"] == 7.5
    assert limits["max_rework"] == 3
    assert limits["tokens"] == 500000


async def test_change_budget_removes_limit_with_null(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Явный null снимает лимит: в ответе ключ остаётся со значением null (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    first = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 7.5, "tokens": 500000}},
        headers=csrf_headers(team.owner.csrf),
    )
    assert first.status_code == 200, first.text
    assert first.json()["run"]["limits"]["cost_usd"] == 7.5

    removed = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": None}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert removed.status_code == 200, removed.text
    limits = removed.json()["run"]["limits"]
    assert set(limits) == LIMIT_KEYS
    assert limits["cost_usd"] is None
    assert limits["tokens"] == 500000

    db_session.expire_all()
    events = await read_events(db_session, event_type=BUDGET_CHANGED)
    assert len(events) == 2
    assert events[-1].payload["limits"].get("cost_usd") is None
    assert events[-1].payload["previous_limits"]["cost_usd"] == 7.5


async def test_change_budget_without_run_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """У задачи без прогона изменение бюджета отвечает 404."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)

    response = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_change_budget_of_foreign_task_is_not_found(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Бюджет прогона чужой задачи не раскрывается: 404 (D7)."""

    team = await create_team(client_factory, roles=())
    foreign = await _foreign_task(db_session)

    response = await team.owner.client.put(
        f"/api/tasks/{foreign.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 404, response.text


async def test_change_budget_requires_csrf(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D13)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    response = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
    )

    assert response.status_code == 403, response.text


async def test_write_is_denied_for_viewer(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Роль без права workflow.write получает 403 и событие отказа (D14)."""

    team = await create_team(client_factory, roles=("viewer",))
    project_id = await _create_project(team)
    task, run, version = await _run(db_session, team=team, project_id=project_id)
    attempt = await _attempt_with_usage(
        db_session,
        team=team,
        project_id=project_id,
        run=run,
        version=version,
        node_key="developer",
        cost=Decimal("0.100000"),
        tokens=10,
    )
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_FAILED, error_code=ERROR_NO_ROUTE
    )
    await runs.fail_run(db_session, run=run, error_code=ERROR_NO_ROUTE)
    await db_session.commit()

    restart = await team.by_role("viewer").client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.by_role("viewer").csrf),
    )
    budget = await team.by_role("viewer").client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
        headers=csrf_headers(team.by_role("viewer").csrf),
    )

    assert restart.status_code == 403, restart.text
    assert budget.status_code == 403, budget.text
    db_session.expire_all()
    events = await read_events(db_session, event_type=ACCESS_DENIED)
    assert len(events) == 2
    assert {event.payload["action"] for event in events} == {"workflow.write"}


async def test_write_is_allowed_for_member(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Участник с правом workflow.write меняет бюджет прогона (D14)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)

    response = await team.by_role("member").client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 9.0}},
        headers=csrf_headers(team.by_role("member").csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json()["run"]["limits"]["cost_usd"] == 9.0


async def test_token_without_workflow_scope_is_denied(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Токен без областей workflows:read и workflows:write не работает с прогоном (D14)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)
    read_token = await _issue_token(team, scopes=["tasks:read"])

    read = await team.owner.client.get(
        f"/api/tasks/{task.id}/workflow/run", headers=_bearer(read_token)
    )
    write = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
        headers=_bearer(read_token),
    )

    assert read.status_code == 403, read.text
    assert write.status_code == 403, write.text
    db_session.expire_all()
    events = await read_events(db_session, event_type=ACCESS_DENIED)
    assert len(events) == 2
    assert {event.payload["action"] for event in events} == {"workflow.read", "workflow.write"}


async def test_token_with_workflow_scope_is_allowed(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Токен с областями workflows:read и workflows:write работает с прогоном (D14)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, _, _ = await _run(db_session, team=team, project_id=project_id)
    token = await _issue_token(team, scopes=["workflows:read", "workflows:write"])

    read = await team.owner.client.get(f"/api/tasks/{task.id}/workflow/run", headers=_bearer(token))
    assert read.status_code == 200, read.text

    budget = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 3.5}},
        headers=_bearer(token),
    )
    assert budget.status_code == 200, budget.text
    assert budget.json()["run"]["limits"]["cost_usd"] == 3.5


async def test_budget_change_and_restart_after_exhaustion(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Участник поднимает бюджет остановленного прогона и перезапускает его (D12)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, run, version = await _run(db_session, team=team, project_id=project_id)
    attempt = await _attempt_with_usage(
        db_session,
        team=team,
        project_id=project_id,
        run=run,
        version=version,
        node_key="developer",
        cost=Decimal("2.000000"),
        tokens=3000,
    )
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_FAILED, error_code=ERROR_BUDGET_EXHAUSTED
    )
    await runs.fail_run(db_session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
    await db_session.commit()

    lowered = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 1.0}},
        headers=csrf_headers(team.owner.csrf),
    )
    assert lowered.status_code == 200, lowered.text
    assert lowered.json()["run"]["status"] == RUN_FAILED

    stopped = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )
    assert stopped.status_code == 201, stopped.text
    # Бюджет не восстановлен: новый прогон сразу останавливается (D12).
    assert stopped.json()["run"]["status"] == RUN_FAILED
    assert stopped.json()["run"]["error_code"] == ERROR_BUDGET_EXHAUSTED

    raised = await team.owner.client.put(
        f"/api/tasks/{task.id}/workflow/budget",
        json={"limits": {"cost_usd": 5.0}},
        headers=csrf_headers(team.owner.csrf),
    )
    assert raised.status_code == 200, raised.text
    assert raised.json()["run"]["limits"]["cost_usd"] == 5.0

    restarted = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )

    assert restarted.status_code == 201, restarted.text
    payload = restarted.json()
    assert payload["run"]["status"] == RUN_RUNNING
    assert payload["run"]["error_code"] is None
    # Накопленный расход сохраняется: продолжение не обходит бюджет (D12).
    assert payload["run"]["spent_cost_usd"] == "2.000000"
    assert payload["run"]["spent_tokens"] == 3000
    assert len(payload["attempts"]) == 1
    assert payload["attempts"][0]["node_key"] == "developer"
