"""Резервное копирование и проверенное восстановление установки v2 (D14, 10.3).

Ключевые гарантии v2:
- Пароль БД никогда не попадает в argv (`ps`): передаётся через временный `PGPASSFILE` (`0600`).
- Бэкап снимается в согласованной транзакции `REPEATABLE READ READ ONLY` с
  `pg_export_snapshot()` и одновременным расчётом O(1) контрольных сумм
  `bit_xor(hashtextextended(t::text, 0))` по всем пользовательским таблицам.
- Валидация архива (проверка отсутствия мастер-ключа и контрольная сумма SHA-256)
  выполняется до атомарного `os.replace(temporary, destination)`.
- Рядом с дампом записывается sidecar-манифест (`<backup>.manifest.json`, права `0600`),
  позволяющий выполнять DR-восстановление и сверку без живой исходной БД.
- Защита от перезаписи рабочей БД: `target == source` отклоняется с `BackupError`.
- Итог бэкапа и проверки восстановления фиксируется в `ops_backup_runs` в отдельной
  транзакции (с обратной совместимостью по `BERRY_BACKUP_STATE_PATH`).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import asyncpg  # type: ignore[import-untyped]
from app.core.config import get_settings
from app.observability.backup_state import bump_restore_check_failures, write_state
from app.observability.metrics import (
    record_backup_success,
    record_restore_check_failure,
    record_restore_check_success,
)
from sqlalchemy.engine import make_url

BACKEND_DIR: Final = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT: Final = BACKEND_DIR.parent

# Таблицы, исключаемые из снимка (служебные и дочерние партиции events).
_PARTITION_PATTERN: Final = re.compile(r"^events_(default|audit|metrics)(_\d{4}_\d{2})?$")
_EXCLUDED_TABLES: Final = frozenset({"alembic_version", "ops_backup_runs"})

# Счётчики состояния (совместимость с ранними тестами).
STATE_TABLES: Final[tuple[tuple[str, str], ...]] = (
    ("users", "id::text"),
    ("workspaces", "id::text"),
    ("projects", "id::text"),
    ("tasks", "id::text || '|' || status"),
    ("task_steps", "id::text || '|' || status"),
    ("approvals", "id::text || '|' || status"),
)

DATABASE_NAME_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
BACKUP_FILE_MODE: Final = 0o600
BACKUP_DIR_MODE: Final = 0o700
PG_CONTAINER_ENV: Final = "BERRY_PG_CONTAINER"
MIN_SECRET_MATCH_LENGTH: Final = 16
CHUNK_SIZE: Final = 1024 * 1024


class BackupError(RuntimeError):
    """Ошибка процедуры обслуживания: текст ошибки не содержит секретов."""


@dataclass(frozen=True, slots=True)
class PgTools:
    """Команды утилит Postgres: локальные или внутри контейнера с сервером."""

    prefix: tuple[str, ...]
    dump_binary: str
    restore_binary: str

    def dump(self, *arguments: str) -> list[str]:
        return [*self.prefix, self.dump_binary, *arguments]

    def restore(self, *arguments: str) -> list[str]:
        return [*self.prefix, self.restore_binary, *arguments]


@dataclass(frozen=True, slots=True)
class PgTarget:
    """Параметры подключения pg-утилит без пароля в argv."""

    user: str
    database: str
    host: str | None = None
    port: int | None = None
    password: str | None = None
    dsn: str | None = None


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Итог бэкапа: файл, размер, длительность, манифест и результат проверки ключа."""

    path: Path
    size: int
    duration: float
    master_key_checked: bool
    manifest_path: Path | None = None
    archive_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """Итог восстановления: расхождения, сводка по счётчикам и ревизия."""

    divergences: tuple[str, ...]
    counters: tuple[str, ...]
    revision: str | None


def repository_root() -> Path:
    """Корень репозитория: ближайший каталог с .git (файл или каталог)."""

    start = Path(__file__).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return REPOSITORY_ROOT


