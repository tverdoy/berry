"""Автоматическая проверка покрытия всех HTTP-маршрутов аутентификацией и CSRF (10.4).

Интроспектирует каждый маршрут `create_app()` (включая вложенные роутеры FastAPI):
- любой новый незащищённый маршрут вне явного белого списка публичных путей — падение теста;
- любой мутирующий аутентифицированный маршрут без `require_csrf` / `require_csrf_short_lived` —
  падение теста.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from app.main import create_app
from fastapi.routing import APIRoute

# Единственный допустимый список маршрутов без аутентификации пользователя.
PUBLIC_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health/live"),
        ("GET", "/health/ready"),
        ("GET", "/metrics"),
        ("GET", "/api/auth/bootstrap/status"),
        ("POST", "/api/auth/bootstrap"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/register"),
        ("GET", "/api/auth/invites/{token}"),
        ("POST", "/api/webhooks/git/{provider}"),
    }
)

AUTH_DEPENDENCIES: frozenset[str] = frozenset(
    {"get_actor", "get_actor_short_lived", "get_current_user", "get_session_actor"}
)
CSRF_DEPENDENCIES: frozenset[str] = frozenset({"require_csrf", "require_csrf_short_lived"})
MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True, slots=True)
class RouteInfo:
    method: str
    path: str
    dependencies: frozenset[str]


def iter_all_routes() -> Iterator[RouteInfo]:
    """Возвращает все HTTP-маршруты FastAPI (включая вложенные `_IncludedRouter`)."""

    app = create_app()
    for route in app.routes:
        if isinstance(route, APIRoute):
            deps = frozenset(
                d.call.__name__ for d in route.dependant.dependencies if d.call is not None
            )
            for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"}):
                yield RouteInfo(method=method, path=route.path, dependencies=deps)
        elif hasattr(route, "effective_route_contexts"):
            for ctx in route.effective_route_contexts():
                deps = (
                    frozenset(
                        d.call.__name__ for d in ctx.dependant.dependencies if d.call is not None
                    )
                    if ctx.dependant
                    else frozenset()
                )
                for method in sorted(ctx.methods - {"HEAD", "OPTIONS"}):
                    yield RouteInfo(method=method, path=ctx.path, dependencies=deps)


def test_every_non_public_route_requires_authentication() -> None:
    """Каждый маршрут вне `PUBLIC_ROUTES` обязан объявлять зависимость аутентификации."""

    routes = list(iter_all_routes())
    assert len(routes) >= 100, f"слишком мало маршрутов ({len(routes)}): интроспекция сломана?"

    unprotected: list[str] = []
    for info in routes:
        if (info.method, info.path) in PUBLIC_ROUTES:
            continue
        if not (info.dependencies & AUTH_DEPENDENCIES):
            unprotected.append(f"{info.method} {info.path} (deps={sorted(info.dependencies)})")

    assert not unprotected, "Найдены маршруты без аутентификации:\n" + "\n".join(unprotected)


def test_every_mutating_authenticated_route_enforces_csrf() -> None:
    """Каждый мутирующий защищённый маршрут обязан проверять CSRF-токен."""

    missing_csrf: list[str] = []
    for info in iter_all_routes():
        if (info.method, info.path) in PUBLIC_ROUTES:
            continue
        if info.method not in MUTATING_METHODS:
            continue
        if not (info.dependencies & CSRF_DEPENDENCIES):
            missing_csrf.append(f"{info.method} {info.path} (deps={sorted(info.dependencies)})")

    assert not missing_csrf, "Мутирующие маршруты без CSRF:\n" + "\n".join(missing_csrf)
