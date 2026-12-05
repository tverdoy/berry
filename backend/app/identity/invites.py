"""Приглашения в workspace: ограниченный срок и одно использование."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.identity.models import Invite, Membership, User
from app.identity.roles import Role
from app.identity.secrets import generate_token, hash_token

STATUS_PENDING = "pending"
STATUS_USED = "used"
STATUS_REVOKED = "revoked"
STATUS_EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class InviteStatus:
    status: str
    invite: Invite


def _now() -> datetime:
    return datetime.now(UTC)


def invite_status(invite: Invite, *, now: datetime | None = None) -> str:
    moment = now or _now()
    if invite.used_at is not None:
        return STATUS_USED
    if invite.revoked_at is not None:
        return STATUS_REVOKED
    if invite.expires_at <= moment:
        return STATUS_EXPIRED
    return STATUS_PENDING


async def issue_invite(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    role: Role,
    created_by: uuid.UUID,
    ttl_seconds: int | None = None,
) -> tuple[Invite, str]:
    """Выпускает приглашение и возвращает сырой токен: он показывается один раз."""

    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.invite_ttl_seconds
    raw_token = generate_token()
    invite = Invite(
        workspace_id=workspace_id,
        role=role.value,
        token_hash=hash_token(raw_token),
        created_by=created_by,
        expires_at=_now() + timedelta(seconds=ttl),
    )
    session.add(invite)
    await session.flush()
    return invite, raw_token


async def get_invite_by_token(session: AsyncSession, raw_token: str) -> Invite | None:
    result = await session.execute(select(Invite).where(Invite.token_hash == hash_token(raw_token)))
    return result.scalar_one_or_none()


async def list_invites(session: AsyncSession, *, workspace_id: uuid.UUID) -> list[Invite]:
    result = await session.execute(
        select(Invite).where(Invite.workspace_id == workspace_id).order_by(Invite.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_invite(
    session: AsyncSession, *, invite_id: uuid.UUID, workspace_id: uuid.UUID
) -> Invite:
    invite = (
        await session.execute(
            select(Invite).where(Invite.id == invite_id, Invite.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if invite is None:
        raise NotFoundError("Приглашение не найдено")
    now = _now()
    result = await session.execute(
        update(Invite)
        .where(
            Invite.id == invite_id,
            Invite.workspace_id == workspace_id,
            Invite.used_at.is_(None),
            Invite.revoked_at.is_(None),
            Invite.expires_at > now,
        )
        .values(revoked_at=now)
    )
    if not isinstance(result, CursorResult) or result.rowcount != 1:
        raise ConflictError("Приглашение уже использовано, отозвано или просрочено")
    invite.revoked_at = now
    await session.flush()
    return invite


async def accept_invite(session: AsyncSession, *, invite: Invite, user: User) -> Membership:
    """Принимает приглашение: создаёт членство и помечает приглашение использованным."""

    status = invite_status(invite)
    if status == STATUS_USED:
        raise ConflictError("Приглашение уже использовано")
    if status == STATUS_REVOKED:
        raise ConflictError("Приглашение отозвано")
    if status == STATUS_EXPIRED:
        raise ValidationError("Срок действия приглашения истёк")

    existing = (
        await session.execute(
            select(Membership).where(
                Membership.workspace_id == invite.workspace_id, Membership.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("Пользователь уже состоит в этом workspace")

    # Приглашение забирается одним условным UPDATE: параллельный запрос блокируется на
    # строке и получает rowcount 0, поэтому приглашение используется ровно один раз.
    now = _now()
    claimed = await session.execute(
        update(Invite)
        .where(
            Invite.id == invite.id,
            Invite.used_at.is_(None),
            Invite.revoked_at.is_(None),
            Invite.expires_at > now,
        )
        .values(used_at=now, used_by=user.id)
    )
    if not isinstance(claimed, CursorResult) or claimed.rowcount != 1:
        raise ConflictError("Приглашение уже использовано")
    invite.used_at = now
    invite.used_by = user.id

    membership = Membership(
        workspace_id=invite.workspace_id,
        user_id=user.id,
        role=invite.role,
    )
    session.add(membership)
    await session.flush()
    return membership
