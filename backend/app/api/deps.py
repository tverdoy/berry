"""Зависимости HTTP-слоя: аутентификация, CSRF и привязка субъекта к контексту."""

from __future__ import annotations

from dataclasses import replace

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import get_context, set_context
from app.core.db import get_db_session, session_scope
from app.core.errors import AuthenticationError, PermissionDeniedError
from app.identity.policy import ActorContext
from app.identity.secrets import tokens_equal
from app.identity.sessions import resolve_session
from app.identity.tokens import resolve_token
from app.identity.users import get_by_id

MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CSRF_HEADER = "x-csrf-token"


def client_ip(request: Request) -> str:
    """Адрес источника запроса: извлекается с правого края X-Forwarded-For по trusted_proxy_hops."""

    settings = get_settings()
    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            parts = [part.strip() for part in forwarded.split(",") if part.strip()]
            if parts:
                hops = max(1, settings.trusted_proxy_hops)
                return parts[-hops] if len(parts) >= hops else parts[0]
    return request.client.host if request.client else "unknown"


def bind_actor(actor: ActorContext) -> None:
    """Кладёт субъекта в контекст выполнения: логи, трейсы и события получают actor."""

    context = get_context()
    if context is not None:
        set_context(replace(context, actor=actor.as_actor()))


async def _actor_from_token(session: AsyncSession, raw_token: str) -> ActorContext | None:
    token = await resolve_token(session, raw_token)
    if token is None:
        return None
    user = await get_by_id(session, token.user_id)
    if user is None or not user.is_active:
        return None
    return ActorContext(
        user_id=user.id,
        username=user.username,
        token_scopes=frozenset(token.scopes),
        token_id=token.id,
        is_superadmin=user.is_superadmin,
    )


async def _actor_from_session(session: AsyncSession, raw_token: str) -> ActorContext | None:
    row = await resolve_session(session, raw_token)
    if row is None:
        return None
    user = await get_by_id(session, row.user_id)
    if user is None or not user.is_active:
        return None
    return ActorContext(
        user_id=user.id,
        username=user.username,
        session_id=row.id,
        csrf_token=row.csrf_token,
        token_scopes=None,
        is_superadmin=user.is_superadmin,
    )


async def resolve_actor(request: Request, session: AsyncSession) -> ActorContext | None:
    """Определяет субъекта: personal access token или серверная сессия."""

    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, raw = authorization.partition(" ")
        if scheme.lower() != "bearer" or not raw.strip():
            raise AuthenticationError("Некорректный заголовок Authorization")
        actor = await _actor_from_token(session, raw.strip())
        if actor is None:
            raise AuthenticationError("Токен недействителен, отозван или истёк")
        return actor

    raw_session = request.cookies.get(get_settings().session_cookie_name)
    if not raw_session:
        return None
    return await _actor_from_session(session, raw_session)


async def get_actor(
    request: Request, session: AsyncSession = Depends(get_db_session)
) -> ActorContext:
    """Требует аутентификации и привязывает субъекта к контексту запроса."""

    actor = await resolve_actor(request, session)
    if actor is None:
        raise AuthenticationError("Требуется аутентификация")
    bind_actor(actor)
    return actor


async def get_actor_short_lived(request: Request) -> ActorContext:
    """Аутентификация без удержания соединения БД на время ответа.

    Нужна для длительных ответов (SSE): зависимость с get_db_session держала бы соединение
    пула до закрытия потока, и несколько подписчиков исчерпывали бы пул.
    """

    async with session_scope() as session:
        actor = await resolve_actor(request, session)
    if actor is None:
        raise AuthenticationError("Требуется аутентификация")
    bind_actor(actor)
    return actor


def _verify_csrf(request: Request, actor: ActorContext) -> None:
    if actor.is_token or request.method not in MUTATING_METHODS:
        return
    provided = request.headers.get(CSRF_HEADER, "")
    if not provided or actor.csrf_token is None or not tokens_equal(provided, actor.csrf_token):
        raise PermissionDeniedError("Недействительный CSRF-токен")


async def require_csrf(request: Request, actor: ActorContext = Depends(get_actor)) -> None:
    """Изменяющие запросы, аутентифицированные cookie-сессией, требуют CSRF-токен.

    Запросы с personal access token CSRF не подвержены: токен не передаётся браузером
    автоматически.
    """

    _verify_csrf(request, actor)


async def require_csrf_short_lived(
    request: Request, actor: ActorContext = Depends(get_actor_short_lived)
) -> None:
    """Проверка CSRF для маршрутов без удержания DB-сессии (внешний HTTP/MCP I/O)."""

    _verify_csrf(request, actor)
