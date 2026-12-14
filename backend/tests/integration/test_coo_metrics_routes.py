"""Integration-тесты маршрута метрик COO: права ролей, 404, области токена и свежесть (D15)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.coo.contracts import OBS_KIND_NODE
from app.coo.models import CooObservation
from app.coo.projection import (
    DURATION_BOUNDS,
    bucket_start,
    coo_metrics_projection,
    empty_histogram,
    observe,
)
from app.events.projections import catch_up
from app.events.publisher import publish
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

METRICS_URL = "/api/projects/{project_id}/coo/metrics"


def _histogram(values: list[float]) -> dict[str, Any]:
    histogram = empty_histogram(DURATION_BOUNDS)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _seed_closed_bucket(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: str
) -> None:
    moment = bucket_start(datetime.now(UTC)) - timedelta(days=1) + timedelta(hours=12)
    for seq, duration_ms in enumerate((10_000, 20_000, 30_000), start=1):
        db_session.add(
            CooObservation(
                workspace_id=workspace_id,
                project_id=uuid.UUID(project_id),
                event_seq=20_000 + seq,
                occurred_at=moment,
                kind=OBS_KIND_NODE,
                node_type="agent",
                outcome="success",
                active_duration_ms=duration_ms,
                wall_duration_ms=duration_ms,
            )
        )
    await catch_up(db_session, coo_metrics_projection)
    await db_session.commit()


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def test_every_role_reads_metrics(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("admin", "member", "viewer"))
    project_id = await _create_project(team)
    await _seed_closed_bucket(db_session, workspace_id=team.workspace_id, project_id=project_id)

    readers = [team.owner, *(team.by_role(role) for role in ("admin", "member", "viewer"))]
    for reader in readers:
        response = await reader.client.get(METRICS_URL.format(project_id=project_id))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["project_id"] == project_id
        assert body["consistency"] == "current"
        assert body["lag_events"] == 0
        # Проекция догнала журнал: позиция проекции не нулевая, отставания нет.
        assert body["base_seq"] >= 1
        cycle_series = [item for item in body["series"] if item["metric_key"] == "cycle_time"]
        assert len(cycle_series) == 1
        series = cycle_series[0]
        assert series["metric_key"] == "cycle_time"
        assert series["dimension"] == "agent"
        assert series["count"] == 3
        assert series["sum_value"] == pytest.approx(60.0)
        assert series["p50"] == pytest.approx(20.0)
        assert series["p90"] == pytest.approx(28.0)


async def test_metrics_mark_eventual_when_projection_lags(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _seed_closed_bucket(db_session, workspace_id=team.workspace_id, project_id=project_id)
    await publish(
        db_session,
        event_type="workflow.attempt_finished",
        payload={
            "entity_type": "node_attempt",
            "entity_id": str(uuid.uuid4()),
            "workspace_id": str(team.workspace_id),
            "project_id": project_id,
            "task_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()),
            "node_key": "developer",
            "node_type": "agent",
            "attempt_number": 1,
            "status": "succeeded",
            "outcome": "success",
            "error_code": None,
            "duration_ms": 10000,
            "payload_size": 0,
        },
        idempotency_key=f"attempt:{project_id}:late",
        workspace_id=team.workspace_id,
    )
    await db_session.commit()

    response = await team.owner.client.get(METRICS_URL.format(project_id=project_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["consistency"] == "eventual"
    assert body["lag_events"] >= 1


async def test_foreign_project_is_not_disclosed(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("member",))
    foreign_workspace = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert foreign_workspace.status_code == 201, foreign_workspace.text
    foreign_project = await team.owner.client.post(
        f"/api/workspaces/{foreign_workspace.json()['id']}/projects",
        json={"name": "Foreign"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert foreign_project.status_code == 201, foreign_project.text

    response = await team.by_role("member").client.get(
        METRICS_URL.format(project_id=foreign_project.json()["id"])
    )

    assert response.status_code == 404


async def test_token_scope_is_required(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _seed_closed_bucket(db_session, workspace_id=team.workspace_id, project_id=project_id)
    allowed = await _issue_token(team, scopes=["coo:read"], name="allowed")
    denied_token = await _issue_token(team, scopes=["workspaces:read"], name="denied")
    api = await client_factory()

    ok = await api.get(
        METRICS_URL.format(project_id=project_id),
        headers={"Authorization": f"Bearer {allowed}"},
    )
    refused = await api.get(
        METRICS_URL.format(project_id=project_id),
        headers={"Authorization": f"Bearer {denied_token}"},
    )

    assert ok.status_code == 200, ok.text
    assert refused.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "coo.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_unknown_metric_key_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(
        METRICS_URL.format(project_id=project_id), params={"metric_key": "latency"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"


async def test_restricted_project_is_not_disclosed(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Закрытый проект без явного доступа не раскрывается: участнику 404 (D15)."""

    team = await create_team(client_factory, roles=("member",))
    created = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Restricted", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text
    project_id = str(created.json()["id"])
    await _seed_closed_bucket(db_session, workspace_id=team.workspace_id, project_id=project_id)

    hidden = await team.by_role("member").client.get(METRICS_URL.format(project_id=project_id))
    allowed = await team.owner.client.get(METRICS_URL.format(project_id=project_id))

    assert hidden.status_code == 404
    assert allowed.status_code == 200, allowed.text
