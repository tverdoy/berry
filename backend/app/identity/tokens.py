"""Personal access tokens: выпуск, хранение в виде хеша, область прав, отзыв."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import NotFoundError, ValidationError
from app.identity.models import PersonalAccessToken
from app.identity.policy import TOKEN_SCOPES
from app.identity.secrets import generate_token, hash_token

PAT_PREFIX = "ber_pat_"
LAST_USED_THROTTLE_SECONDS = 60


def _now() -> datetime:
    return datetime.now(UTC)


def validate_scopes(scopes: list[str]) -> list[str]:
    unknown = sorted(set(scopes) - TOKEN_SCOPES)
    if unknown:
        raise ValidationError(
            f"Неизвестные области прав: {', '.join(unknown)}",
            details={"unknown_scopes": unknown, "allowed": sorted(TOKEN_SCOPES)},
        )
    return sorted(set(scopes))


async def issue_token(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    name: str,
    scopes: list[str],
    expires_in_seconds: int | None = None,
) -> tuple[PersonalAccessToken, str]:
    """Выпускает токен и возвращает сырое значение: оно показывается один раз."""

    settings = get_settings()
    ttl = expires_in_seconds if expires_in_seconds is not None else settings.pat_default_ttl_seconds
    if ttl <= 0 or ttl > settings.pat_max_ttl_seconds:
        raise ValidationError(
            f"Срок действия токена должен быть от 1 до {settings.pat_max_ttl_seconds} секунд"
        )
    raw_token = generate_token(PAT_PREFIX)
    token = PersonalAccessToken(
        user_id=user_id,
        name=name,
        token_hash=hash_token(raw_token),
        scopes=validate_scopes(scopes),
        expires_at=_now() + timedelta(seconds=ttl),
    )
    session.add(token)
    await session.flush()
    return token, raw_token


async def resolve_token(session: AsyncSession, raw_token: str) -> PersonalAccessToken | None:
    """Возвращает действующий токен: не отозван и не истёк."""

    token = (
        await session.execute(
            select(PersonalAccessToken).where(
                PersonalAccessToken.token_hash == hash_token(raw_token)
            )
        )
    ).scalar_one_or_none()
    if token is None or token.revoked_at is not None:
        return None
    now = _now()
    if token.expires_at is not None and token.expires_at <= now:
        return None
    if (
        token.last_used_at is None
        or (now - token.last_used_at).total_seconds() >= LAST_USED_THROTTLE_SECONDS
    ):
        token.last_used_at = now
        await session.flush()
    return token


async def list_tokens(session: AsyncSession, *, user_id: uuid.UUID) -> list[PersonalAccessToken]:
    result = await session.execute(
        select(PersonalAccessToken)
        .where(PersonalAccessToken.user_id == user_id)
        .order_by(PersonalAccessToken.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_token(
    session: AsyncSession, *, token_id: uuid.UUID, user_id: uuid.UUID
) -> PersonalAccessToken:
    token = (
        await session.execute(
            select(PersonalAccessToken).where(
                PersonalAccessToken.id == token_id,
                PersonalAccessToken.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if token is None:
        raise NotFoundError("Токен не найден")
    if token.revoked_at is None:
        token.revoked_at = _now()
        await session.flush()
    return token


async def revoke_user_tokens(session: AsyncSession, *, user_id: uuid.UUID) -> int:
    """Отзывает все активные PAT пользователя. Возвращает число отозванных токенов."""

    now = _now()
    result = await session.execute(
        update(PersonalAccessToken)
        .where(
            PersonalAccessToken.user_id == user_id,
            PersonalAccessToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    return result.rowcount if isinstance(result, CursorResult) else 0
