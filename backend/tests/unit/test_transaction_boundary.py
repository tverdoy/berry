"""Граница транзакции: каждый маршрут коммитит до отправки ответа."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from app.api.transactions import TransactionalRoute
from app.main import app
from fastapi.routing import APIRoute


def _api_routes(routes: Iterable[Any]) -> Iterator[APIRoute]:
    """Обходит маршруты приложения, включая вложенные роутеры include_router."""

    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _api_routes(nested.routes)


def test_every_route_commits_before_response_is_sent() -> None:
    """Маршрут без TransactionalRoute вернул бы гонку «ответ раньше коммита»."""

    routes = list(_api_routes(app.routes))
    offenders = [route.path for route in routes if not isinstance(route, TransactionalRoute)]

    assert offenders == []
    # Обход не потерял вложенные роутеры: маршрутов не меньше, чем операций в схеме.
    operations = sum(len(methods) for methods in app.openapi()["paths"].values())
    assert len(routes) >= operations
