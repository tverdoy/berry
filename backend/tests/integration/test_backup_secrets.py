"""Секреты не попадают в бэкап, в вывод процедуры бэкапа и в текст ошибок восстановления.

Проверяются три канала утечки: дамп базы, вывод процедуры бэкапа и сообщение об ошибке
восстановления. Значения для проверки — мастер-ключ установки и расшифрованные секреты
(ключ провайдера, токен репозитория).

Тесты требуют утилит Postgres: локально они берутся из контейнера с сервером
(переменная BERRY_PG_CONTAINER), в CI их ставит задание backup-restore.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import pytest
from app.agent.models import ModelProvider
from app.agent.providers import provider_aad
from app.core.crypto import build_secret_aad, encrypt_secret, mask_secret
from app.identity.models import Project, User, Workspace
from app.tools.models import ProjectRepository
from app.tools.sandbox.git import repository_aad
from scripts import backup_restore
from scripts.backup_restore import (
    BackupError,
    PgTools,
    archive_contains_master_key,
    create_backup,
    resolve_tools,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

SOURCE_DATABASE_URL = os.environ["BERRY_DATABASE_URL"]

# Открытые значения секретов: в базе лежат только их зашифрованные значения.
PROVIDER_KEY = "sk-phase8-provider-key-4f3a9c2b"
PROVIDER_PROXY_PASSWORD = "proxy-phase8-secret-pass-9d1e4a"
PROVIDER_PROXY_URL = f"socks5://proxyuser:{PROVIDER_PROXY_PASSWORD}@127.0.0.1:1080"
REPOSITORY_TOKEN = "ghp-phase8-repository-token-8b2d1e6f"
SECRET_PLAINTEXTS = (
    PROVIDER_KEY,
    PROVIDER_PROXY_PASSWORD,
    PROVIDER_PROXY_URL,
    REPOSITORY_TOKEN,
)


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


def _contains_plaintext(archive: Path, tools: PgTools, values: Sequence[str]) -> bool:
    """Ищет значения в байтах архива и в распакованном SQL из архива.

    Дамп сжат, поэтому поиск только по байтам файла ничего не доказывает: значение
    ищется и в распакованном SQL, как это делает проверка мастер-ключа.
    """

    candidates = tuple(value.encode("utf-8") for value in values)
    if backup_restore._scan_chunks(backup_restore._file_chunks(archive), candidates):
        return True
    return backup_restore._scan_chunks(backup_restore._sql_chunks(tools, archive), candidates)


def _assert_secret_absent(text: str, values: Sequence[str]) -> None:
    """В тексте нет открытых значений секретов и ни одной формы мастер-ключа."""

    raw = text.encode("utf-8", errors="replace")
    for value in values:
        assert value not in text, value
    for candidate in backup_restore.master_key_candidates(os.environ["BERRY_MASTER_KEY"]):
        assert candidate not in raw, "мастер-ключ попал в вывод"


def _backup_arguments(*arguments: str) -> list[str]:
    """Аргументы команды: контейнер с утилитами добавляется, если он задан."""

    command = list(arguments)
    container = os.environ.get(backup_restore.PG_CONTAINER_ENV)
    if container:
        command += ["--pg-container", container]
    return command


async def _seed_secrets(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str, str]:
    """Кладёт в базу workspace, проект и зашифрованные секреты провайдера и репозитория."""

    provider_id = uuid.uuid4()
    repository_id = uuid.uuid4()
    provider_envelope = encrypt_secret(PROVIDER_KEY, aad=provider_aad(provider_id))
    repository_envelope = encrypt_secret(REPOSITORY_TOKEN, aad=repository_aad(repository_id))
    async with session_factory() as session:
        user = User(username=f"phase8-{uuid.uuid4().hex[:8]}", password_hash="hash")
        session.add(user)
        await session.flush()
        workspace = Workspace(
            name="Acme",
            slug=f"acme-{uuid.uuid4().hex[:8]}",
            created_by=user.id,
        )
        session.add(workspace)
        await session.flush()
        project = Project(workspace_id=workspace.id, name="Product", visibility="workspace")
        session.add(project)
        await session.flush()
        proxy_envelope = encrypt_secret(
            PROVIDER_PROXY_URL,
            aad=build_secret_aad(
                workspace_id=workspace.id,
                project_id=None,
                entity_type="model_provider_proxy",
                entity_id=provider_id,
            ),
        )
        session.add(
            ModelProvider(
                id=provider_id,
                workspace_id=workspace.id,
                name="phase8-provider",
                type="openai_compatible",
                base_url="https://api.example.com/v1",
                encrypted_key=provider_envelope,
                key_mask=mask_secret(PROVIDER_KEY),
                encrypted_proxy_url=proxy_envelope,
                proxy_url_mask="socks5://proxyuser:********@127.0.0.1:1080",
                enabled=True,
            )
        )
        session.add(
            ProjectRepository(
                id=repository_id,
                project_id=project.id,
                url="https://git.example.com/acme/product.git",
                default_branch="main",
                encrypted_token=repository_envelope,
                token_mask=mask_secret(REPOSITORY_TOKEN),
            )
        )
        await session.commit()
    return provider_envelope, proxy_envelope, repository_envelope


async def _drop_database(url: str) -> None:
    """Удаляет базу восстановления: уборка не должна ломать тест."""

    name = backup_restore._database_name(url)
    connection = await asyncpg.connect(backup_restore._admin_dsn(url))
    try:
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            name,
        )
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}"')
    except Exception:
        # База может остаться в списке: тест от этого не зависит.
        return
    finally:
        await connection.close()


async def test_backup_archive_contains_no_master_key_and_only_encrypted_secrets(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """В дампе нет мастер-ключа и открытых значений секретов, а шифротекст есть."""

    envelopes = await _seed_secrets(session_factory)
    archive = tmp_path / "berry.dump"
    master_key = os.environ["BERRY_MASTER_KEY"]

    result = create_backup(
        database_url=SOURCE_DATABASE_URL,
        output=archive,
        tools=_tools(),
        local_socket=_local_socket(),
        master_key=master_key,
    )

    assert result.master_key_checked
    assert not archive_contains_master_key(archive, _tools(), master_key)
    assert not _contains_plaintext(archive, _tools(), SECRET_PLAINTEXTS)
    # Проверка не "по построению": зашифрованные значения в дампе есть.
    assert _contains_plaintext(archive, _tools(), envelopes)


async def test_backup_procedure_output_contains_no_secrets(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Вывод процедуры бэкапа не содержит мастер-ключ и открытые значения секретов."""

    await _seed_secrets(session_factory)
    archive = tmp_path / "cli.dump"
    args = backup_restore._build_parser().parse_args(
        _backup_arguments(
            "backup",
            "--output",
            str(archive),
            "--database-url",
            SOURCE_DATABASE_URL,
        )
    )

    code = await backup_restore._run_backup(args)

    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert archive.exists()
    _assert_secret_absent(captured.out + captured.err, SECRET_PLAINTEXTS)


