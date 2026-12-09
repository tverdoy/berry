"""Резервное копирование и проверенное восстановление установки (D11, D12).

Запуск (из каталога backend/):

    uv run python scripts/backup_restore.py backup --output /var/backups/berry/berry.dump
    uv run python scripts/backup_restore.py restore --backup /var/backups/berry/berry.dump \
        --source-database-url postgresql+asyncpg://berry:berry@localhost:5433/berry \
        --target-database-url postgresql+asyncpg://berry:berry@localhost:5433/berry_restore

Дамп снимается в собственном формате Postgres (pg_dump -Fc): файл создаётся с
правами 0600, каталог бэкапа — с правами 0700, а целевой путь внутри репозитория
запрещён: бэкап не должен попасть в git.

Мастер-ключ шифрования секретов в дампе отсутствует. Проверка идёт по содержимому:
и по байтам архива, и по распакованному SQL из архива, поэтому находка означает
утечку, а не совпадение с конструкцией дампа. Значение ключа в отчёт и в текст
ошибки не попадает.

Восстановление разворачивает дамп в чистую базу, применяет к ней alembic upgrade
head, сверяет счётчики состояния и контрольную сумму журнала событий с исходной
базой и завершается ненулевым кодом при расхождении с перечнем расхождений.

Утилиты Postgres ищутся в PATH. Если их нет на хосте, указывается контейнер с
Postgres (--pg-container или переменная BERRY_PG_CONTAINER): тогда утилиты
выполняются через docker exec и подключаются к серверу локальным сокетом.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import quote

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

# Счётчики состояния: по ним идёт сверка восстановления (D12).
STATE_TABLES: Final[tuple[tuple[str, str], ...]] = (
    ("users", "id::text"),
    ("workspaces", "id::text"),
    ("projects", "id::text"),
    ("tasks", "id::text || '|' || status"),
    ("task_steps", "id::text || '|' || status"),
    ("approvals", "id::text || '|' || status"),
)

# Контрольная сумма журнала событий: число событий и сумма хешей их payload (D12).
EVENTS_COUNT_SQL: Final = "SELECT count(*) FROM events"
EVENTS_CHECKSUM_SQL: Final = (
    "SELECT md5(coalesce(string_agg(md5(payload::text), ',' ORDER BY seq), '')) FROM events"
)

# Имя базы в SQL: имя приходит из URL оператора, поэтому проверяется шаблоном.
DATABASE_NAME_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Права файла бэкапа и каталога, в котором он лежит.
BACKUP_FILE_MODE: Final = 0o600
BACKUP_DIR_MODE: Final = 0o700

# Переменная окружения с именем контейнера Postgres, если утилит нет на хосте.
PG_CONTAINER_ENV: Final = "BERRY_PG_CONTAINER"

# Минимальная длина искомого значения: короткие строки дают ложные срабатывания.
MIN_SECRET_MATCH_LENGTH: Final = 16

# Размер порции при чтении архива и распакованного SQL.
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
    """База для pg-утилит: пользователь, имя базы и DSN подключения."""

    user: str
    database: str
    dsn: str | None


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Итог бэкапа: файл, размер, длительность и результат проверки ключа."""

    path: Path
    size: int
    duration: float
    master_key_checked: bool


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
    """Описывает базу для pg-утилит: DSN подключения или локальный сокет."""

    parsed = make_url(url)
    user = parsed.username or "postgres"
    database = parsed.database or user
    if not DATABASE_NAME_PATTERN.match(database):
        raise BackupError(f"имя базы {database!r} содержит недопустимые символы")
    if local_socket:
        return PgTarget(user=user, database=database, dsn=None)
    password = parsed.password or ""
    host = parsed.host or "localhost"
    port = parsed.port or 5432
    dsn = f"postgresql://{quote(user)}:{quote(password)}@{host}:{port}/{database}"
    return PgTarget(user=user, database=database, dsn=dsn)


def _connection_arguments(target: PgTarget) -> list[str]:
    """Аргументы подключения pg-утилиты: DSN или пользователь и имя базы."""

    if target.dsn is not None:
        return ["--dbname", target.dsn]
    return ["-U", target.user, "-d", target.database]


