"""Integration-тесты API сессий агентов: права ролей, изоляция и конфликты состояния."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from app.agent.models import AgentUsage
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Member, Team, create_team, csrf_headers, read_events

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"


async def _create_project(team: Team) -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _assign_model(team: Team, *, model_id: str = "gpt-4o-mini") -> None:
    provider = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert provider.status_code == 201, provider.text
    model = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider.json()['id']}/models",
        json={
            "model_id": model_id,
            "display_name": model_id,
            "context_window": 128000,
            "max_output_tokens": 4096,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert model.status_code == 201, model.text
    assignment = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model.json()["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert assignment.status_code == 200, assignment.text


def _sessions_url(team: Team, project_id: str) -> str:
    return f"/api/workspaces/{team.workspace_id}/projects/{project_id}/agent-sessions"


async def _create_session(member: Member, team: Team, project_id: str) -> dict[str, Any]:
    response = await member.client.post(
        _sessions_url(team, project_id),
        json={"title": "Обсуждение релиза"},
        headers=csrf_headers(member.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _send(member: Member, team: Team, project_id: str, session_id: str, **body: Any) -> Any:
    return await member.client.post(
        f"{_sessions_url(team, project_id)}/{session_id}/messages",
        json={"content": "Привет", **body},
        headers=csrf_headers(member.csrf),
    )


async def test_member_creates_session_and_sends_a_message(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)

    agent_session = await _create_session(member, team, project_id)
    assert agent_session["title"] == "Обсуждение релиза"
    assert agent_session["status"] == "active"

    listed = await member.client.get(_sessions_url(team, project_id))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [agent_session["id"]]

    sent = await _send(member, team, project_id, agent_session["id"], client_message_id="client-1")
    assert sent.status_code == 201, sent.text
    body = sent.json()
    assert body["created"] is True
    assert body["message"]["role"] == "user"
    assert body["message"]["content"] == "Привет"
    assert body["message"]["seq"] == 1
    assert body["turn"]["status"] == "queued"

    detail = await member.client.get(f"{_sessions_url(team, project_id)}/{agent_session['id']}")
    assert detail.status_code == 200
    assert detail.json()["active_turn"]["id"] == body["turn"]["id"]

    history = await member.client.get(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/messages"
    )
    assert history.status_code == 200
    page = history.json()
    assert [item["seq"] for item in page["messages"]] == [1]
    assert page["has_more"] is False

    created = await read_events(db_session, event_type="agent.session_created")
    assert len(created) == 1
    assert "Обсуждение релиза" not in str(created[0].payload)
    added = await read_events(db_session, event_type="agent.message_added")
    assert len(added) == 1
    assert added[0].payload["content_length"] == len("Привет")
    assert "Привет" not in str(added[0].payload)


async def test_viewer_reads_session_but_cannot_write(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member", "viewer"))
    member = team.by_role("member")
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)
    await _assign_model(team)
    agent_session = await _create_session(member, team, project_id)
    sent = await _send(member, team, project_id, agent_session["id"])
    turn_id = sent.json()["turn"]["id"]

    read = await viewer.client.get(f"{_sessions_url(team, project_id)}/{agent_session['id']}")
    assert read.status_code == 200
    history = await viewer.client.get(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/messages"
    )
    assert history.status_code == 200

    forbidden = await _send(viewer, team, project_id, agent_session["id"])
    assert forbidden.status_code == 403
    cancel = await viewer.client.post(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/turns/{turn_id}/cancel",
        headers=csrf_headers(viewer.csrf),
    )
    assert cancel.status_code == 403
    created = await viewer.client.post(
        _sessions_url(team, project_id),
        json={"title": "Чужая"},
        headers=csrf_headers(viewer.csrf),
    )
    assert created.status_code == 403

    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "agent_session.write"


async def test_session_of_another_workspace_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    agent_session = await _create_session(member, team, project_id)

    # Второй workspace принадлежит владельцу; участник первого в нём не состоит.
    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201, other.text
    foreign_workspace = other.json()["id"]
    foreign_project = await team.owner.client.post(
        f"/api/workspaces/{foreign_workspace}/projects",
        json={"name": "Foreign", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert foreign_project.status_code == 201, foreign_project.text
    foreign_session = await team.owner.client.post(
        f"/api/workspaces/{foreign_workspace}/projects/{foreign_project.json()['id']}"
        "/agent-sessions",
        json={},
        headers=csrf_headers(team.owner.csrf),
    )
    assert foreign_session.status_code == 201, foreign_session.text

    response = await member.client.get(
        f"/api/workspaces/{foreign_workspace}/projects/{foreign_project.json()['id']}"
        f"/agent-sessions/{foreign_session.json()['id']}"
    )

    assert response.status_code == 404
    # Сессия первого workspace остаётся доступной его участнику.
    own = await member.client.get(f"{_sessions_url(team, project_id)}/{agent_session['id']}")
    assert own.status_code == 200


async def test_second_message_while_turn_is_active_returns_409(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)
    agent_session = await _create_session(member, team, project_id)
    first = await _send(member, team, project_id, agent_session["id"], client_message_id="client-1")
    assert first.status_code == 201

    second = await _send(
        member, team, project_id, agent_session["id"], client_message_id="client-2"
    )

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "turn_active"
    history = await member.client.get(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/messages"
    )
    assert [item["seq"] for item in history.json()["messages"]] == [1]


async def test_repeated_send_returns_the_same_message_and_turn(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)
    agent_session = await _create_session(member, team, project_id)
    first = await _send(member, team, project_id, agent_session["id"], client_message_id="client-1")

    second = await _send(
        member, team, project_id, agent_session["id"], client_message_id="client-1"
    )

    assert second.status_code == 201
    assert second.json()["created"] is False
    assert second.json()["message"]["id"] == first.json()["message"]["id"]
    assert second.json()["turn"]["id"] == first.json()["turn"]["id"]


async def test_send_without_assigned_model_returns_409(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    agent_session = await _create_session(member, team, project_id)

    response = await _send(member, team, project_id, agent_session["id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "model_not_configured"
    history = await member.client.get(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/messages"
    )
    assert history.json()["messages"] == []


async def test_archived_session_rejects_new_messages(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)
    agent_session = await _create_session(member, team, project_id)
    archive = await member.client.post(
        f"{_sessions_url(team, project_id)}/{agent_session['id']}/archive",
        headers=csrf_headers(member.csrf),
    )
    assert archive.status_code == 200
    assert archive.json()["status"] == "archived"

    response = await _send(member, team, project_id, agent_session["id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "session_archived"


async def test_cancel_of_active_turn_and_repeated_cancel(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)
    agent_session = await _create_session(member, team, project_id)
    sent = await _send(member, team, project_id, agent_session["id"])
    turn_id = sent.json()["turn"]["id"]
    cancel_url = f"{_sessions_url(team, project_id)}/{agent_session['id']}/turns/{turn_id}/cancel"

    cancelled = await member.client.post(cancel_url, headers=csrf_headers(member.csrf))
    again = await member.client.post(cancel_url, headers=csrf_headers(member.csrf))

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert again.status_code == 409
    assert len(await read_events(db_session, event_type="agent.turn_cancelled")) == 1


async def test_totals_and_page_validation(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    agent_session = await _create_session(member, team, project_id)
    base = f"{_sessions_url(team, project_id)}/{agent_session['id']}"

    totals = await member.client.get(f"{base}/totals")
    invalid = await member.client.get(f"{base}/messages", params={"limit": 0})

    assert totals.status_code == 200
    assert totals.json() == {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "costs": {},
    }
    assert invalid.status_code == 400


async def test_turn_of_another_session_is_not_found(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    await _assign_model(team)
    first = await _create_session(member, team, project_id)
    second = await _create_session(member, team, project_id)
    sent = await _send(member, team, project_id, first["id"])
    turn_id = sent.json()["turn"]["id"]

    response = await member.client.post(
        f"{_sessions_url(team, project_id)}/{second['id']}/turns/{turn_id}/cancel",
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 404


async def test_usage_of_session_is_readable_by_all_roles(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member", "viewer"))
    member = team.by_role("member")
    viewer = team.by_role("viewer")
    project_id = await _create_project(team)
    agent_session = await _create_session(member, team, project_id)
    db_session.add(
        AgentUsage(
            session_id=uuid.UUID(agent_session["id"]),
            turn_id=None,
            model_id=None,
            provider_type="openai_compatible",
            model_identifier="gpt-4o-mini",
            served_model_identifier="served-gpt-1",
            input_tokens=1000,
            output_tokens=200,
            cached_tokens=100,
            cost=Decimal("0.005730"),
            currency="USD",
            purpose="turn",
        )
    )
    await db_session.commit()

    base = f"{_sessions_url(team, project_id)}/{agent_session['id']}"
    response = await member.client.get(f"{base}/usage")
    viewer_response = await viewer.client.get(f"{base}/usage")

    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["model_identifier"] == "gpt-4o-mini"
    # Модель, которая ответила, отличается от настроенной: API отдаёт оба значения.
    assert rows[0]["served_model_identifier"] == "served-gpt-1"
    assert rows[0]["input_tokens"] == 1000
    assert rows[0]["output_tokens"] == 200
    assert rows[0]["cached_tokens"] == 100
    assert rows[0]["cost"] == "0.005730"
    assert rows[0]["currency"] == "USD"
    assert rows[0]["purpose"] == "turn"
    assert viewer_response.status_code == 200