def ensure_outside_repository(path: Path) -> Path:
    """Проверяет, что путь бэкапа вне репозитория, и возвращает абсолютный путь."""

    resolved = path.expanduser().resolve()
    root = repository_root()
    if resolved == root or root in resolved.parents:
        raise BackupError(
            f"целевой путь {resolved} находится внутри репозитория {root}: "
            "бэкап хранят вне репозитория"
        )
    return resolved


def ensure_distinct_databases(source_url: str | None, target_url: str) -> None:
    """Запрещает восстановление поверх исходной рабочей базы (`target == source`)."""

    if not source_url:
        return
    src = make_url(source_url)
    dst = make_url(target_url)
    src_key = ((src.host or "localhost").lower(), src.port or 5432, src.database or "")
    dst_key = ((dst.host or "localhost").lower(), dst.port or 5432, dst.database or "")
    if src_key == dst_key:
        raise BackupError(
            f"целевая база {dst_key[2]!r} совпадает с исходной ({dst_key[0]}:{dst_key[1]}): "
            "восстановление в исходную базу запрещено"
        )


def resolve_tools(
    *, pg_dump: str | None, pg_restore: str | None, pg_container: str | None
) -> PgTools:
    """Находит утилиты Postgres: в PATH, по явному пути или внутри контейнера."""

    if pg_container:
        return PgTools(
            prefix=("docker", "exec", "-i", pg_container),
            dump_binary="pg_dump",
            restore_binary="pg_restore",
        )
    dump = pg_dump or shutil.which("pg_dump")
    restore = pg_restore or shutil.which("pg_restore")
    if dump is None or restore is None:
        missing = [
            name for name, value in (("pg_dump", dump), ("pg_restore", restore)) if value is None
        ]
        raise BackupError(
            "утилиты Postgres не найдены в PATH: "
            + ", ".join(missing)
            + "; укажите их путями (--pg-dump, --pg-restore) или контейнером (--pg-container)"
        )
    return PgTools(prefix=(), dump_binary=dump, restore_binary=restore)


def pg_target(url: str, *, local_socket: bool) -> PgTarget:
    """Описывает базу для pg-утилит: пароль хранится отдельно для PGPASSFILE, не в argv."""

    parsed = make_url(url)
    user = parsed.username or "postgres"
    database = parsed.database or user
    if not DATABASE_NAME_PATTERN.match(database):
        raise BackupError(f"имя базы {database!r} содержит недопустимые символы")
    if local_socket:
        return PgTarget(user=user, database=database, host=None, port=None, password=None, dsn=None)
    return PgTarget(
        user=user,
        database=database,
        host=parsed.host or "localhost",
        port=parsed.port or 5432,
        password=parsed.password,
        dsn=None,
    )


def _connection_arguments(target: PgTarget) -> list[str]:
    """Аргументы подключения pg-утилиты: никогда не содержат пароль."""

    args: list[str] = ["-U", target.user, "-d", target.database]
    if target.host:
        args.extend(["-h", target.host])
    if target.port:
        args.extend(["-p", str(target.port)])
    return args


def _escape_pgpass(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _format_pgpass_line(target: PgTarget) -> str:
    host = _escape_pgpass(target.host or "*")
    port = str(target.port or "*")
    database = _escape_pgpass(target.database)
    user = _escape_pgpass(target.user)
    password = _escape_pgpass(target.password or "")
    return f"{host}:{port}:{database}:{user}:{password}\n"


@contextlib.contextmanager
def _pgpass_env(target: PgTarget) -> Iterator[dict[str, str]]:
    """Создаёт временный PGPASSFILE с правами 0600 на время вызова pg_dump/pg_restore."""

    env = dict(os.environ)
    if not target.password:
        yield env
        return
    fd, raw_path = tempfile.mkstemp(prefix="berry-pgpass-", suffix=".conf")
    path = Path(raw_path)
    try:
        try:
            os.chmod(path, BACKUP_FILE_MODE)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_format_pgpass_line(target))
        env["PGPASSFILE"] = str(path)
        yield env
    finally:
        path.unlink(missing_ok=True)


