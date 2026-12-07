"""Границы видимости поверхностей: закрытый проект и чужие уведомления (D4, D14).

Ревью безопасности Phase 6 нашло три границы, которые маршруты не учитывали:
очередь workspace и общая очередь подтверждений показывали участнику закрытый
проект, а список событий и история сущности отдавали уведомление чужому
участнику. Проверки ниже фиксируют исправленное поведение: закрытый проект не
раскрывается участнику без доступа к нему, а уведомление видно только своему
получателю.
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
from app.events.publisher import publish
from app.office.contracts import APPROVAL_KIND_TASK_ACCEPTANCE, APPROVAL_PENDING, STEP_RUNNING
from app.office.events import NOTIFICATION_CREATED
from app.office.models import Approval, Task, TaskStep
from app.office.questions import create_question
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers

# Тексты закрытого проекта: участник без доступа к нему их не видит.
SECRET_QUESTION = "Секретный вопрос закрытого проекта 909090"
SECRET_SUMMARY = "Секретное описание подтверждения 707070"
# Срок ожидания подтверждения: решение принимается.
DEFAULT_EXPIRY = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


async def _restricted_project(team: Team) -> uuid.UUID:
    """Закрытый проект workspace: доступен только участникам проекта и менеджерам."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Restricted", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _restricted_queue(db_session: AsyncSession, *, team: Team, project_id: uuid.UUID) -> None:
    """Вопрос и подтверждение закрытого проекта: они стоят в очереди workspace."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача закрытого проекта",
        description="",
        status="in_progress",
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
    await create_question(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        question=SECRET_QUESTION,
    )
    db_session.add(
        Approval(
            session_id=agent_session.id,
            turn_id=turn.id,
            task_id=task.id,
            step_id=step.id,
            kind=APPROVAL_KIND_TASK_ACCEPTANCE,
            status=APPROVAL_PENDING,
            summary=SECRET_SUMMARY,
            requested_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + DEFAULT_EXPIRY,
        )
    )
    await db_session.commit()


async def _publish_notification(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, recipient_id: uuid.UUID
) -> str:
    """Публикует уведомление участнику: в журнале видно, кому оно адресовано."""

    entity_id = str(uuid.uuid4())
    await publish(
        db_session,
        event_type=NOTIFICATION_CREATED,
        payload={
            "entity_type": "notification",
            "entity_id": entity_id,
            "workspace_id": str(workspace_id),
            "user_id": str(recipient_id),
            "kind": "question_asked",
            "task_id": None,
            "question_id": None,
            "approval_id": None,
        },
        idempotency_key=f"notification:{entity_id}:created",
        workspace_id=workspace_id,
    )
    await db_session.commit()
    return entity_id


async def test_workspace_queues_hide_restricted_project(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Участник без доступа к закрытому проекту не видит его вопросы и подтверждения."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _restricted_project(team)
    await _restricted_queue(db_session, team=team, project_id=project_id)

    response = await member.client.get(f"/api/workspaces/{team.workspace_id}/queues")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["questions"] == []
    assert body["approvals"] == []
    assert body["counts"]["questions"] == 0
    assert body["counts"]["approvals"] == 0
    assert SECRET_QUESTION not in response.text
    assert SECRET_SUMMARY not in response.text

    owner_response = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/queues")
    assert owner_response.status_code == 200, owner_response.text
    owner_body = owner_response.json()
    assert len(owner_body["questions"]) == 1
    assert owner_body["questions"][0]["question"] == SECRET_QUESTION
    assert len(owner_body["approvals"]) == 1
    assert owner_body["approvals"][0]["summary"] == SECRET_SUMMARY


async def test_approval_queue_hides_restricted_project(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Общая очередь подтверждений не показывает подтверждения закрытого проекта."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _restricted_project(team)
    await _restricted_queue(db_session, team=team, project_id=project_id)

    response = await member.client.get("/api/approvals")
    assert response.status_code == 200, response.text
    assert response.json()["approvals"] == []
    assert SECRET_SUMMARY not in response.text

    owner_response = await team.owner.client.get("/api/approvals")
    assert owner_response.status_code == 200, owner_response.text
    owner_approvals = owner_response.json()["approvals"]
    assert len(owner_approvals) == 1
    assert owner_approvals[0]["summary"] == SECRET_SUMMARY


async def test_event_list_hides_notification_of_another_user(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Событие уведомления видно только получателю: чужой участник его не читает."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    member = team.by_role("member")
    viewer = team.by_role("viewer")
    entity_id = await _publish_notification(
        db_session, workspace_id=team.workspace_id, recipient_id=member.user_id
    )

    response = await viewer.client.get("/api/events", params={"type": NOTIFICATION_CREATED})
    assert response.status_code == 200, response.text
    assert response.json() == []
    assert entity_id not in response.text

    recipient_response = await member.client.get(
        "/api/events", params={"type": NOTIFICATION_CREATED}
    )
    assert recipient_response.status_code == 200, recipient_response.text
    events = recipient_response.json()
    assert len(events) == 1
    assert events[0]["payload"]["user_id"] == str(member.user_id)


async def test_entity_history_hides_notification_of_another_user(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """История уведомления доступна только получателю: чужой участник её не читает."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    member = team.by_role("member")
    viewer = team.by_role("viewer")
    entity_id = await _publish_notification(
        db_session, workspace_id=team.workspace_id, recipient_id=member.user_id
    )

    response = await viewer.client.get(f"/api/events/entities/notification/{entity_id}")
    assert response.status_code == 200, response.text
    assert response.json() == []

    recipient_response = await member.client.get(f"/api/events/entities/notification/{entity_id}")
    assert recipient_response.status_code == 200, recipient_response.text
    assert len(recipient_response.json()) == 1


async def test_restricted_project_filter_is_not_found(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Явный фильтр по закрытому проекту не раскрывает проект: ответ 404."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _restricted_project(team)
    await _restricted_queue(db_session, team=team, project_id=project_id)

    queues_response = await member.client.get(
        f"/api/workspaces/{team.workspace_id}/queues", params={"project_id": str(project_id)}
    )
    assert queues_response.status_code == 404, queues_response.text
    assert str(project_id) not in queues_response.text
    assert SECRET_QUESTION not in queues_response.text

    approvals_response = await member.client.get(
        "/api/approvals", params={"project_id": str(project_id)}
    )
    assert approvals_response.status_code == 404, approvals_response.text
    assert str(project_id) not in approvals_response.text
    assert SECRET_SUMMARY not in approvals_response.text


async def test_event_list_filters_recipient_before_limit(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Получатель отбирается до ограничения выборки: страница не теряет своё событие."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    member = team.by_role("member")
    viewer = team.by_role("viewer")
    await _publish_notification(
        db_session, workspace_id=team.workspace_id, recipient_id=viewer.user_id
    )
    await _publish_notification(
        db_session, workspace_id=team.workspace_id, recipient_id=member.user_id
    )

    response = await member.client.get(
        "/api/events", params={"type": NOTIFICATION_CREATED, "limit": 1}
    )
    assert response.status_code == 200, response.text
    events = response.json()
    assert len(events) == 1
    assert events[0]["payload"]["user_id"] == str(member.user_id)
