"""Участники, приглашения и сессии участников workspace."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ConflictError, NotFoundError, PermissionDeniedError
from app.events.publisher import publish
from app.identity.audit import audit_key, publish_audit
from app.identity.events import (
    ACCESS_DENIED,
    GLOBAL_SESSION_REVOKED,
    INVITE_ISSUED,
    INVITE_REVOKED,
    MEMBERSHIP_REMOVED,
    ROLE_CHANGED,
)
from app.identity.invites import invite_status, issue_invite, list_invites, revoke_invite
from app.identity.models import Session
from app.identity.policy import Action, ActorContext, authorize
from app.identity.roles import Role
from app.identity.sessions import list_active_sessions, revoke_session
from app.identity.users import get_by_id
from app.identity.workspaces import (
    change_member_role,
    get_member,
    list_members,
    remove_member,
    require_member,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}",
    tags=["members"],
)


class MemberResponse(BaseModel):
    user_id: uuid.UUID
    username: str
    role: str
    joined_at: datetime


class InviteRequest(BaseModel):
    role: Role = Role.MEMBER


class InviteResponse(BaseModel):
    id: uuid.UUID
    role: str
    status: str
    expires_at: datetime
    created_at: datetime


class InviteIssuedResponse(InviteResponse):
    token: str
    invite_path: str


class RoleRequest(BaseModel):
    role: Role


class SessionResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    username: str
    ip_address: str | None
    user_agent: str | None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime


@router.get("/members", response_model=list[MemberResponse])
async def list_members_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[MemberResponse]:
    await authorize(session, actor, Action.MEMBER_READ, workspace_id=workspace_id)
    rows = await list_members(session, workspace_id=workspace_id)
    return [
        MemberResponse(
            user_id=user.id,
            username=user.username,
            role=membership.role,
            joined_at=membership.created_at,
        )
        for membership, user in rows
    ]


@router.patch("/members/{user_id}", response_model=MemberResponse)
async def change_member_role_endpoint(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: RoleRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> MemberResponse:
    auth = await authorize(session, actor, Action.MEMBER_UPDATE_ROLE, workspace_id=workspace_id)
    membership = await require_member(session, workspace_id=workspace_id, user_id=user_id)
    previous_role = membership.role
    await change_member_role(
        session, membership=membership, new_role=payload.role, actor_role=auth.role
    )
    await publish(
        session,
        event_type=ROLE_CHANGED,
        payload={
            "entity_id": str(membership.id),
            "user_id": str(user_id),
            "previous_role": previous_role,
            "new_role": membership.role,
        },
        idempotency_key=audit_key(ROLE_CHANGED),
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    target = await get_by_id(session, user_id)
    return MemberResponse(
        user_id=user_id,
        username=target.username if target is not None else "",
        role=membership.role,
        joined_at=membership.created_at,
    )


@router.delete("/members/{user_id}", status_code=204)
async def remove_member_endpoint(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    auth = await authorize(session, actor, Action.MEMBER_REMOVE, workspace_id=workspace_id)
    membership = await require_member(session, workspace_id=workspace_id, user_id=user_id)
    await publish(
        session,
        event_type=MEMBERSHIP_REMOVED,
        payload={
            "entity_id": str(membership.id),
            "user_id": str(user_id),
            "role": membership.role,
        },
        idempotency_key=audit_key(MEMBERSHIP_REMOVED),
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    await remove_member(session, membership=membership, actor_role=auth.role)


@router.get("/invites", response_model=list[InviteResponse])
async def list_invites_endpoint(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[InviteResponse]:
    await authorize(session, actor, Action.MEMBER_INVITE, workspace_id=workspace_id)
    invites = await list_invites(session, workspace_id=workspace_id)
    return [
        InviteResponse(
            id=invite.id,
            role=invite.role,
            status=invite_status(invite),
            expires_at=invite.expires_at,
            created_at=invite.created_at,
        )
        for invite in invites
    ]


@router.post("/invites", status_code=201, response_model=InviteIssuedResponse)
async def issue_invite_endpoint(
    workspace_id: uuid.UUID,
    payload: InviteRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> InviteIssuedResponse:
    """Выпускает приглашение. Ссылка показывается один раз: в БД хранится только хеш."""

    auth = await authorize(session, actor, Action.MEMBER_INVITE, workspace_id=workspace_id)
    if payload.role == Role.OWNER and auth.role != Role.OWNER:
        raise ConflictError("Пригласить владельца может только владелец workspace")

    invite, raw_token = await issue_invite(
        session, workspace_id=workspace_id, role=payload.role, created_by=actor.user_id
    )
    await publish(
        session,
        event_type=INVITE_ISSUED,
        payload={
            "entity_id": str(invite.id),
            "role": invite.role,
            "expires_at": invite.expires_at.isoformat(),
        },
        idempotency_key=f"invite:{invite.id}:issued",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return InviteIssuedResponse(
        id=invite.id,
        role=invite.role,
        status=invite_status(invite),
        expires_at=invite.expires_at,
        created_at=invite.created_at,
        token=raw_token,
        invite_path=f"/invite/{raw_token}",
    )


@router.delete("/invites/{invite_id}", status_code=204)
async def revoke_invite_endpoint(
    workspace_id: uuid.UUID,
    invite_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    await authorize(session, actor, Action.MEMBER_INVITE, workspace_id=workspace_id)
    invite = await revoke_invite(session, invite_id=invite_id, workspace_id=workspace_id)
    await publish(
        session,
        event_type=INVITE_REVOKED,
        payload={"entity_id": str(invite.id)},
        idempotency_key=f"invite:{invite.id}:revoked",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )


@router.get("/sessions", response_model=list[SessionResponse])
async def list_member_sessions(
    workspace_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[SessionResponse]:
    """Активные сессии участников workspace."""

    await authorize(session, actor, Action.SESSION_READ, workspace_id=workspace_id)
    rows = await list_members(session, workspace_id=workspace_id)
    user_ids = [user.id for _, user in rows]
    usernames = {user.id: user.username for _, user in rows}
    sessions = await list_active_sessions(session, user_ids=user_ids)
    return [
        SessionResponse(
            id=row.id,
            user_id=row.user_id,
            username=usernames.get(row.user_id, ""),
            ip_address=row.ip_address,
            user_agent=row.user_agent,
            created_at=row.created_at,
            last_seen_at=row.last_seen_at,
            expires_at=row.expires_at,
        )
        for row in sessions
    ]


@router.delete("/sessions/{session_id}", status_code=204)
async def revoke_member_session(
    workspace_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    """Администратор отзывает сессию участника своего workspace."""

    auth = await authorize(session, actor, Action.SESSION_REVOKE, workspace_id=workspace_id)
    row = await session.get(Session, session_id)
    if row is None:
        raise NotFoundError("Сессия не найдена")
    target_membership = await get_member(session, workspace_id=workspace_id, user_id=row.user_id)
    if target_membership is None:
        raise NotFoundError("Сессия не найдена")
    if target_membership.role == Role.OWNER.value and auth.role != Role.OWNER:
        await publish_audit(
            event_type=ACCESS_DENIED,
            payload={
                "action": Action.SESSION_REVOKE.value,
                "resource_type": "session",
                "resource_id": str(session_id),
                "reason": "cannot_revoke_owner_session",
                "role": auth.role.value,
            },
            workspace_id=workspace_id,
            actor=actor.as_actor(),
        )
        raise PermissionDeniedError("Администратор не может отзывать сессии владельца workspace")
    revoked = await revoke_session(session, session_id)
    if revoked is not None:
        await publish(
            session,
            event_type=GLOBAL_SESSION_REVOKED,
            payload={
                "entity_id": str(session_id),
                "user_id": str(row.user_id),
                "reason": "admin_revoked",
                "workspace_id": str(workspace_id),
            },
            # Отзыв сессии — глобальное событие доступа: его видят субъект действия и
            # владельцы установки, а не все участники workspace (включая viewer).
            idempotency_key=audit_key(GLOBAL_SESSION_REVOKED),
            actor=actor.as_actor(),
        )
