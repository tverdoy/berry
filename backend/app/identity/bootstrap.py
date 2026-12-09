"""Bootstrap первого пользователя и закрытая регистрация по приглашению."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, PermissionDeniedError
from app.identity.invites import accept_invite, get_invite_by_token
from app.identity.models import Invite, Membership, User, Workspace
from app.identity.roles import Role
from app.identity.users import count_users, create_user
from app.identity.workspaces import create_workspace

# Сериализует одновременные попытки bootstrap: первый пользователь создаётся ровно один раз.
BOOTSTRAP_LOCK_KEY = 0x6265727279626F6F


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    user: User
    workspace: Workspace
    membership: Membership


@dataclass(frozen=True, slots=True)
class RegistrationResult:
    user: User
    membership: Membership
    invite: Invite


async def bootstrap(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    workspace_name: str,
) -> BootstrapResult:
    """Создаёт первого пользователя установки и его workspace с ролью owner."""

    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": BOOTSTRAP_LOCK_KEY})
    if await count_users(session) > 0:
        raise ConflictError("Установка уже инициализирована: bootstrap недоступен")

    user = await create_user(session, username=username, password=password, is_superadmin=True)
    workspace = await create_workspace(session, name=workspace_name, created_by=user.id)
    membership = (
        await session.execute(
            select(Membership).where(
                Membership.workspace_id == workspace.id, Membership.user_id == user.id
            )
        )
    ).scalar_one()
    return BootstrapResult(user=user, workspace=workspace, membership=membership)


async def register_with_invite(
    session: AsyncSession, *, invite_token: str, username: str, password: str
) -> RegistrationResult:
    """Регистрация только по валидному приглашению."""

    if not invite_token:
        raise PermissionDeniedError("Регистрация возможна только по приглашению")

    invite = await get_invite_by_token(session, invite_token)
    if invite is None:
        raise PermissionDeniedError("Приглашение не найдено")

    existing = await count_users(session)
    user = await create_user(session, username=username, password=password)
    membership = await accept_invite(session, invite=invite, user=user)
    if existing == 0:  # pragma: no cover - приглашение не может существовать на пустой установке
        raise ConflictError("Установка не инициализирована")
    return RegistrationResult(user=user, membership=membership, invite=invite)


async def registration_is_open(session: AsyncSession) -> bool:
    """Bootstrap доступен, пока в системе нет ни одного пользователя."""

    return await count_users(session) == 0


async def users_exist(session: AsyncSession) -> bool:
    result = await session.execute(select(func.count()).select_from(User))
    return int(result.scalar_one()) > 0


__all__ = [
    "BootstrapResult",
    "RegistrationResult",
    "Role",
    "bootstrap",
    "register_with_invite",
    "registration_is_open",
    "users_exist",
]
