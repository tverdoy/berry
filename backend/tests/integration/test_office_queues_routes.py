"""Маршрут очередей человека: списки, счётчики, фильтры и права (D7, D13).

Проверяется тонкий HTTP-слой: очередь workspace отдаёт ожидающие вопросы и
подтверждения с фильтрами по проекту и виду, счётчики совпадают с числом
элементов списков, чужой workspace даёт 404, а токен без области прав — 403
с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.observability.metrics import render_metrics
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
    STEP_RUNNING,
    TASK_AWAITING_ACCEPTANCE,
)
from app.office.models import Approval, Task, TaskStep
from app.office.questions import create_question
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

# Тип события отказа в доступе: публикуется policy-слоем.
ACCESS_DENIED = "identity.access_denied"

# Срок ожидания подтверждения: решение принимается.
DEFAULT_EXPIRY = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


async def _create_project(team: Team, *, name: str = "Product") -> uuid.UUID:
    """Проект workspace команды: очередь показывает вопросы и подтверждения проекта."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _task_with_step(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
) -> tuple[Task, TaskStep, AgentSession, AgentTurn]:
    """Задача со шагом, сессией роли и ходом: основа для вопроса и подтверждения."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача очередей",
        description="",
        status=TASK_AWAITING_ACCEPTANCE,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()
    agent_session = AgentSession(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="analyst",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    return task, step, agent_session, turn


async def _ask(
    db_session: AsyncSession,
    *,
    team: Team,
    task: Task,
    step: TaskStep,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    text: str,
) -> uuid.UUID:
    """Вопрос роли человеку: в очереди он ждёт ответа человека."""

    question = await create_question(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        step=step,
        session_id=session_id,
        turn_id=turn_id,
        question=text,
    )
    await db_session.commit()
    return question.id


async def _approval(
    db_session: AsyncSession,
    *,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    kind: str,
    task_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Ожидающее подтверждение: строка очереди подтверждений."""

    approval = Approval(
        session_id=session_id,
        turn_id=turn_id,
        task_id=task_id,
        step_id=step_id,
        kind=kind,
        status=APPROVAL_PENDING,
        summary="Результат готов к проверке",
        requested_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval.id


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


def _shown_items(kind: str) -> float:
    """Число показанных записей очереди по виду: из ответа /metrics (D15)."""

    prefix = f'surface_queue_items_total{{kind="{kind}",result="shown"}}'
    text = render_metrics()[0].decode("utf-8")
    for line in text.splitlines():
        if line.startswith(prefix + " "):
            return float(line.split(" ", 1)[1])
    return 0.0


async def test_queues_return_questions_approvals_and_counts(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Очередь workspace: вопросы, подтверждения и счётчики одним ответом (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    question_id = await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Какой вариант выбрать?",
    )
    acceptance_id = await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
    )

    response = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/queues")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body["questions"]] == [str(question_id)]
    assert [item["id"] for item in body["approvals"]] == [str(acceptance_id)]
    assert body["counts"] == {
        "questions": 1,
        "approvals": 1,
        "approvals_by_kind": {APPROVAL_KIND_TASK_ACCEPTANCE: 1},
    }
    question = body["questions"][0]
    assert question["question"] == "Какой вариант выбрать?"
    assert question["task_id"] == str(task.id)
    assert question["project_id"] == str(project_id)
    assert question["expires_at"]
    approval = body["approvals"][0]
    assert approval["kind"] == APPROVAL_KIND_TASK_ACCEPTANCE
    assert approval["summary"] == "Результат готов к проверке"
    assert approval["project_id"] == str(project_id)
    assert approval["expires_at"]


async def test_queues_count_shown_items_in_metric(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Показанные записи очереди считаются метрикой `surface_queue_items_total` (D15)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Какой вариант выбрать?",
    )
    await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
    )
    questions_before = _shown_items("question")
    approvals_before = _shown_items("approval")

    response = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/queues")

    assert response.status_code == 200, response.text
    assert _shown_items("question") == questions_before + 1
    assert _shown_items("approval") == approvals_before + 1


