"""Сервис пользователей: создание, поиск и аутентификация по username и паролю."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError, ConflictError, NotFoundError, ValidationError
from app.identity.models import User
from app.identity.passwords import (
    hash_password,
    hash_password_async,
    validate_password_strength,
    verify_password_async,
)

USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,63}$")

_timing_hash: str | None = None


def _timing_equalizer_hash() -> str:
    """Фиктивный хеш для выравнивания времени ответа: считается один раз."""

    global _timing_hash
    if _timing_hash is None:
        _timing_hash = hash_password("berry-timing-equalizer")
    return _timing_hash


def normalize_username(value: str) -> str:
    return value.strip().lower()


def validate_username(value: str) -> str:
    username = normalize_username(value)
    if not USERNAME_PATTERN.match(username):
        raise ValidationError(
            "Имя пользователя: 3–64 символа, латиница, цифры, точка, дефис и подчёркивание"
        )
    return username


async def get_by_username(session: AsyncSession, username: str) -> User | None:
    result = await session.execute(
        select(User).where(User.username == normalize_username(username))
    )
    return result.scalar_one_or_none()


async def get_by_id(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    return await session.get(User, user_id)


async def count_users(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(User))).scalar_one())


async def create_user(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    is_superadmin: bool = False,
) -> User:
    """Создаёт пользователя: пароль хешируется argon2id, открытый пароль не сохраняется."""

    normalized = validate_username(username)
    validate_password_strength(password)
    user = User(
        username=normalized,
        password_hash=await hash_password_async(password),
        is_active=True,
        is_superadmin=is_superadmin,
    )
    try:
        # Savepoint: конфликт откатывает только эту вставку, а не всю транзакцию запроса.
        async with session.begin_nested():
            session.add(user)
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Имя пользователя уже занято") from exc
    return user


async def authenticate(session: AsyncSession, *, username: str, password: str) -> User | None:
    """Проверяет учётные данные.

    Возвращает `None` и для несуществующего пользователя, и для неверного пароля:
    вызывающий не должен раскрывать, какое из полей неверно.
    """

    user = await get_by_username(session, username)
    if user is None or not user.is_active:
        # Проверка по фиктивному хешу: время ответа не выдаёт существование аккаунта.
        await verify_password_async(_timing_equalizer_hash(), password)
        return None
    if not await verify_password_async(user.password_hash, password):
        return None
    return user


async def change_password(
    session: AsyncSession,
    *,
    user: User,
    current_password: str,
    new_password: str,
) -> None:
    """Меняет пароль пользователя после проверки текущего пароля."""

    if not await verify_password_async(user.password_hash, current_password):
        raise AuthenticationError("Текущий пароль указан неверно")
    validate_password_strength(new_password)
    user.password_hash = await hash_password_async(new_password)
    await session.flush()


async def deactivate_user(session: AsyncSession, *, user_id: uuid.UUID) -> User:
    """Деактивирует пользователя, защищая последнего активного суперадминистратора."""

    user = (
        await session.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Пользователь не найден")
    if user.is_superadmin and user.is_active:
        # Блокируем все активные записи суперадминов, чтобы исключить гонку деактивации.
        active_superadmins = list(
            (
                await session.execute(
                    select(User.id)
                    .where(User.is_superadmin.is_(True), User.is_active.is_(True))
                    .order_by(User.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if len(active_superadmins) <= 1:
            raise ConflictError("Нельзя деактивировать последнего активного суперадминистратора")
    user.is_active = False
    await session.flush()
    return user
