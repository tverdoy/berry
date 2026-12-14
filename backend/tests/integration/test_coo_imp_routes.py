"""Integration-тесты триажа IMP: решение, превращение в задачу и чтение карточек (D8, D9, D15)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.coo.contracts import IMP_ACCEPTED, IMP_CONVERTED, IMP_PROPOSED, IMP_REJECTED
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.core.config import get_settings
from app.identity.models import ProjectMember
from app.office.models import Task
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

IMPROVEMENTS_URL = "/api/improvements"


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_task(team: Team, *, project_id: str, title: str = "Исходная задача") -> str:
    response = await team.owner.client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": title, "description": ""},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _issue_token(team: Team, *, scopes: list[str], name: str = "cli") -> str:
    response = await team.owner.client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def _seed_analysis(db_session: AsyncSession, *, team: Team, project_id: str) -> CooAnalysis:
    now = datetime.now(UTC)
    analysis = CooAnalysis(
        workspace_id=team.workspace_id,
        project_id=uuid.UUID(project_id),
        window_start=now - timedelta(days=2),
        window_end=now - timedelta(days=1),
        status="succeeded",
        findings_count=1,
        consistency="current",
        base_seq=1,
        trigger="manual",
    )
    db_session.add(analysis)
    await db_session.flush()
    return analysis


async def _seed_finding(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: str,
    analysis: CooAnalysis,
    subject_id: str,
) -> CooFinding:
    finding = CooFinding(
        workspace_id=team.workspace_id,
        project_id=uuid.UUID(project_id),
        analysis_id=analysis.id,
        kind="cycle_time_outlier",
        severity="warning",
        status="open",
        subject_type="task",
        subject_id=subject_id,
        metric_key="cycle_time",
        observed_value=120.0,
        baseline_value=30.0,
        threshold=60.0,
        evidence={"finding_id": subject_id, "threshold": 60.0},
        tentative=False,
    )
    db_session.add(finding)
    await db_session.flush()
    return finding


def _evidence(*, analysis: CooAnalysis | None, findings: list[CooFinding]) -> dict[str, Any]:
    window: dict[str, Any] | None = None
    if analysis is not None:
        window = {
            "start": analysis.window_start.isoformat(),
            "end": analysis.window_end.isoformat(),
        }
    return {
        "analysis_id": str(analysis.id) if analysis is not None else None,
        "window": window,
        "base_seq": analysis.base_seq if analysis is not None else None,
        "consistency": analysis.consistency if analysis is not None else None,
        "findings_count": len(findings),
        "severity": "warning",
        "findings": [
            {
                "finding_id": str(item.id),
                "kind": item.kind,
                "severity": item.severity,
                "subject_type": item.subject_type,
                "subject_id": item.subject_id,
                "metric_key": item.metric_key,
                "observed_value": item.observed_value,
                "baseline_value": item.baseline_value,
                "threshold": item.threshold,
                "tentative": item.tentative,
            }
            for item in findings
        ],
        "metrics": [],
    }


async def _seed_improvement(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: str,
    title: str,
    status: str = IMP_PROPOSED,
    findings: list[CooFinding] | None = None,
    analysis: CooAnalysis | None = None,
    created_at: datetime | None = None,
    task_id: uuid.UUID | None = None,
    result_task_id: uuid.UUID | None = None,
) -> Improvement:
    items = findings or []
    improvement = Improvement(
        workspace_id=team.workspace_id,
        project_id=uuid.UUID(project_id),
        title=title,
        summary="Сводка предложения",
        problem="Описание проблемы",
        status=status,
        severity="warning",
        finding_ids=[str(item.id) for item in items],
        evidence=_evidence(analysis=analysis, findings=items),
        task_id=task_id,
        result_task_id=result_task_id,
    )
    if created_at is not None:
        improvement.created_at = created_at
    db_session.add(improvement)
    await db_session.flush()
    return improvement


async def _seed_proposed(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: str,
    title: str = "Сократить ожидание человека",
    with_finding: bool = True,
) -> tuple[Improvement, CooFinding | None]:
    analysis = await _seed_analysis(db_session, team=team, project_id=project_id)
    finding: CooFinding | None = None
    findings: list[CooFinding] = []
    if with_finding:
        finding = await _seed_finding(
            db_session,
            team=team,
            project_id=project_id,
            analysis=analysis,
            subject_id=str(uuid.uuid4()),
        )
        findings = [finding]
    improvement = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title=title,
        findings=findings,
        analysis=analysis,
    )
    await db_session.commit()
    return improvement, finding


async def test_owner_accepts_improvement_and_audit_event_is_published(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
    improvement, finding = await _seed_proposed(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted", "comment": "Берём в работу"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == IMP_ACCEPTED
    assert body["decided_by"] == str(team.owner.user_id)
    assert body["decision_comment"] == "Берём в работу"
    assert body["decided_at"] is not None
    assert finding is not None
    assert [item["id"] for item in body["findings"]] == [str(finding.id)]

    events = await read_events(db_session, event_type="imp.decided")
    assert len(events) == 1
    assert events[0].retention_class == "audit"
    payload = events[0].payload
    assert payload["decision"] == "accepted"
    assert payload["status"] == IMP_ACCEPTED
    assert payload["decided_by"] == str(team.owner.user_id)
    assert payload["comment_length"] == len("Берём в работу")
    # Комментарий решения и тексты предложения в журнал не попадают (D16).
    assert "Берём в работу" not in str(payload)
    assert "Сводка предложения" not in str(payload)


async def test_rejection_without_comment_keeps_comment_out_of_event(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement, _ = await _seed_proposed(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "rejected"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == IMP_REJECTED
    assert response.json()["decision_comment"] is None
    events = await read_events(db_session, event_type="imp.decided")
    assert events[-1].payload["decision"] == "rejected"
    assert events[-1].payload["comment_length"] == 0


async def test_unknown_decision_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement, _ = await _seed_proposed(db_session, team=team, project_id=project_id)

    response = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "maybe"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"


async def test_second_decision_is_conflict(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement, _ = await _seed_proposed(db_session, team=team, project_id=project_id)
    first = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert first.status_code == 200, first.text

    second = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "rejected"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "imp_already_decided"
    # Первое решение остаётся в журнале, второе событие не публикуется.
    events = await read_events(db_session, event_type="imp.decided")
    assert len(events) == 1
    assert events[0].payload["decision"] == "accepted"


async def test_decision_requires_triage_right(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member", "viewer"))
    project_id = await _create_project(team)
    improvement, _ = await _seed_proposed(db_session, team=team, project_id=project_id)

    viewer = await team.by_role("viewer").client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted"},
        headers=csrf_headers(team.by_role("viewer").csrf),
    )
    member = await team.by_role("member").client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted"},
        headers=csrf_headers(team.by_role("member").csrf),
    )

    assert viewer.status_code == 403
    assert member.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "imp.triage"


async def test_foreign_workspace_is_not_disclosed(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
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
    improvement = Improvement(
        workspace_id=uuid.UUID(foreign_workspace.json()["id"]),
        project_id=uuid.UUID(foreign_project.json()["id"]),
        title="Чужое предложение",
        summary="Сводка предложения",
        problem="Описание проблемы",
        status=IMP_PROPOSED,
        severity="warning",
        finding_ids=[],
        evidence={"findings_count": 0, "severity": "warning", "findings": [], "metrics": []},
    )
    db_session.add(improvement)
    await db_session.commit()

    member = team.by_role("member")
    card = await member.client.get(f"{IMPROVEMENTS_URL}/{improvement.id}")
    decision = await member.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted"},
        headers=csrf_headers(member.csrf),
    )

    assert card.status_code == 404
    assert decision.status_code == 404


async def test_expired_triage_window_does_not_auto_reject(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    timeout = get_settings().coo_imp_triage_timeout_seconds
    improvement = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Старое предложение",
        created_at=datetime.now(UTC) - timedelta(seconds=timeout + 3600),
    )
    await db_session.commit()

    card = await team.owner.client.get(f"{IMPROVEMENTS_URL}/{improvement.id}")
    decision = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/decision",
        json={"decision": "accepted"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert card.status_code == 200, card.text
    assert card.json()["status"] == IMP_PROPOSED
    assert decision.status_code == 200, decision.text
    assert decision.json()["status"] == IMP_ACCEPTED


async def test_convert_creates_board_task_and_links_both_sides(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Принятое предложение",
        status=IMP_ACCEPTED,
    )
    await db_session.commit()

    response = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/convert",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == IMP_CONVERTED
    task_id = body["result_task_id"]
    assert task_id

    board = await team.owner.client.get(f"/api/projects/{project_id}/tasks")
    assert board.status_code == 200, board.text
    assert any(item["id"] == task_id for item in board.json())

    task_imp_id = (
        await db_session.execute(select(Task.imp_id).where(Task.id == uuid.UUID(task_id)))
    ).scalar_one()
    result_task_id, imp_status = (
        await db_session.execute(
            select(Improvement.result_task_id, Improvement.status).where(
                Improvement.id == improvement.id
            )
        )
    ).one()
    assert task_imp_id == improvement.id
    assert result_task_id == uuid.UUID(task_id)
    assert imp_status == IMP_CONVERTED

    events = await read_events(db_session, types=["imp.converted", "task.created"])
    assert {event.type for event in events} == {"imp.converted", "task.created"}
    converted = next(event for event in events if event.type == "imp.converted")
    assert converted.retention_class == "audit"
    assert converted.payload["result_task_id"] == task_id
    assert "Сводка предложения" not in str(converted.payload)


async def test_convert_requires_accepted_improvement(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    proposed = await _seed_improvement(
        db_session, team=team, project_id=project_id, title="Предложенное"
    )
    converted = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Уже конвертированное",
        status=IMP_CONVERTED,
    )
    await db_session.commit()

    first = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{proposed.id}/convert",
        headers=csrf_headers(team.owner.csrf),
    )
    second = await team.owner.client.post(
        f"{IMPROVEMENTS_URL}/{converted.id}/convert",
        headers=csrf_headers(team.owner.csrf),
    )

    assert first.status_code == 409
    assert first.json()["error"]["code"] == "imp_not_accepted"
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "imp_already_converted"


async def test_convert_requires_task_create_scope(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Принятое предложение",
        status=IMP_ACCEPTED,
    )
    await db_session.commit()
    triage_only = await _issue_token(team, scopes=["imp:write"], name="triage")
    api = await client_factory()

    response = await api.post(
        f"{IMPROVEMENTS_URL}/{improvement.id}/convert",
        headers={"Authorization": f"Bearer {triage_only}"},
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "task.create"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_list_filters_by_status_and_project_and_orders_newest_first(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team, name="Product")
    other_project_id = await _create_project(team, name="Other")
    now = datetime.now(UTC)
    oldest = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Старое",
        created_at=now - timedelta(hours=3),
    )
    middle = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Среднее",
        status=IMP_ACCEPTED,
        created_at=now - timedelta(hours=2),
    )
    newest = await _seed_improvement(
        db_session,
        team=team,
        project_id=other_project_id,
        title="Новое",
        created_at=now - timedelta(hours=1),
    )
    await db_session.commit()

    everything = await team.owner.client.get(IMPROVEMENTS_URL)
    by_status = await team.owner.client.get(IMPROVEMENTS_URL, params={"status": IMP_ACCEPTED})
    by_project = await team.owner.client.get(
        IMPROVEMENTS_URL, params={"project_id": other_project_id}
    )
    unknown_status = await team.owner.client.get(IMPROVEMENTS_URL, params={"status": "unknown"})

    assert everything.status_code == 200, everything.text
    assert [item["id"] for item in everything.json()] == [
        str(newest.id),
        str(middle.id),
        str(oldest.id),
    ]
    assert [item["id"] for item in by_status.json()] == [str(middle.id)]
    assert [item["id"] for item in by_project.json()] == [str(newest.id)]
    assert unknown_status.status_code == 400


async def test_card_contains_evidence_and_findings(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement, finding = await _seed_proposed(db_session, team=team, project_id=project_id)

    response = await team.owner.client.get(f"{IMPROVEMENTS_URL}/{improvement.id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == improvement.title
    assert body["problem"] == "Описание проблемы"
    assert body["evidence"]["findings_count"] == 1
    assert body["evidence"]["consistency"] == "current"
    assert finding is not None
    assert len(body["findings"]) == 1
    brief = body["findings"][0]
    assert brief["id"] == str(finding.id)
    assert brief["kind"] == "cycle_time_outlier"
    assert brief["observed_value"] == 120.0
    assert brief["baseline_value"] == 30.0
    assert brief["threshold"] == 60.0
    assert brief["tentative"] is False


async def test_task_improvements_include_source_and_result(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)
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
    task_id = await _create_task(team, project_id=project_id)
    foreign_task_id = await _create_task(
        team, project_id=str(foreign_project.json()["id"]), title="Чужая"
    )
    source = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Исходное предложение",
        task_id=uuid.UUID(task_id),
    )
    created = await _seed_improvement(
        db_session,
        team=team,
        project_id=project_id,
        title="Созданное предложение",
        status=IMP_CONVERTED,
        result_task_id=uuid.UUID(task_id),
    )
    await db_session.commit()

    response = await team.owner.client.get(f"/api/tasks/{task_id}/improvements")
    foreign = await team.by_role("member").client.get(f"/api/tasks/{foreign_task_id}/improvements")

    assert response.status_code == 200, response.text
    assert {item["id"] for item in response.json()} == {str(source.id), str(created.id)}
    assert foreign.status_code == 404


async def test_token_scope_is_required_for_read(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    improvement, _ = await _seed_proposed(db_session, team=team, project_id=project_id)
    allowed = await _issue_token(team, scopes=["imp:read"], name="allowed")
    refused_token = await _issue_token(team, scopes=["workspaces:read"], name="denied")
    api = await client_factory()

    ok = await api.get(
        f"{IMPROVEMENTS_URL}/{improvement.id}",
        headers={"Authorization": f"Bearer {allowed}"},
    )
    refused = await api.get(
        f"{IMPROVEMENTS_URL}/{improvement.id}",
        headers={"Authorization": f"Bearer {refused_token}"},
    )

    assert ok.status_code == 200, ok.text
    assert refused.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "imp.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_list_hides_improvements_of_restricted_project(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Предложения закрытого проекта в общий список участника не попадают (D15)."""

    team = await create_team(client_factory, roles=("member",))
    open_project_id = await _create_project(team, name="Open")
    created = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Restricted", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text
    restricted_project_id = str(created.json()["id"])
    open_improvement, _ = await _seed_proposed(
        db_session, team=team, project_id=open_project_id, title="Открытое предложение"
    )
    restricted_improvement, _ = await _seed_proposed(
        db_session, team=team, project_id=restricted_project_id, title="Закрытое предложение"
    )

    listed = await team.by_role("member").client.get(IMPROVEMENTS_URL)
    owner_listed = await team.owner.client.get(IMPROVEMENTS_URL)

    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()] == [str(open_improvement.id)]
    assert all(item["id"] != str(restricted_improvement.id) for item in listed.json())
    # Владелец закрытый проект видит: его предложения в список попадают.
    assert owner_listed.status_code == 200, owner_listed.text
    assert {item["id"] for item in owner_listed.json()} == {
        str(open_improvement.id),
        str(restricted_improvement.id),
    }


async def test_explicit_grant_opens_restricted_project_improvements(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """Явный доступ участника к закрытому проекту открывает его предложения (D15)."""

    team = await create_team(client_factory, roles=("member",))
    created = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Restricted", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text
    project_id = str(created.json()["id"])
    improvement, _ = await _seed_proposed(
        db_session, team=team, project_id=project_id, title="Предложение закрытого проекта"
    )

    before = await team.by_role("member").client.get(IMPROVEMENTS_URL)
    db_session.add(
        ProjectMember(
            project_id=uuid.UUID(project_id),
            user_id=team.by_role("member").user_id,
        )
    )
    await db_session.commit()
    after = await team.by_role("member").client.get(IMPROVEMENTS_URL)

    assert before.status_code == 200, before.text
    assert before.json() == []
    assert after.status_code == 200, after.text
    assert [item["id"] for item in after.json()] == [str(improvement.id)]
