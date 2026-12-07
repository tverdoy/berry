"""Integration-тесты проверки установки на чистом сервере (D17)."""

from __future__ import annotations

import os
import uuid

import pytest
from app.core.config import Settings
from app.identity.models import User
from app.identity.passwords import hash_password
from app.tools.sandbox.daemon import DaemonStatus
from scripts import verify_install
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

SOURCE_DATABASE_URL = os.environ["BERRY_DATABASE_URL"]
# Служебная база сервера: в ней нет таблицы alembic_version.
ADMIN_DATABASE_URL = SOURCE_DATABASE_URL.rsplit("/", 1)[0] + "/postgres"
MASTER_KEY = os.environ["BERRY_MASTER_KEY"]
PASSWORD = "correct-horse-battery"


def _settings(**overrides: object) -> Settings:
    """Настройки установки с заданными отличиями от окружения."""

    return Settings(**overrides)  # type: ignore[arg-type]


async def _seed_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    """Создаёт пользователя с паролем: вход первого пользователя должен пройти."""

    username = f"install-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        session.add(User(username=username, password_hash=hash_password(PASSWORD)))
        await session.commit()
    return username


async def test_check_database_accepts_available_database() -> None:
    """Доступная база проходит проверку."""

    result = await verify_install.check_database(SOURCE_DATABASE_URL)

    assert result.ok
    assert result.name == "database"


async def test_check_database_reports_unavailable_database() -> None:
    """Недоступная база — нарушение с указанием причины."""

    result = await verify_install.check_database(
        "postgresql+asyncpg://berry:berry@localhost:59999/berry_missing"
    )

    assert not result.ok
    assert "недоступна" in result.detail


async def test_check_migrations_accepts_current_schema() -> None:
    """Схема на текущей ревизии проходит проверку."""

    result = await verify_install.check_migrations(SOURCE_DATABASE_URL)

    assert result.ok
    assert "ревизия схемы" in result.detail


async def test_check_migrations_reports_database_without_migrations() -> None:
    """База без таблицы alembic_version — нарушение с указанием ожидаемой ревизии."""

    result = await verify_install.check_migrations(ADMIN_DATABASE_URL)

    assert not result.ok
    assert "alembic_version" in result.detail


async def test_check_sandbox_daemon_reports_unreachable_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Недоступный демон песочницы — нарушение с указанием режима и причины."""

    async def unreachable(_settings: Settings) -> DaemonStatus:
        return DaemonStatus(reachable=False, error="не удалось подключиться к демону")

    monkeypatch.setattr(verify_install, "probe_sandbox_daemon", unreachable)

    result = await verify_install.check_sandbox_daemon(_settings(sandbox_docker_mode="rootless"))

    assert not result.ok
    assert "rootless" in result.detail
    assert "недоступен" in result.detail


async def test_check_sandbox_daemon_rejects_forbidden_mode_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В production корневой сокет хоста запрещён."""

    async def reachable(_settings: Settings) -> DaemonStatus:
        return DaemonStatus(reachable=True, rootless=False, version="27.0")

    monkeypatch.setattr(verify_install, "probe_sandbox_daemon", reachable)

    result = await verify_install.check_sandbox_daemon(
        _settings(environment="production", sandbox_docker_mode="local_rootful")
    )

    assert not result.ok
    assert "local_rootful" in result.detail
    assert "production" in result.detail


async def test_check_sandbox_daemon_accepts_allowed_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Разрешённый режим с доступным демоном проходит проверку."""

    async def reachable(_settings: Settings) -> DaemonStatus:
        return DaemonStatus(reachable=True, rootless=True, version="27.0")

    monkeypatch.setattr(verify_install, "probe_sandbox_daemon", reachable)

    result = await verify_install.check_sandbox_daemon(
        _settings(environment="production", sandbox_docker_mode="rootless")
    )

    assert result.ok


def test_check_master_key_requires_key() -> None:
    """Без мастер-ключа секреты не расшифруются: нарушение."""

    result = verify_install.check_master_key(_settings(master_key=None))

    assert not result.ok
    assert "мастер-ключ" in result.detail


def test_check_master_key_accepts_valid_key() -> None:
    """Заданный мастер-ключ проходит проверку."""

    result = verify_install.check_master_key(_settings(master_key=MASTER_KEY))

    assert result.ok


async def test_check_login_accepts_first_user(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Вход первого пользователя проходит по учётным данным."""

    username = await _seed_user(session_factory)

    result = await verify_install.check_login(
        database_url=SOURCE_DATABASE_URL,
        api_url=None,
        username=username,
        password=PASSWORD,
    )

    assert result.ok
    assert username in result.detail


async def test_check_login_rejects_wrong_password(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Неверный пароль — нарушение без раскрытия пароля."""

    username = await _seed_user(session_factory)

    result = await verify_install.check_login(
        database_url=SOURCE_DATABASE_URL,
        api_url=None,
        username=username,
        password="wrong-password-value",
    )

    assert not result.ok
    assert "wrong-password-value" not in result.detail


async def test_check_login_requires_password(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Без пароля проверка входа не выполняется и считается нарушением."""

    username = await _seed_user(session_factory)

    result = await verify_install.check_login(
        database_url=SOURCE_DATABASE_URL,
        api_url=None,
        username=username,
        password="",
    )

    assert not result.ok
    assert "пароль" in result.detail


async def test_run_checks_reports_failure_for_broken_database(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Нарушение по любой проверке попадает в итог процедуры."""

    await _seed_user(session_factory)
    results = await verify_install.run_checks(
        settings=_settings(master_key=MASTER_KEY),
        database_url="postgresql+asyncpg://berry:berry@localhost:59999/berry_missing",
        api_url=None,
        username="owner",
        password=PASSWORD,
        skip_login=False,
        skip_daemon=True,
    )

    failed = [result for result in results if not result.ok]
    assert failed
    assert "database" in {result.name for result in failed}