async def test_queues_filter_by_project_and_kind(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Фильтры по проекту и виду ограничивают обе очереди (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    other_project_id = await _create_project(team, name="Other")
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    other_task, other_step, other_session, other_turn = await _task_with_step(
        db_session, team=team, project_id=other_project_id
    )
    question_id = await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Вопрос основного проекта",
    )
    await _ask(
        db_session,
        team=team,
        task=other_task,
        step=other_step,
        session_id=other_session.id,
        turn_id=other_turn.id,
        text="Вопрос другого проекта",
    )
    acceptance_id = await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
    )
    tool_call_id = await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TOOL_CALL,
    )

    by_project = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        params={"project_id": str(project_id)},
    )
    assert by_project.status_code == 200, by_project.text
    body = by_project.json()
    assert [item["id"] for item in body["questions"]] == [str(question_id)]
    assert {item["id"] for item in body["approvals"]} == {str(acceptance_id), str(tool_call_id)}
    assert body["counts"]["questions"] == len(body["questions"])

    by_kind = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        params={"kind": APPROVAL_KIND_TOOL_CALL},
    )
    assert by_kind.status_code == 200, by_kind.text
    body = by_kind.json()
    assert [item["id"] for item in body["approvals"]] == [str(tool_call_id)]
    assert body["counts"]["approvals"] == 1
    assert body["counts"]["approvals_by_kind"] == {APPROVAL_KIND_TOOL_CALL: 1}


async def test_queues_limit_bounds_lists(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Лимит очереди ограничивает списки и счётчики (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Вопрос роли",
    )

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        params={"limit": 1},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["questions"]) == 1
    assert body["counts"]["questions"] == len(body["questions"])


async def test_queues_are_available_to_every_workspace_role(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Очередь читают все роли workspace: права `question.read` и `approval.read` (D14)."""

    team = await create_team(client_factory, roles=("admin", "member", "viewer"))
    project_id = await _create_project(team)
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Вопрос роли",
    )

    for role in ("owner", "admin", "member", "viewer"):
        client = team.owner.client if role == "owner" else team.by_role(role).client
        response = await client.get(f"/api/workspaces/{team.workspace_id}/queues")
        assert response.status_code == 200, f"{role}: {response.text}"
        assert response.json()["counts"]["questions"] == 1


async def test_queues_of_foreign_workspace_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Чужой workspace не раскрывается: 404 без раскрытия существования (D14)."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    workspace = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert workspace.status_code == 201, workspace.text
    foreign_workspace_id = str(workspace.json()["id"])

    response = await member.client.get(f"/api/workspaces/{foreign_workspace_id}/queues")

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"


async def test_queues_without_scope_is_denied(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без областей очередей отклоняется: 403 и событие отказа (D14)."""

    team = await create_team(client_factory, roles=())
    token = await _issue_token(team, scopes=["workspaces:read"])

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        headers=_bearer(token),
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied
    assert denied[-1].payload["action"] == "question.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_queues_without_approval_scope_is_denied(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Токен без области подтверждений не читает очередь: 403 и событие отказа (D14)."""

    team = await create_team(client_factory, roles=())
    token = await _issue_token(team, scopes=["questions:read"])

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        headers=_bearer(token),
    )

    assert response.status_code == 403, response.text
    denied = await read_events(db_session, event_type=ACCESS_DENIED)
    assert denied[-1].payload["action"] == "approval.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_queues_reject_unknown_kind(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Недопустимый вид подтверждения — 400, очередь не читается (D7)."""

    team = await create_team(client_factory, roles=())

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues",
        params={"kind": "unknown"},
    )

    assert response.status_code == 400, response.text


async def test_answered_question_leaves_queue(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Ответ человека убирает вопрос из очереди: действие доходит до движка (D7, D8)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task, step, agent_session, turn = await _task_with_step(
        db_session, team=team, project_id=project_id
    )
    question_id = await _ask(
        db_session,
        team=team,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Какой вариант выбрать?",
    )

    answered = await team.owner.client.post(
        f"/api/questions/{question_id}/answer",
        json={"answer": "Выбираю первый вариант"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert answered.status_code == 200, answered.text

    response = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/queues")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["questions"] == []
    assert body["counts"]["questions"] == 0