def manifest_path_for(archive: Path) -> Path:
    """Путь sidecar-манифеста рядом с файлом дампа."""

    return archive.with_name(archive.name + ".manifest.json")


def compute_file_sha256(path: Path) -> str:
    """Вычисляет потоковый SHA-256 файла без загрузки целиком в RAM."""

    digest = hashlib.sha256()
    for chunk in _file_chunks(path):
        digest.update(chunk)
    return digest.hexdigest()


def master_key_candidates(raw: str) -> tuple[bytes, ...]:
    """Формы мастер-ключа, которых не должно быть в дампе."""

    candidate = raw.strip()
    forms: set[bytes] = {candidate.encode("utf-8")}
    key = b""
    try:
        decoded = bytes.fromhex(candidate)
    except ValueError:
        decoded = b""
    if len(decoded) == 32:
        key = decoded
    else:
        for decoder in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                decoded = decoder(candidate + "=" * (-len(candidate) % 4))
            except (ValueError, TypeError):
                continue
            if len(decoded) == 32:
                key = decoded
                break
    if key:
        forms.add(key)
        forms.add(key.hex().encode("utf-8"))
        forms.add(base64.urlsafe_b64encode(key))
        forms.add(base64.b64encode(key))
    return tuple(form for form in forms if len(form) >= MIN_SECRET_MATCH_LENGTH)


def _scan_chunks(chunks: Iterator[bytes], candidates: Sequence[bytes]) -> bool:
    if not candidates:
        return False
    overlap = max(len(candidate) for candidate in candidates) - 1
    tail = b""
    for chunk in chunks:
        window = tail + chunk
        if any(candidate in window for candidate in candidates):
            return True
        tail = window[-overlap:] if overlap else b""
    return False


def _file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                return
            yield chunk


