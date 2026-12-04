"""Integration-тесты безопасности API: аутентификация всех маршрутов."""

from __future__ import annotations

import re
import uuid

from app.main import app

from tests.helpers import ClientFactory, bootstrap_owner

# Публичные маршруты: bootstrap, вход, регистрация по приглашению и его просмотр.
PUBLIC_PATHS = frozenset(
    {
        "/api/auth/bootstrap",
        "/api/auth/bootstrap/status",
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/invites/{token}",
    }
)


async def test_every_api_route_requires_authentication(client_factory: ClientFactory) -> None:
    """Ни один маршрут API не отвечает без аутентификации, кроме публичных."""

    client = await client_factory()
    schema = app.openapi()
    checked = 0

    for path, methods in schema["paths"].items():
        if not path.startswith("/api/") or path in PUBLIC_PATHS:
            continue
        concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        for method, operation in methods.items():
            if method not in {"get", "post", "patch", "put", "delete"}:
                continue
            has_body = bool(operation.get("requestBody"))
            response = await client.request(
                method.upper(),
                concrete,
                json={} if has_body else None,
            )
            assert response.status_code == 401, (method, path, response.status_code)
            checked += 1

    assert checked > 10


async def test_every_mutating_route_requires_csrf_token(
    client_factory: ClientFactory,
) -> None:
    """Изменяющие маршруты, кроме публичных, отклоняют запрос сессии без CSRF-токена.

    Проверяется владелец: у него есть все права, поэтому 403 может означать только отказ CSRF.
    """

    client = await client_factory()
    await bootstrap_owner(client)
    schema = app.openapi()
    checked = 0

    for path, methods in schema["paths"].items():
        if not path.startswith("/api/") or path in PUBLIC_PATHS:
            continue
        concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        for method, operation in methods.items():
            if method not in {"post", "patch", "put", "delete"}:
                continue
            has_body = bool(operation.get("requestBody"))
            response = await client.request(
                method.upper(),
                concrete,
                json={} if has_body else None,
            )
            assert response.status_code == 403, (method, path, response.status_code)
            assert response.json()["error"]["message"] == "Недействительный CSRF-токен", (
                method,
                path,
            )
            checked += 1

    assert checked > 10