async def test_restore_error_text_contains_no_secrets(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Текст ошибки восстановления не содержит мастер-ключ и открытые значения секретов."""

    await _seed_secrets(session_factory)
    broken = tmp_path / "broken.dump"
    broken.write_bytes(b"PGDMP" + os.urandom(64))
    target_url = (
        SOURCE_DATABASE_URL.rsplit("/", 1)[0] + f"/berry_phase8_secret_{uuid.uuid4().hex[:8]}"
    )
    args = backup_restore._build_parser().parse_args(
        _backup_arguments(
            "restore",
            "--backup",
            str(broken),
            "--source-database-url",
            SOURCE_DATABASE_URL,
            "--target-database-url",
            target_url,
        )
    )

    try:
        code = await backup_restore._run_restore(args)
    finally:
        await _drop_database(target_url)

    captured = capsys.readouterr()
    assert code == 1
    assert "ПРОВЕРКА ВОССТАНОВЛЕНИЯ НЕ ПРОЙДЕНА" in captured.err
    _assert_secret_absent(captured.out + captured.err, SECRET_PLAINTEXTS)


async def test_restore_divergence_report_contains_no_secrets(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Отчёт о расхождениях после восстановления не содержит секретов."""

    await _seed_secrets(session_factory)
    archive = tmp_path / "berry.dump"
    create_backup(
        database_url=SOURCE_DATABASE_URL,
        output=archive,
        tools=_tools(),
        local_socket=_local_socket(),
        master_key=os.environ["BERRY_MASTER_KEY"],
    )
    # Пользователь добавлен после дампа: восстановленная база отстаёт по счётчику.
    async with session_factory() as session:
        session.add(User(username=f"phase8-late-{uuid.uuid4().hex[:8]}", password_hash="hash"))
        await session.commit()

    target_url = (
        SOURCE_DATABASE_URL.rsplit("/", 1)[0] + f"/berry_phase8_secret_{uuid.uuid4().hex[:8]}"
    )
    args = backup_restore._build_parser().parse_args(
        _backup_arguments(
            "restore",
            "--backup",
            str(archive),
            "--source-database-url",
            SOURCE_DATABASE_URL,
            "--target-database-url",
            target_url,
        )
    )

    try:
        code = await backup_restore._run_restore(args)
    finally:
        await _drop_database(target_url)

    captured = capsys.readouterr()
    assert code == 1
    assert "users" in captured.err
    _assert_secret_absent(captured.out + captured.err, SECRET_PLAINTEXTS)