def _sql_chunks(tools: PgTools, archive: Path) -> Iterator[bytes]:
    with archive.open("rb") as handle:
        process = subprocess.Popen(  # noqa: S603 - команда pg_restore из настроек оператора
            tools.restore("--file=-"),
            stdin=handle,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout = process.stdout
        if stdout is None:  # pragma: no cover
            raise BackupError("pg_restore не вернул поток вывода")
        try:
            while True:
                chunk = stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            stdout.close()
            stderr = process.stderr.read() if process.stderr is not None else b""
            code = process.wait()
    if code != 0:
        raise BackupError(
            f"pg_restore не распаковал архив: {_tail(stderr.decode('utf-8', errors='replace'))}"
        )


def _collect_master_keys(master_key: str | None, master_keys: str | None = None) -> tuple[str, ...]:
    """Собирает все активные и архивные мастер-ключи (`BERRY_MASTER_KEY` + `BERRY_MASTER_KEYS`)."""

    found: list[str] = []
    if master_key and master_key.strip():
        found.append(master_key.strip())
    if master_keys and master_keys.strip():
        for entry in master_keys.split(","):
            entry = entry.strip()
            if not entry:
                continue
            _, sep, key_part = entry.partition(":")
            candidate = (key_part if sep else entry).strip()
            if candidate and candidate not in found:
                found.append(candidate)
    return tuple(found)


def archive_contains_master_key(archive: Path, tools: PgTools, raw_key: str) -> bool:
    """Проверяет, что мастер-ключа нет ни в архиве, ни в распакованном SQL."""

    candidates = master_key_candidates(raw_key)
    if not candidates:
        return False
    if _scan_chunks(_file_chunks(archive), candidates):
        return True
    return _scan_chunks(_sql_chunks(tools, archive), candidates)


def archive_contains_any_master_key(archive: Path, tools: PgTools, raw_keys: Sequence[str]) -> bool:
    """Проверяет отсутствие всех ключей keyring (v1 и v2) в архиве и SQL."""

    candidates: list[bytes] = []
    for raw_key in raw_keys:
        for form in master_key_candidates(raw_key):
            if form not in candidates:
                candidates.append(form)
    if not candidates:
        return False
    if _scan_chunks(_file_chunks(archive), candidates):
        return True
    return _scan_chunks(_sql_chunks(tools, archive), candidates)


def _tail(text: str, limit: int = 3) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return " | ".join(lines[-limit:])


def _describe_mode(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def _prepare_backup_directory(directory: Path) -> None:
    if directory.exists():
        return
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, BACKUP_DIR_MODE)


def _write_manifest(path: Path, payload: dict[str, object]) -> None:
    """Атомарно записывает sidecar-манифест через `mkstemp` (`O_EXCL` + `0600`)."""

    descriptor, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".partial", dir=str(path.parent)
    )
    temporary = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        with contextlib.suppress(OSError):
            os.chmod(temporary, BACKUP_FILE_MODE)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def read_manifest(path: Path) -> dict[str, object]:
    """Читает и валидирует структуру sidecar-манифеста."""

    if not path.exists():
        raise BackupError(f"манифест бэкапа не найден: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"некорректный манифест {path}: {exc}") from exc
    if not isinstance(data, dict) or "tables" not in data:
        raise BackupError(f"манифест {path} не содержит секцию tables")
    return data


async def _snapshot_all_tables_on_connection(
    connection: asyncpg.Connection,
) -> dict[str, dict[str, object]]:
    """O(1) по памяти контрольные суммы `bit_xor(hashtextextended(t::text, 0))` по всем таблицам."""

    rows = await connection.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    )
    snapshot: dict[str, dict[str, object]] = {}
    for row in rows:
        table = str(row["tablename"])
        if table in _EXCLUDED_TABLES or _PARTITION_PATTERN.match(table):
            continue
        if not DATABASE_NAME_PATTERN.match(table):
            continue
        query = (
            "SELECT count(*) AS cnt, "  # noqa: S608 - таблица из каталога pg_tables
            "coalesce(bit_xor(hashtextextended(t::text, 0)), 0) AS xor_hash "
            f'FROM "{table}" AS t'
        )
        rec = await connection.fetchrow(query)
        snapshot[table] = {
            "count": int(rec["cnt"] or 0),
            "checksum": str(rec["xor_hash"] or 0),
        }
    return snapshot


async def state_snapshot(url: str) -> dict[str, dict[str, object]]:
    """Согласованный снимок всех пользовательских таблиц (REPEATABLE READ READ ONLY)."""

    connection = await asyncpg.connect(_dsn(url))
    try:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await _snapshot_all_tables_on_connection(connection)
    finally:
        await connection.close()


def _run_pg_dump_to_temp(
    *,
    tools: PgTools,
    target: PgTarget,
    directory: Path,
    prefix: str,
    snapshot_id: str | None = None,
) -> Path:
    extra = ["--snapshot", snapshot_id] if snapshot_id else []
    command = tools.dump(*_connection_arguments(target), "-Fc", "--no-password", *extra)
    descriptor, tmp_name = tempfile.mkstemp(
        prefix=f".{prefix}.", suffix=".partial", dir=str(directory)
    )
    temporary = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle, _pgpass_env(target) as env:
            process = subprocess.run(  # noqa: S603 - команда pg_dump из настроек оператора
                command,
                stdout=handle,
                stderr=subprocess.PIPE,
                env=env,
                check=False,
            )
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if process.returncode != 0:
        temporary.unlink(missing_ok=True)
        raise BackupError(
            f"pg_dump завершился с кодом {process.returncode}: "
            f"{_tail(process.stderr.decode('utf-8', errors='replace'))}"
        )
    return temporary


