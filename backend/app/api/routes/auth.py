"""Аутентификация: bootstrap, вход, выход, регистрация по приглашению, текущий пользователь."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import client_ip, get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.config import get_settings
from app.core.context import Actor
from app.core.db import get_db_session
from app.core.errors import (
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitedError,
)
from app.events.publisher import publish
from app.identity.audit import audit_key, publish_audit
from app.identity.bootstrap import bootstrap, register_with_invite, registration_is_open
from app.identity.events import (
    BOOTSTRAP_COMPLETED,
    GLOBAL_LOGIN,
    GLOBAL_LOGIN_BLOCKED,
    GLOBAL_LOGIN_FAILED,
    GLOBAL_LOGOUT,
    GLOBAL_SESSION_REVOKED,
    INVITE_ACCEPTED,
    PASSWORD_CHANGED,
    WORKSPACE_CREATED,
)
from app.identity.invites import get_invite_by_token, invite_status
from app.identity.models import Session, User
from app.identity.policy import ActorContext
from app.identity.rate_limit import lockout_state, record_attempt
from app.identity.sessions import create_session, revoke_session, revoke_user_sessions
from app.identity.tokens import revoke_user_tokens
from app.identity.users import authenticate, change_password, get_by_id, normalize_username
from app.identity.workspaces import get_workspace, list_workspaces_for_user

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/auth",
    tags=["auth"],
)


class BootstrapRequest(BaseModel):
    username: str
    password: str
    workspace_name: str = Field(default="Основной workspace", min_length=1, max_length=128)


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    invite_token: str
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ChangePasswordResponse(BaseModel):
    status: str = "ok"
    sessions_revoked: int
    tokens_revoked: int


class UserResponse(BaseModel):
    id: uuid.UUID
    username: str


class WorkspaceMembershipResponse(BaseModel):
    workspace_id: uuid.UUID
    name: str
    slug: str
    role: str


class SessionResponse(BaseModel):
    user: UserResponse
    csrf_token: str


class MeResponse(BaseModel):
    user: UserResponse
    csrf_token: str | None
    workspaces: list[WorkspaceMembershipResponse]


class BootstrapStatusResponse(BaseModel):
    open: bool


class InviteInfoResponse(BaseModel):
    workspace_name: str
    role: str
    expires_at: datetime
    status: str


def _set_session_cookies(response: Response, *, raw_token: str, csrf_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_seconds,
        path="/",
    )
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=csrf_token,
        httponly=False,
        secure=settings.session_cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_seconds,
        path="/",
    )


def _clear_session_cookies(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(settings.session_cookie_name, path="/")
    response.delete_cookie(settings.csrf_cookie_name, path="/")


async def _create_authenticated_session(
    session: AsyncSession,
    *,
    user: User,
    request: Request,
    actor: Actor,
) -> tuple[Session, str]:
    """Создаёт сессию и публикует событие входа: аудит покрывает каждый вход."""

    source = client_ip(request)
    session_row, raw_token = await create_session(
        session,
        user_id=user.id,
        ip_address=source,
        user_agent=request.headers.get("user-agent"),
    )
    await publish(
        session,
        event_type=GLOBAL_LOGIN,
        payload={
            "username": user.username,
            "session_id": str(session_row.id),
            "source": source,
        },
        idempotency_key=audit_key(GLOBAL_LOGIN),
        actor=actor,
    )
    return session_row, raw_token


@router.get("/bootstrap/status", response_model=BootstrapStatusResponse)
async def bootstrap_status(
    session: AsyncSession = Depends(get_db_session),
) -> BootstrapStatusResponse:
    """Bootstrap доступен, пока в системе нет ни одного пользователя."""

    return BootstrapStatusResponse(open=await registration_is_open(session))


@router.post("/bootstrap", status_code=201, response_model=SessionResponse)
async def bootstrap_installation(
    payload: BootstrapRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> SessionResponse:
    """Создаёт первого пользователя-владельца и его workspace."""

    result = await bootstrap(
        session,
        username=payload.username,
        password=payload.password,
        workspace_name=payload.workspace_name,
    )
    actor = Actor(type="user", id=str(result.user.id))
    await publish(
        session,
        event_type=WORKSPACE_CREATED,
        payload={
            "entity_id": str(result.workspace.id),
            "name": result.workspace.name,
            "slug": result.workspace.slug,
        },
        idempotency_key=f"workspace:{result.workspace.id}:created",
        workspace_id=result.workspace.id,
        actor=actor,
    )
    await publish(
        session,
        event_type=BOOTSTRAP_COMPLETED,
        payload={
            "entity_id": str(result.user.id),
            "username": result.user.username,
            "workspace_id": str(result.workspace.id),
        },
        idempotency_key=f"bootstrap:{result.user.id}",
        workspace_id=result.workspace.id,
        actor=actor,
    )
    session_row, raw_token = await _create_authenticated_session(
        session, user=result.user, request=request, actor=actor
    )
    _set_session_cookies(response, raw_token=raw_token, csrf_token=session_row.csrf_token)
    return SessionResponse(
        user=UserResponse(id=result.user.id, username=result.user.username),
        csrf_token=session_row.csrf_token,
    )


@router.post("/login", response_model=SessionResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> SessionResponse:
    """Вход по username и паролю: создаёт серверную сессию и httpOnly-cookie."""

    settings = get_settings()
    username = normalize_username(payload.username)
    source = client_ip(request)

    state = await lockout_state(session, username=username, source=source)
    if state.is_blocked:
        await publish_audit(
            event_type=GLOBAL_LOGIN_BLOCKED,
            payload={
                "username": username,
                "source": source,
                "attempts": state.attempts,
                "lockout_seconds": settings.login_lockout_seconds,
            },
            actor=Actor(type="system", id="auth"),
        )
        raise RateLimitedError("Слишком много попыток входа. Повторите позже.")

    user = await authenticate(session, username=username, password=payload.password)
    if user is None:
        await record_attempt(session, username=username, source=source, succeeded=False)
        await session.commit()
        await publish_audit(
            event_type=GLOBAL_LOGIN_FAILED,
            payload={"username": username, "source": source, "reason": "invalid_credentials"},
            actor=Actor(type="system", id="auth"),
        )
        raise AuthenticationError("Неверное имя пользователя или пароль")

    await record_attempt(session, username=username, source=source, succeeded=True)
    session_row, raw_token = await _create_authenticated_session(
        session, user=user, request=request, actor=Actor(type="user", id=str(user.id))
    )
    _set_session_cookies(response, raw_token=raw_token, csrf_token=session_row.csrf_token)
    return SessionResponse(
        user=UserResponse(id=user.id, username=user.username),
        csrf_token=session_row.csrf_token,
    )


@router.post("/register", status_code=201, response_model=SessionResponse)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> SessionResponse:
    """Регистрация по приглашению: без валидного приглашения запрос отклоняется."""

    result = await register_with_invite(
        session,
        invite_token=payload.invite_token,
        username=payload.username,
        password=payload.password,
    )
    actor = Actor(type="user", id=str(result.user.id))
    await publish(
        session,
        event_type=INVITE_ACCEPTED,
        payload={
            "entity_id": str(result.invite.id),
            "user_id": str(result.user.id),
            "role": result.membership.role,
        },
        idempotency_key=f"invite:{result.invite.id}:accepted",
        workspace_id=result.invite.workspace_id,
        actor=actor,
    )
    session_row, raw_token = await _create_authenticated_session(
        session, user=result.user, request=request, actor=actor
    )
    _set_session_cookies(response, raw_token=raw_token, csrf_token=session_row.csrf_token)
    return SessionResponse(
        user=UserResponse(id=result.user.id, username=result.user.username),
        csrf_token=session_row.csrf_token,
    )


@router.get("/invites/{token}", response_model=InviteInfoResponse)
async def invite_info(
    token: str, session: AsyncSession = Depends(get_db_session)
) -> InviteInfoResponse:
    """Информация о приглашении для экрана регистрации."""

    invite = await get_invite_by_token(session, token)
    if invite is None:
        raise NotFoundError("Приглашение не найдено")
    workspace = await get_workspace(session, invite.workspace_id)
    if workspace is None:  # pragma: no cover - приглашение без workspace невозможно
        raise NotFoundError("Приглашение не найдено")
    return InviteInfoResponse(
        workspace_name=workspace.name,
        role=invite.role,
        expires_at=invite.expires_at,
        status=invite_status(invite),
    )


@router.get("/me", response_model=MeResponse)
async def me(
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> MeResponse:
    """Текущий пользователь, CSRF-токен и список его workspaces."""

    workspaces = await list_workspaces_for_user(session, user_id=actor.user_id)
    return MeResponse(
        user=UserResponse(id=actor.user_id, username=actor.username),
        csrf_token=actor.csrf_token,
        workspaces=[
            WorkspaceMembershipResponse(
                workspace_id=workspace.id,
                name=workspace.name,
                slug=workspace.slug,
                role=role.value,
            )
            for workspace, role in workspaces
        ],
    )


@router.post("/logout", dependencies=[Depends(require_csrf)])
async def logout(
    response: Response,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    """Выход: сессия становится недействительной, cookie удаляются."""

    if actor.session_id is not None:
        revoked = await revoke_session(session, actor.session_id)
        if revoked is not None:
            await publish(
                session,
                event_type=GLOBAL_LOGOUT,
                payload={"session_id": str(actor.session_id)},
                idempotency_key=audit_key(GLOBAL_LOGOUT),
                actor=actor.as_actor(),
            )
    _clear_session_cookies(response)
    return {"status": "ok"}


@router.post(
    "/password", response_model=ChangePasswordResponse, dependencies=[Depends(require_csrf)]
)
async def change_own_password(
    payload: ChangePasswordRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ChangePasswordResponse:
    """Смена собственного пароля из браузерной сессии с отзывом остальных сессий и всех PAT."""

    if actor.is_token:
        raise PermissionDeniedError("Смена пароля доступна только из браузерной сессии")
    user = await get_by_id(session, actor.user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("Пользователь не найден или деактивирован")
    await change_password(
        session,
        user=user,
        current_password=payload.current_password,
        new_password=payload.new_password,
    )
    sessions_revoked = await revoke_user_sessions(
        session, user_id=user.id, except_session_id=actor.session_id
    )
    tokens_revoked = await revoke_user_tokens(session, user_id=user.id)
    await publish(
        session,
        event_type=PASSWORD_CHANGED,
        payload={
            "entity_id": str(user.id),
            "sessions_revoked": sessions_revoked,
            "tokens_revoked": tokens_revoked,
        },
        idempotency_key=audit_key(PASSWORD_CHANGED),
        actor=actor.as_actor(),
    )
    return ChangePasswordResponse(
        sessions_revoked=sessions_revoked,
        tokens_revoked=tokens_revoked,
    )


@router.delete("/sessions/{session_id}", status_code=204, dependencies=[Depends(require_csrf)])
async def revoke_own_session(
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    """Отзыв собственной сессии: доступен только из cookie-сессии, запрещён для PAT."""

    if actor.is_token:
        raise PermissionDeniedError("Отзыв сессии недоступен для personal access token")
    row = await session.get(Session, session_id)
    if row is None or row.user_id != actor.user_id:
        raise NotFoundError("Сессия не найдена")
    revoked = await revoke_session(session, session_id)
    if revoked is not None:
        await publish(
            session,
            event_type=GLOBAL_SESSION_REVOKED,
            payload={
                "entity_id": str(session_id),
                "user_id": str(row.user_id),
                "reason": "self_revoked",
            },
            idempotency_key=audit_key(GLOBAL_SESSION_REVOKED),
            actor=actor.as_actor(),
        )
