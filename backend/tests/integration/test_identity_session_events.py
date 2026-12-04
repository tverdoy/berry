"""События отзыва сессии глобальны: участники workspace не читают чужие сессии через журнал."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, create_team, csrf_headers, read_events


async def test_viewer_cannot_read_session_revocation_events(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member", "viewer"))
    owner = team.owner
    member = team.by_role("member")
    viewer = team.by_role("viewer")

    sessions = await owner.client.get(f"/api/workspaces/{team.workspace_id}/sessions")
    assert sessions.status_code == 200
    target = next(item for item in sessions.json() if item["username"] == member.username)
    revoked = await owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/sessions/{target['id']}",
        headers=csrf_headers(owner.csrf),
    )
    assert revoked.status_code == 204

    workspace_events = await viewer.client.get(f"/api/events?workspace_id={team.workspace_id}")
    assert workspace_events.status_code == 200
    assert all(item["type"] != "identity.session_revoked" for item in workspace_events.json())

    events = await read_events(db_session, event_type="identity.session_revoked")
    assert len(events) == 1
    assert events[0].workspace_id is None
    assert events[0].payload["workspace_id"] == str(team.workspace_id)

    owner_events = await owner.client.get("/api/events?type=identity.session_revoked")
    assert owner_events.status_code == 200
    assert any(item["type"] == "identity.session_revoked" for item in owner_events.json())