def master_key_candidates(raw: str) -> tuple[bytes, ...]:
    """Формы мастер-ключа, которых не должно быть в дампе.

    Ключ задаётся в hex или base64, поэтому ищем все его представления: исходную
    строку, сами 32 байта, hex и base64 от них.
    """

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
    """Ищет значения ключа в потоке байтов с перекрытием между порциями."""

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
    """Читает файл порциями: архив целиком в память не помещается."""

    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                return
            yield chunk


def _sql_chunks(tools: PgTools, archive: Path) -> Iterator[bytes]:
    """Распаковывает архив в SQL без подключения к серверу и отдаёт порциями."""

    with archive.open("rb") as handle:
        process = subprocess.Popen(  # noqa: S603 - команда pg_restore из настроек оператора
            tools.restore("--file=-"),
            stdin=handle,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout = process.stdout
        if stdout is None:  # pragma: no cover - поток всегда задан при PIPE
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


def archive_contains_master_key(archive: Path, tools: PgTools, raw_key: str) -> bool:
    """Проверяет, что мастер-ключа нет ни в архиве, ни в распакованном SQL."""

    candidates = master_key_candidates(raw_key)
    if not candidates:
        return False
    if _scan_chunks(_file_chunks(archive), candidates):
        return True
    return _scan_chunks(_sql_chunks(tools, archive), candidates)


def _tail(text: str, limit: int = 3) -> str:
    """Последние строки вывода команды: в отчёт попадает только итог."""

    lines = [line for line in text.strip().splitlines() if line.strip()]
    return " | ".join(lines[-limit:])


def _describe_mode(path: Path) -> str:
    """Права файла в виде восьмеричного числа: для отчёта оператора."""

    return oct(stat.S_IMODE(path.stat().st_mode))


def _prepare_backup_directory(directory: Path) -> None:
    """Готовит каталог бэкапа: создаёт с правами 0700, чужой каталог не меняет."""

    if directory.exists():
        return
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, BACKUP_DIR_MODE)


def create_backup(
    *,
    database_url: str,
    output: Path,
    tools: PgTools,
    local_socket: bool,
    master_key: str | None,
) -> BackupResult:
    """Снимает дамп базы в собственный формат Postgres и проверяет его."""

    destination = ensure_outside_repository(output)
    _prepare_backup_directory(destination.parent)
    target = pg_target(database_url, local_socket=local_socket)
    command = tools.dump(*_connection_arguments(target), "-Fc", "--no-password")

    started = time.monotonic()
    temporary = destination.with_name(destination.name + ".partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, BACKUP_FILE_MODE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            process = subprocess.run(  # noqa: S603 - команда pg_dump из настроек оператора
                command,
                stdout=handle,
                stderr=subprocess.PIPE,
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
    os.chmod(temporary, BACKUP_FILE_MODE)
    os.replace(temporary, destination)
    duration = time.monotonic() - started

    checked = False
    if master_key:
        checked = True
        if archive_contains_master_key(destination, tools, master_key):
            destination.unlink(missing_ok=True)
            raise BackupError("мастер-ключ найден в дампе: файл удалён, копию проверьте отдельно")
    return BackupResult(
        path=destination,
        size=destination.stat().st_size,
        duration=duration,
        master_key_checked=checked,
    )


def _dsn(url: str) -> str:
    """URL базы в виде DSN для драйвера asyncpg."""

    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres://", "postgresql://"
    )


def _admin_dsn(url: str) -> str:
    """DSN служебной базы: она нужна для создания и удаления базы восстановления."""

    parsed = make_url(url)
    return _dsn(parsed.set(database="postgres").render_as_string(hide_password=False))


def _database_name(url: str) -> str:
    """Имя базы из URL."""

    database = make_url(url).database or ""
    if not DATABASE_NAME_PATTERN.match(database):
        raise BackupError(f"имя базы {database!r} содержит недопустимые символы")
    return database


async def create_database(url: str, *, drop_existing: bool) -> str:
    """Создаёт чистую базу восстановления и возвращает её имя."""

    database = _database_name(url)
    connection = await asyncpg.connect(_admin_dsn(url))
    try:
        # Ожидание локов и выполнения ограничено: чужая сессия не должна вешать
        # процедуру обслуживания намертво, а ожидание остаётся конечным.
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
    """Удаляет базу восстановления: она больше не нужна оператору."""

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


