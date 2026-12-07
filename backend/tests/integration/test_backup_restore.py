"""Integration-тесты бэкапа и проверенного восстановления (D11, D12).

Тесты требуют утилит Postgres: в CI они ставятся заданием backup-restore, локально
утилиты берутся из контейнера с сервером (переменная BERRY_PG_CONTAINER).
"""

from __future__ import annotations

import asyncio
import os
import stat
import uuid
from collections.abc import Iterator
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import pytest
from app.identity.models import User
from scripts import backup_restore
from scripts.backup_restore import (
    BackupError,
    PgTools,
    archive_contains_master_key,
    create_backup,
    ensure_outside_repository,
    resolve_tools,
    restore_backup,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SOURCE_DATABASE_URL = os.environ["BERRY_DATABASE_URL"]


def _tools() -> PgTools:
    """Утилиты Postgres: контейнер из окружения или утилиты в PATH."""

    container = os.environ.get(backup_restore.PG_CONTAINER_ENV)
    try:
        return resolve_tools(pg_dump=None, pg_restore=None, pg_container=container)
    except BackupError as exc:
        pytest.skip(f"утилиты Postgres недоступны: {exc}")


def _local_socket() -> bool:
    """Подключаются ли утилиты к серверу локальным сокетом контейнера."""

    return bool(os.environ.get(backup_restore.PG_CONTAINER_ENV))


@pytest.fixture
def target_database_url() -> Iterator[str]:
    """Чистая база восстановления: имя уникально, чтобы не спорить с другими прогонами."""

    name = f"berry_restore_{uuid.uuid4().hex[:12]}"
    url = SOURCE_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    yield url
    _drop_quietly(url, name)


def _drop_quietly(url: str, name: str) -> None:
    """Удаляет базу восстановления: неудача уборки тест не ломает."""

    admin_dsn = backup_restore._dsn(url).rsplit("/", 1)[0] + "/postgres"

    async def drop() -> None:
        connection = await asyncpg.connect(admin_dsn)
        try:
            await connection.execute("SET statement_timeout = '10s'")
            await connection.execute("SET lock_timeout = '10s'")
            await connection.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await connection.close()

    try:
        asyncio.run(drop())
    except Exception:
        # Уборка не должна ломать тест: база может остаться в списке.
        return


async def _seed_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    """Создаёт пользователя в исходной базе: дамп должен быть непустым."""

    async with session_factory() as session:
        user = User(username=f"backup-{uuid.uuid4().hex[:8]}", password_hash="hash")
        session.add(user)
        await session.commit()
        return str(user.id)


async def _user_ids(url: str) -> list[str]:
    """Идентификаторы пользователей в указанной базе."""

    connection = await asyncpg.connect(backup_restore._dsn(url))
    try:
        rows = await connection.fetch("SELECT id::text FROM users ORDER BY id")
        return [str(row["id"]) for row in rows]
    finally:
        await connection.close()


def _create_backup(archive: Path, *, master_key: str | None) -> backup_restore.BackupResult:
    """Снимает дамп исходной базы."""

    return create_backup(
        database_url=SOURCE_DATABASE_URL,
        output=archive,
        tools=_tools(),
        local_socket=_local_socket(),
        master_key=master_key,
    )


async def test_backup_creates_dump_with_owner_only_rights(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Дамп создаётся, файл и каталог доступны только владельцу."""

    await _seed_user(session_factory)
    archive = tmp_path / "nested" / "berry.dump"

    result = _create_backup(archive, master_key=None)

    assert result.path.exists()
    assert result.size > 0
    assert archive.read_bytes()[:5] == b"PGDMP"
    if os.name == "posix":
        assert stat.S_IMODE(archive.stat().st_mode) == 0o600
        assert stat.S_IMODE(archive.parent.stat().st_mode) == 0o700


def test_backup_refuses_path_inside_repository(tmp_path: Path) -> None:
    """Бэкап внутрь репозитория не пишется: путь запрещён."""

    target = REPOSITORY_ROOT / "backups" / "berry.dump"

    with pytest.raises(BackupError) as failure:
        ensure_outside_repository(target)

    assert "внутри репозитория" in str(failure.value)
    assert not target.exists()


async def test_backup_does_not_contain_master_key(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Мастер-ключа в дампе нет, а проверка находит его, когда он попал."""

    await _seed_user(session_factory)
    master_key = os.environ["BERRY_MASTER_KEY"]
    archive = tmp_path / "berry.dump"

    _create_backup(archive, master_key=master_key)

    assert not archive_contains_master_key(archive, _tools(), master_key)

    # Проверка не «по построению»: ключ, попавший в архив, находится.
    planted = tmp_path / "planted.dump"
    planted.write_bytes(b"PGDMP" + os.urandom(64) + master_key.encode("utf-8"))
    assert archive_contains_master_key(planted, _tools(), master_key)


async def test_restore_matches_source_database(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    target_database_url: str,
) -> None:
    """Восстановление в чистую базу совпадает с исходной по счётчикам и сумме."""

    user_id = await _seed_user(session_factory)
    archive = tmp_path / "berry.dump"
    _create_backup(archive, master_key=None)

    result = await restore_backup(
        archive=archive,
        source_url=SOURCE_DATABASE_URL,
        target_url=target_database_url,
        tools=_tools(),
        local_socket=_local_socket(),
        drop_existing=False,
    )

    assert result.divergences == ()
    assert result.revision is not None
    assert "users: 1" in result.counters
    assert await _user_ids(target_database_url) == [user_id]


async def test_restore_reports_divergence(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    target_database_url: str,
) -> None:
    """Расхождение данных после восстановления обнаруживается и печатается."""

    await _seed_user(session_factory)
    archive = tmp_path / "berry.dump"
    _create_backup(archive, master_key=None)

    # Пользователь добавлен после дампа: восстановленная база отстаёт по счётчику.
    await _seed_user(session_factory)

    result = await restore_backup(
        archive=archive,
        source_url=SOURCE_DATABASE_URL,
        target_url=target_database_url,
        tools=_tools(),
        local_socket=_local_socket(),
        drop_existing=False,
    )

    assert result.divergences
    assert any("users" in divergence for divergence in result.divergences)
