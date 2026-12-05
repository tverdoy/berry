"""Integration-тесты единого формата ошибок API."""

from __future__ import annotations

from tests.helpers import ClientFactory, bootstrap_owner


async def test_request_validation_error_uses_error_envelope(
    client_factory: ClientFactory,
) -> None:
    client = await client_factory()

    response = await client.post("/api/auth/bootstrap", json={"username": "owner"})

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["message"] == "Некорректные данные запроса"
    assert body["error"]["correlation_id"] == response.headers["X-Correlation-ID"]
    assert body["error"]["details"]["errors"]
    assert body["error"]["details"]["errors"][0]["loc"]


async def test_domain_error_uses_error_envelope(client_factory: ClientFactory) -> None:
    client = await client_factory()
    await bootstrap_owner(client)

    response = await client.get("/api/auth/me", headers={"Authorization": "Bearer bad"})

    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "authentication_error"
    assert body["error"]["correlation_id"] == response.headers["X-Correlation-ID"]