async def state_snapshot(url: str) -> dict[str, dict[str, object]]:
    """Снимок состояния: счётчик строк и контрольная сумма по каждой таблице."""

    connection = await asyncpg.connect(_dsn(url))
    try:
        snapshot: dict[str, dict[str, object]] = {}
        for table, expression in STATE_TABLES:
            count = await connection.fetchval(
                f"SELECT count(*) FROM {table}"  # noqa: S608 - таблица из константы модуля
            )
            checksum = await connection.fetchval(
                f"SELECT md5(coalesce(string_agg({expression}, ',' ORDER BY id), '')) FROM {table}"  # noqa: S608 - таблица из константы модуля
            )
            snapshot[table] = {"count": int(count or 0), "checksum": str(checksum or "")}
        events_count = await connection.fetchval(EVENTS_COUNT_SQL)
        events_checksum = await connection.fetchval(EVENTS_CHECKSUM_SQL)
        snapshot["events"] = {
            "count": int(events_count or 0),
            "checksum": str(events_checksum or ""),
        }
        return snapshot
    finally:
        await connection.close()


def compare_snapshots(
    before: dict[str, dict[str, object]],
    after: dict[str, dict[str, object]],
) -> list[str]:
    """Расхождения между снимками состояния исходной и восстановленной базы."""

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
    """Применённая ревизия схемы из таблицы alembic_version."""

    connection = await asyncpg.connect(_dsn(url))
    try:
        value = await connection.fetchval("SELECT version_num FROM alembic_version LIMIT 1")
    finally:
        await connection.close()
    return str(value) if value else None


def run_alembic(arguments: Sequence[str], database_url: str) -> subprocess.CompletedProcess[str]:
    """Запускает alembic текущим кодом в каталоге backend."""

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
    """Разворачивает архив в указанную базу."""

    if not archive.exists():
        raise BackupError(f"файл бэкапа не найден: {archive}")
    command = tools.restore(
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        *_connection_arguments(target),
    )
    with archive.open("rb") as handle:
        process = subprocess.run(  # noqa: S603 - команда pg_restore из настроек оператора
            command,
            stdin=handle,
            capture_output=True,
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
    source_url: str,
    target_url: str,
    tools: PgTools,
    local_socket: bool,
    drop_existing: bool,
) -> RestoreResult:
    """Восстанавливает дамп в чистую базу и сверяет её с исходной."""

    target = pg_target(target_url, local_socket=local_socket)
    await create_database(target_url, drop_existing=drop_existing)
    restore_archive(archive=archive, tools=tools, target=target)

    upgrade = run_alembic(("upgrade", "head"), target_url)
    if upgrade.returncode != 0:
        raise BackupError(
            "alembic upgrade head на восстановленной базе завершился с кодом "
            f"{upgrade.returncode}: {_tail(upgrade.stderr or upgrade.stdout)}"
        )

    before = await state_snapshot(source_url)
    after = await state_snapshot(target_url)
    divergences = compare_snapshots(before, after)
    revision = await read_revision(target_url)
    counters = tuple(f"{table}: {values['count']}" for table, values in sorted(after.items()))
    return RestoreResult(divergences=tuple(divergences), counters=counters, revision=revision)


def _state_path() -> Path | None:
    """Путь файла состояния бэкапа: без настройки состояние не сохраняется."""

    raw = get_settings().backup_state_path
    return Path(raw) if raw else None


def record_backup_state(*, duration: float, timestamp: float) -> None:
    """Свежесть бэкапа в файле состояния: его читает экспортер метрик (D13)."""

    path = _state_path()
    if path is None:
        return
    write_state(path, last_success_timestamp=timestamp, last_duration_seconds=duration)


def record_restore_check_state(*, success: bool, timestamp: float) -> None:
    """Результат проверки восстановления в файле состояния (D13)."""

    path = _state_path()
    if path is None:
        return
    if success:
        write_state(path, restore_check_last_success_timestamp=timestamp)
        return
    bump_restore_check_failures(path)


def _record_restore_check_failure() -> None:
    """Отказ проверки восстановления: метрика процесса и файл состояния."""

    record_restore_check_failure()
    record_restore_check_state(success=False, timestamp=time.time())


def _record_restore_check_success() -> None:
    """Успешная проверка восстановления: метрика процесса и файл состояния."""

    timestamp = time.time()
    record_restore_check_success(timestamp=timestamp)
    record_restore_check_state(success=True, timestamp=timestamp)


