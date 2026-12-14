"""Unit-тесты процедуры бэкапа: путь вне репозитория и отсутствие мастер-ключа.

Проверки не требуют базы: это правила, которые должны выполняться до обращения
к серверу, иначе копия с ключом успела бы утечь (D11).
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from pathlib import Path

import pytest
from scripts import backup_restore
from scripts.backup_restore import (
    BackupError,
    PgTools,
    archive_contains_master_key,
    ensure_outside_repository,
    master_key_candidates,
    resolve_tools,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
KEY = bytes(range(1, 33))
MASTER_KEY = KEY.hex()


def _dummy_tools() -> PgTools:
    """Утилиты без запуска: проверке ключа архив достаётся как файл."""

    return PgTools(prefix=(), dump_binary="pg_dump", restore_binary="pg_restore")


def test_backup_path_inside_repository_is_rejected() -> None:
    """Путь бэкапа внутри репозитория запрещён (D11)."""

    with pytest.raises(BackupError) as failure:
        ensure_outside_repository(REPOSITORY_ROOT / "backups" / "berry.dump")

    assert "внутри репозитория" in str(failure.value)


def test_backup_path_outside_repository_is_accepted(tmp_path: Path) -> None:
    """Путь вне репозитория принимается."""

    resolved = ensure_outside_repository(tmp_path / "berry.dump")

    assert resolved == (tmp_path / "berry.dump").resolve()


def test_master_key_candidates_cover_all_forms() -> None:
    """Ищутся сами байты ключа, его hex и base64."""

    candidates = master_key_candidates(MASTER_KEY)

    assert KEY in candidates
    assert MASTER_KEY.encode("utf-8") in candidates
    assert base64.urlsafe_b64encode(KEY) in candidates


def test_master_key_candidates_accept_base64_form() -> None:
    """Ключ, заданный в base64, тоже распознаётся."""

    encoded = base64.urlsafe_b64encode(KEY).decode("ascii")

    assert KEY in master_key_candidates(encoded)


def test_archive_scan_finds_planted_master_key(tmp_path: Path) -> None:
    """Проверка находит мастер-ключ, если он попал в архив."""

    archive = tmp_path / "planted.dump"
    archive.write_bytes(b"PGDMP" + os.urandom(32) + MASTER_KEY.encode("utf-8"))

    assert archive_contains_master_key(archive, _dummy_tools(), MASTER_KEY)


def test_resolve_tools_uses_container_prefix() -> None:
    """С контейнером утилиты выполняются через docker exec."""

    tools = resolve_tools(pg_dump=None, pg_restore=None, pg_container="berry-postgres-1")

    assert tools.dump() == ["docker", "exec", "-i", "berry-postgres-1", "pg_dump"]
    assert tools.restore("--file=-") == [
        "docker",
        "exec",
        "-i",
        "berry-postgres-1",
        "pg_restore",
        "--file=-",
    ]


def test_resolve_tools_reports_missing_utilities(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без утилит Postgres процедура объясняет, что делать оператору."""

    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(BackupError) as failure:
        resolve_tools(pg_dump=None, pg_restore=None, pg_container=None)

    message = str(failure.value)
    assert "pg_dump" in message
    assert "--pg-container" in message


def test_backup_command_fails_for_path_inside_repository(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Команда backup возвращает ненулевой код и не создаёт файл."""

    target = REPOSITORY_ROOT / "backups" / "berry.dump"
    monkeypatch.setattr(backup_restore, "resolve_tools", lambda **_kwargs: _dummy_tools())
    args = backup_restore._build_parser().parse_args(["backup", "--output", str(target)])

    code = asyncio.run(backup_restore._run_backup(args))

    assert code == 1
    assert "внутри репозитория" in capsys.readouterr().err
    assert not target.exists()
