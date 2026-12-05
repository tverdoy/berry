"""Integration-тесты personal access tokens: выпуск, хеш, область прав, отзыв."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from app.identity.models import PersonalAccessToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    ClientFactory,
    bootstrap_owner,
    csrf_headers,
    first_workspace_id,
    read_events,
)


async def _issue(
    client: httpx.AsyncClient, *, csrf: str, scopes: list[str], name: str = "cli"
) -> str:
    response = await client.post(
        "/api/tokens",
        json={"name": name, "scopes": scopes},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


async def test_token_is_stored_as_hash_only(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)

    raw_token = await _issue(client, csrf=csrf, scopes=["workspaces:read"])

    stored = (await db_session.execute(select(PersonalAccessToken))).scalar_one()
    assert raw_token not in stored.token_hash
    assert len(stored.token_hash) == 64
    assert stored.scopes == ["workspaces:read"]

    listed = await client.get("/api/tokens")
    assert listed.status_code == 200
    assert "token" not in listed.json()[0]


async def test_token_authenticates_as_owner(client_factory: ClientFactory) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    raw_token = await _issue(client, csrf=csrf, scopes=["workspaces:read"])

    api = await client_factory()
    response = await api.get("/api/workspaces", headers={"Authorization": f"Bearer {raw_token}"})

    assert response.status_code == 200
    assert response.json()[0]["name"] == "Acme"


async def test_token_scope_limits_actions(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)
    raw_token = await _issue(client, csrf=csrf, scopes=["projects:read"])

    api = await client_factory()
    response = await api.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Через токен"},
        headers={"Authorization": f"Bearer {raw_token}"},
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_revoked_token_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    issued = await client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["workspaces:read"]},
        headers=csrf_headers(csrf),
    )
    token_id = issued.json()["id"]
    raw_token = issued.json()["token"]

    revoked = await client.delete(f"/api/tokens/{token_id}", headers=csrf_headers(csrf))
    assert revoked.status_code == 204

    api = await client_factory()
    response = await api.get("/api/workspaces", headers={"Authorization": f"Bearer {raw_token}"})
    assert response.status_code == 401

    events = await read_events(db_session, event_type="identity.token_revoked")
    assert len(events) == 1
    assert events[0].payload["entity_id"] == token_id


async def test_expired_token_is_rejected(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    raw_token = await _issue(client, csrf=csrf, scopes=["workspaces:read"])

    stored = (await db_session.execute(select(PersonalAccessToken))).scalar_one()
    stored.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    api = await client_factory()
    response = await api.get("/api/workspaces", headers={"Authorization": f"Bearer {raw_token}"})

    assert response.status_code == 401


async def test_unknown_token_is_rejected(client_factory: ClientFactory) -> None:
    await bootstrap_owner(await client_factory())

    api = await client_factory()
    response = await api.get("/api/workspaces", headers={"Authorization": "Bearer ber_pat_unknown"})

    assert response.status_code == 401


async def test_token_cannot_manage_tokens(client_factory: ClientFactory) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    raw_token = await _issue(client, csrf=csrf, scopes=["workspaces:read"])

    api = await client_factory()
    response = await api.post(
        "/api/tokens",
        json={"name": "escalation", "scopes": ["workspaces:write"]},
        headers={"Authorization": f"Bearer {raw_token}"},
    )

    assert response.status_code == 403


async def test_unknown_scope_is_rejected(client_factory: ClientFactory) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)

    response = await client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["everything"]},
        headers=csrf_headers(csrf),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
