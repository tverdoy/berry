"""Integration-тесты логов запроса: correlation_id, workspace, субъект и отсутствие секретов."""

from __future__ import annotations

from app.core.logging import clear_log_buffer, log_records

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    csrf_headers,
    first_workspace_id,
    issue_invite,
)


async def test_all_records_of_one_request_share_correlation_id(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()
    clear_log_buffer()

    response = await client.post(
        "/api/auth/bootstrap",
        json={"username": "owner", "password": DEFAULT_PASSWORD, "workspace_name": "Acme"},
    )
    correlation_id = response.headers["X-Correlation-ID"]

    records = log_records(correlation_id)
    assert records
    assert all(record["correlation_id"] == correlation_id for record in records)
    events = {record["event"] for record in records}
    assert "http.request" in events
    assert "event.published" in events


async def test_workspace_and_actor_are_present_in_request_logs(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()
    csrf = await bootstrap_owner(client)
    workspace_id = await first_workspace_id(client)
    owner_id = (await client.get("/api/auth/me")).json()["user"]["id"]
    clear_log_buffer()

    response = await client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": "Проект"},
        headers=csrf_headers(csrf),
    )
    assert response.status_code == 201
    correlation_id = response.headers["X-Correlation-ID"]

    records = log_records(correlation_id)
    assert records
    assert all(record.get("workspace_id") == str(workspace_id) for record in records)
    assert all(record.get("actor_id") == owner_id for record in records)


async def test_password_never_appears_in_logs(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()
    clear_log_buffer()

    response = await fresh.post(
        "/api/auth/login", json={"username": "owner", "password": "wrong-password-value"}
    )
    assert response.status_code == 401

    records = log_records(response.headers["X-Correlation-ID"])
    assert records
    assert "wrong-password-value" not in str(records)
    assert all(record.get("password") is None for record in records)


async def test_invite_token_never_appears_in_logs(client_factory: ClientFactory) -> None:
    """Токен приглашения — учётные данные: в логах и диагностике он маскируется."""

    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf)
    token = str(invite["token"])
    fresh = await client_factory()
    clear_log_buffer()

    response = await fresh.get(f"/api/auth/invites/{token}")

    assert response.status_code == 200
    records = log_records(response.headers["X-Correlation-ID"])
    assert records
    assert token not in str(records)
    assert "[REDACTED]" in str(records)


async def test_correlation_id_is_propagated_from_request_header(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()
    clear_log_buffer()

    response = await client.get("/health/live", headers={"X-Correlation-ID": "external-id"})

    assert response.headers["X-Correlation-ID"] == "external-id"
    records = log_records("external-id")
    assert records
    assert records[-1]["event"] == "http.request"
    assert records[-1]["status"] == 200