def _build_parser() -> argparse.ArgumentParser:
    """Разбор аргументов командной строки."""

    parser = argparse.ArgumentParser(description="Бэкап и проверенное восстановление установки")
    commands = parser.add_subparsers(dest="command", required=True)

    backup = commands.add_parser("backup", help="снять дамп базы")
    backup.add_argument("--output", type=Path, required=True, help="путь файла бэкапа")
    backup.add_argument("--database-url", help="база для дампа")
    backup.add_argument("--pg-dump", help="путь к pg_dump")
    backup.add_argument("--pg-restore", help="путь к pg_restore")
    backup.add_argument("--pg-container", help="контейнер с Postgres и утилитами")

    restore = commands.add_parser("restore", help="восстановить дамп и сверить данные")
    restore.add_argument("--backup", type=Path, required=True, help="путь файла бэкапа")
    restore.add_argument("--source-database-url", help="исходная база для сверки")
    restore.add_argument("--target-database-url", required=True, help="чистая база восстановления")
    restore.add_argument("--pg-restore", help="путь к pg_restore")
    restore.add_argument("--pg-container", help="контейнер с Postgres и утилитами")
    restore.add_argument(
        "--drop-existing",
        action="store_true",
        help="удалить целевую базу перед восстановлением",
    )
    return parser


def _run_backup(args: argparse.Namespace) -> int:
    """Команда backup: дамп, права файла и проверка мастер-ключа."""

    settings = get_settings()
    database_url = args.database_url or settings.database_url
    master_key = settings.master_key
    container = args.pg_container or os.environ.get(PG_CONTAINER_ENV)
    try:
        tools = resolve_tools(
            pg_dump=args.pg_dump,
            pg_restore=args.pg_restore,
            pg_container=container,
        )
        result = create_backup(
            database_url=database_url,
            output=args.output,
            tools=tools,
            local_socket=bool(container),
            master_key=master_key,
        )
    except BackupError as exc:
        print(f"БЭКАП НЕ СОЗДАН: {exc}", file=sys.stderr)
        return 1

    timestamp = time.time()
    record_backup_success(duration=result.duration, timestamp=timestamp)
    record_backup_state(duration=result.duration, timestamp=timestamp)
    print(f"[ok] дамп создан: {result.path}")
    print(f"[ok] размер: {result.size} байт, длительность: {result.duration:.2f} с")
    print(f"[ok] права файла: {_describe_mode(result.path)}")
    if result.master_key_checked:
        print("[ok] мастер-ключ в дампе не найден")
    else:
        print("[warn] мастер-ключ не задан в окружении: проверка ключа не выполнялась")
    print(
        f"[ok] backup_last_success_timestamp_seconds обновлена, "
        f"backup_last_duration_seconds: {result.duration:.2f} с"
    )
    if _state_path() is None:
        print(
            "[warn] BERRY_BACKUP_STATE_PATH не задан: метрики бэкапа не попадут в "
            "/metrics API и воркера, алерты BackupStale и RestoreCheckFailed не сработают"
        )
    return 0


async def _run_restore(args: argparse.Namespace) -> int:
    """Команда restore: восстановление в чистую базу и сверка данных."""

    settings = get_settings()
    source_url = args.source_database_url or settings.database_url
    container = args.pg_container or os.environ.get(PG_CONTAINER_ENV)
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
        )
    except BackupError as exc:
        _record_restore_check_failure()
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
        print("ПРОВЕРКА ВОССТАНОВЛЕНИЯ НЕ ПРОЙДЕНА: расхождения данных:", file=sys.stderr)
        for divergence in result.divergences:
            print(f" - {divergence}", file=sys.stderr)
        return 1

    _record_restore_check_success()
    print("[ok] восстановление выполнено, счётчики и контрольная сумма журнала совпали")
    print(f"[ok] ревизия миграций: {result.revision}")
    for counter in result.counters:
        print(f"[ok] {counter}")
    print("[ok] restore_check_last_success_timestamp_seconds обновлена")
    return 0


def main() -> int:
    """Точка входа: разбор аргументов и код возврата."""

    args = _build_parser().parse_args()
    if args.command == "backup":
        return _run_backup(args)
    return asyncio.run(_run_restore(args))


if __name__ == "__main__":
    sys.exit(main())