def create_backup(
    *,
    database_url: str,
    output: Path,
    tools: PgTools,
    local_socket: bool,
    master_key: str | None,
    master_keys: str | None = None,
    snapshot_id: str | None = None,
    tables_snapshot: dict[str, dict[str, object]] | None = None,
    schema_revision: str | None = None,
) -> BackupResult:
    """Снимает дамп базы, валидирует ДО `os.replace` и записывает sidecar-манифест."""

    destination = ensure_outside_repository(output)
    _prepare_backup_directory(destination.parent)
    target = pg_target(database_url, local_socket=local_socket)

    started = time.monotonic()
    temporary = _run_pg_dump_to_temp(
        tools=tools,
        target=target,
        directory=destination.parent,
        prefix=destination.name,
        snapshot_id=snapshot_id,
    )

    # Валидация выполняется ДО атомарной замены destination: битый или утёкший дамп
    # никогда не перезапишет предыдущую исправную копию (проверяются и v1, и v2 keyring).
    keys_to_check = _collect_master_keys(master_key, master_keys)
    checked = False
    if keys_to_check:
        checked = True
        if archive_contains_any_master_key(temporary, tools, keys_to_check):
            temporary.unlink(missing_ok=True)
            raise BackupError("мастер-ключ найден в дампе: файл удалён, копию проверьте отдельно")

    archive_sha256 = compute_file_sha256(temporary)
    with contextlib.suppress(OSError):
        os.chmod(temporary, BACKUP_FILE_MODE)
    os.replace(temporary, destination)
    duration = time.monotonic() - started

    manifest_file: Path | None = None
    if tables_snapshot is not None:
        manifest_file = manifest_path_for(destination)
        _write_manifest(
            manifest_file,
            {
                "version": 2,
                "created_at": datetime.now(UTC).isoformat(),
                "schema_revision": schema_revision,
                "archive_name": destination.name,
                "archive_sha256": archive_sha256,
                "tables": tables_snapshot,
            },
        )

    return BackupResult(
        path=destination,
        size=destination.stat().st_size,
        duration=duration,
        master_key_checked=checked,
        manifest_path=manifest_file,
        archive_sha256=archive_sha256,
    )


async def create_consistent_backup(
    *,
    database_url: str,
    output: Path,
    tools: PgTools,
    local_socket: bool,
    master_key: str | None,
    master_keys: str | None = None,
) -> BackupResult:
    """Снимает дамп и sidecar-манифест в REPEATABLE READ + pg_export_snapshot()."""

    connection = await asyncpg.connect(_dsn(database_url))
    try:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            snapshot_id = str(await connection.fetchval("SELECT pg_export_snapshot()"))
            revision = await connection.fetchval("SELECT version_num FROM alembic_version LIMIT 1")
            tables = await _snapshot_all_tables_on_connection(connection)
            # pg_dump выполняется в отдельном потоке, пока snapshot-транзакция открыта.
            return await asyncio.to_thread(
                create_backup,
                database_url=database_url,
                output=output,
                tools=tools,
                local_socket=local_socket,
                master_key=master_key,
                master_keys=master_keys,
                snapshot_id=snapshot_id,
                tables_snapshot=tables,
                schema_revision=str(revision) if revision else None,
            )
    finally:
        await connection.close()


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres://", "postgresql://"
    )


def _admin_dsn(url: str) -> str:
    parsed = make_url(url)
    return _dsn(parsed.set(database="postgres").render_as_string(hide_password=False))


def _database_name(url: str) -> str:
    database = make_url(url).database or ""
    if not DATABASE_NAME_PATTERN.match(database):
        raise BackupError(f"имя базы {database!r} содержит недопустимые символы")
    return database


async def create_database(url: str, *, drop_existing: bool) -> str:
    database = _database_name(url)
    connection = await asyncpg.connect(_admin_dsn(url))
    try:
        await connection.execute("SET lock_timeout = '120s'")
        await connection.execute("SET statement_timeout = '300s'")
        if drop_existing:
            await connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                database,
            )
            await connection.execute(f'DROP DATABASE IF EXISTS "{database}"')
        await connection.execute(f'CREATE DATABASE "{database}"')
    except Exception as exc:
        raise BackupError(
            f"чистую базу {database} создать не удалось: {type(exc).__name__}"
        ) from exc
    finally:
        await connection.close()
    return database


