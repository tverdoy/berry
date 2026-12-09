"""Серверные сессии: httpOnly-cookie, CSRF-токен, отзыв."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.identity.models import Session
from app.identity.secrets import generate_token, hash_token

LAST_SEEN_THROTTLE_SECONDS = 60


def _now() -> datetime:
    return datetime.now(UTC)


async def create_session(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    ip_address: str | None = None,
    user_agent: str | None = None,
    ttl_seconds: int | None = None,
) -> tuple[Session, str]:
    """Создаёт сессию и возвращает её вместе с сырым токеном для cookie."""

    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.session_ttl_seconds
    raw_token = generate_token()
    row = Session(
        user_id=user_id,
        token_hash=hash_token(raw_token),
        csrf_token=generate_token(),
        ip_address=ip_address,
        user_agent=user_agent,
        expires_at=_now() + timedelta(seconds=ttl),
    )
    session.add(row)
    await session.flush()
    return row, raw_token


async def resolve_session(session: AsyncSession, raw_token: str) -> Session | None:
    """Возвращает активную сессию по сырому токену или `None`."""

    row = (
        await session.execute(select(Session).where(Session.token_hash == hash_token(raw_token)))
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    now = _now()
    if row.expires_at <= now:
        return None
    if (now - row.last_seen_at).total_seconds() >= LAST_SEEN_THROTTLE_SECONDS:
        row.last_seen_at = now
        await session.flush()
    return row


async def revoke_session(session: AsyncSession, session_id: uuid.UUID) -> Session | None:
    """Отзывает сессию. Повторный отзыв возвращает `None`."""

    row = await session.get(Session, session_id)
    if row is None or row.revoked_at is not None:
        return None
    row.revoked_at = _now()
    await session.flush()
    return row


async def revoke_user_sessions(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    except_session_id: uuid.UUID | None = None,
) -> int:
    """Отзывает все активные сессии пользователя (опционально кроме текущей)."""

    now = _now()
    stmt = (
        update(Session)
        .where(Session.user_id == user_id, Session.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    if except_session_id is not None:
        stmt = stmt.where(Session.id != except_session_id)
    result = await session.execute(stmt)
    return result.rowcount if isinstance(result, CursorResult) else 0


async def list_active_sessions(
    session: AsyncSession, *, user_ids: list[uuid.UUID]
) -> list[Session]:
    if not user_ids:
        return []
    now = _now()
    result = await session.execute(
        select(Session)
        .where(
            Session.user_id.in_(user_ids),
            Session.revoked_at.is_(None),
            Session.expires_at > now,
        )
        .order_by(Session.created_at.desc())
    )
    return list(result.scalars().all())
