"""Personal access tokens: выпуск, список, отзыв."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import PermissionDeniedError
from app.events.publisher import publish
from app.identity.events import GLOBAL_TOKEN_ISSUED, GLOBAL_TOKEN_REVOKED
from app.identity.policy import ActorContext
from app.identity.tokens import issue_token, list_tokens, revoke_token

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/tokens",
    tags=["tokens"],
)


class TokenRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=lambda: ["workspaces:read"])
    expires_in_seconds: int | None = Field(default=None, ge=1)


class TokenResponse(BaseModel):
    id: uuid.UUID
    name: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None


class TokenIssuedResponse(TokenResponse):
    token: str


def _require_session(actor: ActorContext) -> None:
    """Управлять токенами можно только из браузерной сессии, не токеном."""

    if actor.is_token:
        raise PermissionDeniedError("Управление токенами доступно только из сессии")


@router.get("", response_model=list[TokenResponse])
async def list_tokens_endpoint(
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[TokenResponse]:
    _require_session(actor)
    tokens = await list_tokens(session, user_id=actor.user_id)
    return [
        TokenResponse(
            id=token.id,
            name=token.name,
            scopes=list(token.scopes),
            created_at=token.created_at,
            expires_at=token.expires_at,
            revoked_at=token.revoked_at,
            last_used_at=token.last_used_at,
        )
        for token in tokens
    ]


@router.post("", status_code=201, response_model=TokenIssuedResponse)
async def issue_token_endpoint(
    payload: TokenRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> TokenIssuedResponse:
    """Выпускает токен: сырое значение возвращается один раз, в БД хранится хеш."""

    _require_session(actor)
    token, raw_token = await issue_token(
        session,
        user_id=actor.user_id,
        name=payload.name,
        scopes=payload.scopes,
        expires_in_seconds=payload.expires_in_seconds,
    )
    await publish(
        session,
        event_type=GLOBAL_TOKEN_ISSUED,
        payload={
            "entity_id": str(token.id),
            "name": token.name,
            "scopes": list(token.scopes),
            "expires_at": token.expires_at.isoformat() if token.expires_at else None,
        },
        idempotency_key=f"token:{token.id}:issued",
        actor=actor.as_actor(),
    )
    return TokenIssuedResponse(
        id=token.id,
        name=token.name,
        scopes=list(token.scopes),
        created_at=token.created_at,
        expires_at=token.expires_at,
        revoked_at=token.revoked_at,
        last_used_at=token.last_used_at,
        token=raw_token,
    )


@router.delete("/{token_id}", status_code=204)
async def revoke_token_endpoint(
    token_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    _require_session(actor)
    token = await revoke_token(session, token_id=token_id, user_id=actor.user_id)
    await publish(
        session,
        event_type=GLOBAL_TOKEN_REVOKED,
        payload={"entity_id": str(token.id)},
        idempotency_key=f"token:{token.id}:revoked",
        actor=actor.as_actor(),
    )