async def drop_database(url: str) -> None:
    database = _database_name(url)
    connection = await asyncpg.connect(_admin_dsn(url))
    try:
        await connection.execute("SET lock_timeout = '120s'")
        await connection.execute("SET statement_timeout = '300s'")
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            database,
        )
        await connection.execute(f'DROP DATABASE IF EXISTS "{database}"')
    except Exception as exc:
        raise BackupError(f"базу {database} удалить не удалось: {type(exc).__name__}") from exc
    finally:
        await connection.close()


def compare_snapshots(
    before: dict[str, dict[str, object]],
    after: dict[str, dict[str, object]],
) -> list[str]:
    """Расхождения между снимками состояния эталона и восстановленной базы."""

    divergences: list[str] = []
    for table in sorted(set(before) | set(after)):
        old = before.get(table)
        new = after.get(table)
        if old is None or new is None:
            divergences.append(f"{table}: таблица отсутствует в одном из снимков")
            continue
        if old["count"] != new["count"]:
            divergences.append(f"{table}: строк было {old['count']}, стало {new['count']}")
        if old["checksum"] != new["checksum"]:
            divergences.append(f"{table}: контрольная сумма строк изменилась")
    return divergences


async def read_revision(url: str) -> str | None:
    connection = await asyncpg.connect(_dsn(url))
    try:
        value = await connection.fetchval("SELECT version_num FROM alembic_version LIMIT 1")
    finally:
        await connection.close()
    return str(value) if value else None


