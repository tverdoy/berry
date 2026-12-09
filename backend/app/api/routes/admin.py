"""Системные административные маршруты (строго для суперадминистраторов установки)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.events.publisher import publish
from app.identity.audit import audit_key
from app.identity.events import USER_DEACTIVATED
from app.identity.policy import Action, ActorContext, authorize_superadmin
from app.identity.sessions import revoke_user_sessions
from app.identity.tokens import revoke_user_tokens
from app.identity.users import deactivate_user

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/admin",
    tags=["admin"],
)


class DeactivateUserResponse(BaseModel):
    user_id: uuid.UUID
    username: str
    is_active: bool
    sessions_revoked: int
    tokens_revoked: int


@router.post(
    "/users/{user_id}/deactivate",
    response_model=DeactivateUserResponse,
    dependencies=[Depends(require_csrf)],
)
async def deactivate_user_endpoint(
    user_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> DeactivateUserResponse:
    """Деактивирует пользователя, отзывая все его сессии и PAT.

    Доступно только суперадминистратору установки (`is_superadmin=True` + scope `admin:write`).
    Попытка деактивировать последнего активного суперадминистратора отклоняется с 409.
    """

    await authorize_superadmin(
        actor, Action.ADMIN_USER_MANAGE, resource_type="user", resource_id=user_id
    )
    user = await deactivate_user(session, user_id=user_id)
    sessions_revoked = await revoke_user_sessions(session, user_id=user.id)
    tokens_revoked = await revoke_user_tokens(session, user_id=user.id)
    await publish(
        session,
        event_type=USER_DEACTIVATED,
        payload={
            "entity_id": str(user.id),
            "username": user.username,
            "sessions_revoked": sessions_revoked,
            "tokens_revoked": tokens_revoked,
        },
        idempotency_key=audit_key(USER_DEACTIVATED),
        actor=actor.as_actor(),
    )
    return DeactivateUserResponse(
        user_id=user.id,
        username=user.username,
        is_active=user.is_active,
        sessions_revoked=sessions_revoked,
        tokens_revoked=tokens_revoked,
    )
