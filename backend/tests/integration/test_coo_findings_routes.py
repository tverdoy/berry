"""Integration-тесты маршрута находок COO: права ролей, фильтры, 404 и область токена (D15).

Проверяется, что находки читает любая роль проекта, фильтры по виду, серьёзности и статусу
работают, чужой проект не раскрывается, а токену нужна область `coo:read`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.coo.contracts import (
    CONSISTENCY_CURRENT,
    FINDING_KIND_STUCK,
    FINDING_OPEN,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    SUBJECT_TASK,
)
from app.coo.detection import DetectedFinding
from app.coo.findings import record_finding
from app.coo.models import CooAnalysis
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

FINDINGS_URL = "/api/projects/{project_id}/coo/findings"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
TASK_TITLE = "Название задачи не попадает в ответ"


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _analysis(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: str
) -> CooAnalysis:
    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=uuid.UUID(project_id),
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        status="succeeded",
        findings_count=0,
        consistency=CONSISTENCY_CURRENT,
        trigger="manual",
        started_at=NOW,
        finished_at=NOW,
    )
    db_session.add(analysis)
    await db_session.flush()
    return analysis


def _detection(task_id: str, *, severity: str) -> DetectedFinding:
    return DetectedFinding(
        kind=FINDING_KIND_STUCK,
        severity=severity,
        subject_type=SUBJECT_TASK,
        subject_id=task_id,
        observed_value=10800.0,
        threshold=3600.0,
        evidence={"status": "in_progress", "idle_seconds": 10800.0},
    )


async def _seed_findings(db_session: AsyncSession, *, team: Team, project_id: str) -> list[str]:
    """Кладёт две находки проекта: обычную и критическую."""

    analysis = await _analysis(db_session, workspace_id=team.workspace_id, project_id=project_id)
    first_id = str(uuid.uuid4())
    second_id = str(uuid.uuid4())
    for subject_id, severity in ((first_id, SEVERITY_WARNING), (second_id, SEVERITY_CRITICAL)):
        await record_finding(
            db_session,
            workspace_id=team.workspace_id,
            project_id=uuid.UUID(project_id),
            analysis_id=analysis.id,
            detection=_detection(subject_id, severity=severity),
        )
    await db_session.commit()
    return [first_id, second_id]


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def test_every_role_reads_findings(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
) -> None:
    team = await create_team(client_factory, roles=("admin", "member", "viewer"))
    project_id = await _create_project(team)
    await _seed_findings(db_session, team=team, project_id=project_id)

    readers = [team.owner, *(team.by_role(role) for role in ("admin", "member", "viewer"))]
    for reader in readers:
        response = await reader.client.get(FINDINGS_URL.format(project_id=project_id))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["project_id"] == project_id
        assert len(body["findings"]) == 2


async def test_filters_by_kind_severity_and_status(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    subject_ids = await _seed_findings(db_session, team=team, project_id=project_id)

    by_kind = await team.owner.client.get(
        FINDINGS_URL.format(project_id=project_id), params={"kind": FINDING_KIND_STUCK}
    )
    by_severity = await team.owner.client.get(
        FINDINGS_URL.format(project_id=project_id), params={"severity": SEVERITY_CRITICAL}
    )
    by_status = await team.owner.client.get(
        FINDINGS_URL.format(project_id=project_id), params={"status": FINDING_OPEN}
    )

    assert by_kind.status_code == 200, by_kind.text
    assert len(by_kind.json()["findings"]) == 2
    assert by_severity.status_code == 200, by_severity.text
    critical = by_severity.json()["findings"]
    assert len(critical) == 1
    assert critical[0]["severity"] == SEVERITY_CRITICAL
    assert critical[0]["subject_id"] in subject_ids
    assert by_status.status_code == 200, by_status.text
    assert len(by_status.json()["findings"]) == 2


async def test_unknown_filter_value_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.get(
        FINDINGS_URL.format(project_id=project_id), params={"kind": "latency"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"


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
        FINDINGS_URL.format(project_id=foreign_project.json()["id"])
    )

    assert response.status_code == 404


async def test_token_scope_is_required(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _seed_findings(db_session, team=team, project_id=project_id)
    allowed = await _issue_token(team, scopes=["coo:read"], name="allowed")
    denied_token = await _issue_token(team, scopes=["workspaces:read"], name="denied")
    api = await client_factory()

    ok = await api.get(
        FINDINGS_URL.format(project_id=project_id),
        headers={"Authorization": f"Bearer {allowed}"},
    )
    refused = await api.get(
        FINDINGS_URL.format(project_id=project_id),
        headers={"Authorization": f"Bearer {denied_token}"},
    )

    assert ok.status_code == 200, ok.text
    assert refused.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "coo.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_response_keeps_no_private_text(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    await _seed_findings(db_session, team=team, project_id=project_id)

    response = await team.owner.client.get(FINDINGS_URL.format(project_id=project_id))

    assert response.status_code == 200, response.text
    assert TASK_TITLE not in response.text


async def test_restricted_project_is_not_disclosed(
    client_factory: ClientFactory, db_session: AsyncSession, request_context: None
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
    await _seed_findings(db_session, team=team, project_id=project_id)

    hidden = await team.by_role("member").client.get(FINDINGS_URL.format(project_id=project_id))
    allowed = await team.owner.client.get(FINDINGS_URL.format(project_id=project_id))

    assert hidden.status_code == 404
    assert allowed.status_code == 200, allowed.text