def run_alembic(arguments: Sequence[str], database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BERRY_DATABASE_URL": database_url}
    return subprocess.run(  # noqa: S603 - alembic из виртуального окружения проекта
        [sys.executable, "-m", "alembic", *arguments],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def restore_archive(*, archive: Path, tools: PgTools, target: PgTarget) -> None:
    if not archive.exists():
        raise BackupError(f"файл бэкапа не найден: {archive}")
    command = tools.restore(
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        "--no-password",
        *_connection_arguments(target),
    )
    with archive.open("rb") as handle, _pgpass_env(target) as env:
        process = subprocess.run(  # noqa: S603 - команда pg_restore из настроек оператора
            command,
            stdin=handle,
            capture_output=True,
            env=env,
            check=False,
        )
    if process.returncode != 0:
        raise BackupError(
            f"pg_restore завершился с кодом {process.returncode}: "
            f"{_tail(process.stderr.decode('utf-8', errors='replace'))}"
        )


async def restore_backup(
    *,
    archive: Path,
    source_url: str | None,
    target_url: str,
    tools: PgTools,
    local_socket: bool,
    drop_existing: bool,
    manifest_path: Path | None = None,
) -> RestoreResult:
    """Восстанавливает дамп в чистую базу и сверяет данные по манифесту (DR) или живой source DB."""

    ensure_distinct_databases(source_url, target_url)
    candidate_manifest = manifest_path or manifest_path_for(archive)
    manifest: dict[str, object] | None = None
    if candidate_manifest.exists():
        manifest = read_manifest(candidate_manifest)
        expected_sha = manifest.get("archive_sha256")
        if isinstance(expected_sha, str) and expected_sha:
            actual_sha = compute_file_sha256(archive)
            if actual_sha != expected_sha:
                raise BackupError("контрольная сумма SHA-256 архива не совпадает с манифестом")

    if manifest is None and not source_url:
        raise BackupError(
            "для DR-восстановления без --source-database-url требуется sidecar-манифест"
        )

    target = pg_target(target_url, local_socket=local_socket)
    await create_database(target_url, drop_existing=drop_existing)
    restore_archive(archive=archive, tools=tools, target=target)

    upgrade = run_alembic(("upgrade", "head"), target_url)
    if upgrade.returncode != 0:
        raise BackupError(
            "alembic upgrade head на восстановленной базе завершился с кодом "
            f"{upgrade.returncode}: {_tail(upgrade.stderr or upgrade.stdout)}"
        )

    raw_tables = manifest.get("tables") if manifest is not None else None
    if isinstance(raw_tables, dict):
        before: dict[str, dict[str, object]] = {
            str(k): dict(v) for k, v in raw_tables.items() if isinstance(v, dict)
        }
    elif source_url is not None:
        before = await state_snapshot(source_url)
    else:
        raise BackupError("не указан ни манифест, ни исходная база для сверки")

    after = await state_snapshot(target_url)
    divergences = compare_snapshots(before, after)
    revision = await read_revision(target_url)
    counters = tuple(f"{table}: {values['count']}" for table, values in sorted(after.items()))
    return RestoreResult(divergences=tuple(divergences), counters=counters, revision=revision)


async def record_ops_backup_run(
    database_url: str | None,
    *,
    kind: str,
    status: str,
    duration_seconds: float,
    manifest_sha256: str | None = None,
    detail: str | None = None,
) -> None:
    """Записывает результат бэкапа/проверки восстановления в `ops_backup_runs` в отдельной tx."""

    if not database_url:
        return
    now = datetime.now(UTC)
    try:
        connection = await asyncpg.connect(_dsn(database_url))
    except Exception:
        return
    try:
        async with connection.transaction():
            await connection.execute(
                """
                INSERT INTO ops_backup_runs (
                    id, kind, status, started_at, finished_at,
                    duration_seconds, manifest_sha256, detail
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                uuid.uuid4(),
                kind,
                status,
                now,
                now,
                float(duration_seconds),
                manifest_sha256,
                detail,
            )
    except Exception:
        # Таблица могла ещё не существовать в старых окружениях: не ломаем процедуру.
        return
    finally:
        await connection.close()


def _state_path() -> Path | None:
    raw = get_settings().backup_state_path
    return Path(raw) if raw else None


def record_backup_state(*, duration: float, timestamp: float) -> None:
    path = _state_path()
    if path is None:
        return
    write_state(path, last_success_timestamp=timestamp, last_duration_seconds=duration)


def record_restore_check_state(*, success: bool, timestamp: float) -> None:
    path = _state_path()
    if path is None:
        return
    if success:
        write_state(path, restore_check_last_success_timestamp=timestamp)
        return
    bump_restore_check_failures(path)


def _record_restore_check_failure() -> None:
    record_restore_check_failure()
    record_restore_check_state(success=False, timestamp=time.time())


def _record_restore_check_success() -> None:
    timestamp = time.time()
    record_restore_check_success(timestamp=timestamp)
    record_restore_check_state(success=True, timestamp=timestamp)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Бэкап и проверенное восстановление установки")
    commands = parser.add_subparsers(dest="command", required=True)

    backup = commands.add_parser("backup", help="снять дамп базы и sidecar-манифест")
    backup.add_argument("--output", type=Path, required=True, help="путь файла бэкапа")
    backup.add_argument("--database-url", help="база для дампа")
    backup.add_argument("--pg-dump", help="путь к pg_dump")
    backup.add_argument("--pg-restore", help="путь к pg_restore")
    backup.add_argument("--pg-container", help="контейнер с Postgres и утилитами")

    restore = commands.add_parser("restore", help="восстановить дамп и сверить данные")
    restore.add_argument("--backup", type=Path, required=True, help="путь файла бэкапа")
    restore.add_argument("--manifest", type=Path, help="путь sidecar-манифеста (DR-режим)")
    restore.add_argument(
        "--source-database-url", help="исходная база для сверки (опционально в DR)"
    )
    restore.add_argument("--target-database-url", required=True, help="чистая база восстановления")
    restore.add_argument("--pg-restore", help="путь к pg_restore")
    restore.add_argument("--pg-container", help="контейнер с Postgres и утилитами")
    restore.add_argument(
        "--drop-existing",
        action="store_true",
        help="удалить целевую базу перед восстановлением",
    )
    return parser


async def _run_backup(args: argparse.Namespace) -> int:
    settings = get_settings()
    database_url = args.database_url or settings.database_url
    master_key = settings.master_key
    master_keys = settings.master_keys
    container = args.pg_container or os.environ.get(PG_CONTAINER_ENV)
    started = time.monotonic()
    try:
        tools = resolve_tools(
            pg_dump=args.pg_dump,
            pg_restore=args.pg_restore,
            pg_container=container,
        )
        result = await create_consistent_backup(
            database_url=database_url,
            output=args.output,
            tools=tools,
            local_socket=bool(container),
            master_key=master_key,
            master_keys=master_keys,
        )
    except BackupError as exc:
        await record_ops_backup_run(
            database_url,
            kind="backup",
            status="failed",
            duration_seconds=time.monotonic() - started,
            detail=str(exc),
        )
        print(f"БЭКАП НЕ СОЗДАН: {exc}", file=sys.stderr)
        return 1

    timestamp = time.time()
    record_backup_success(duration=result.duration, timestamp=timestamp)
    record_backup_state(duration=result.duration, timestamp=timestamp)
    await record_ops_backup_run(
        database_url,
        kind="backup",
        status="succeeded",
        duration_seconds=result.duration,
        manifest_sha256=result.archive_sha256,
    )
    print(f"[ok] дамп создан: {result.path}")
    if result.manifest_path:
        print(f"[ok] sidecar-манифест: {result.manifest_path}")
    print(f"[ok] размер: {result.size} байт, длительность: {result.duration:.2f} с")
    print(f"[ok] права файла: {_describe_mode(result.path)}")
    return 0


async def _run_restore(args: argparse.Namespace) -> int:
    settings = get_settings()
    source_url = args.source_database_url
    container = args.pg_container or os.environ.get(PG_CONTAINER_ENV)
    started = time.monotonic()
    ops_db_url = source_url or settings.database_url
    try:
        tools = resolve_tools(
            pg_dump=None,
            pg_restore=args.pg_restore,
            pg_container=container,
        )
        result = await restore_backup(
            archive=args.backup,
            source_url=source_url,
            target_url=args.target_database_url,
            tools=tools,
            local_socket=bool(container),
            drop_existing=args.drop_existing,
            manifest_path=args.manifest,
        )
    except BackupError as exc:
        _record_restore_check_failure()
        await record_ops_backup_run(
            ops_db_url,
            kind="restore_check",
            status="failed",
            duration_seconds=time.monotonic() - started,
            detail=str(exc),
        )
        print(f"ПРОВЕРКА ВОССТАНОВЛЕНИЯ НЕ ПРОЙДЕНА: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        _record_restore_check_failure()
        print(
            f"ПРОВЕРКА ВОССТАНОВЛЕНИЯ НЕ ПРОЙДЕНА: неожиданная ошибка {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1

    if result.divergences:
        _record_restore_check_failure()
        await record_ops_backup_run(
            ops_db_url,
            kind="restore_check",
            status="failed",
            duration_seconds=time.monotonic() - started,
            detail="; ".join(result.divergences),
        )
        print("ПРОВЕРКА ВОССТАНОВЛЕНИЯ НЕ ПРОЙДЕНА: расхождения данных:", file=sys.stderr)
        for divergence in result.divergences:
            print(f" - {divergence}", file=sys.stderr)
        return 1

    _record_restore_check_success()
    await record_ops_backup_run(
        ops_db_url,
        kind="restore_check",
        status="succeeded",
        duration_seconds=time.monotonic() - started,
    )
    print("[ok] восстановление выполнено, счётчики и контрольные суммы совпали")
    print(f"[ok] ревизия миграций: {result.revision}")
    for counter in result.counters:
        print(f"[ok] {counter}")
    return 0


def main() -> int:
    args = _build_parser().parse_args()
    if args.command == "backup":
        return asyncio.run(_run_backup(args))
    return asyncio.run(_run_restore(args))


if __name__ == "__main__":
    sys.exit(main())
