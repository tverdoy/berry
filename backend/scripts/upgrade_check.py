"""Проверка апгрейда с предыдущего релиза: разрушающие миграции и путь обновления.

Запуск (из backend/):

    uv run python scripts/upgrade_check.py migrations --baseline 0011_approvals
    uv run python scripts/upgrade_check.py upgrade-path --require-e2e

Команда migrations разбирает исходный текст миграций и ищет разрушающие
операции: удаление столбца или таблицы, переименование объекта и смену типа
столбца (D14). Для такой операции миграция обязана содержать явную отметку о
депрекации в описании, иначе сборка останавливается.

Команда upgrade-path проверяет путь «предыдущий релиз → текущий» (D13):
состояние предыдущего релиза (версионированная SQL-фикстура), alembic upgrade
head текущим кодом, alembic check, сверка данных и полный e2e-сценарий.
Сценарий запускается по требованию (--require-e2e): без флага шаг пропускается,
с флагом его провал останавливает проверку. Сборка требует сценарий всегда:
задание CI проверки апгрейда передаёт --require-e2e, поэтому полный сценарий
идёт на базе, обновлённой с предыдущего релиза. Любое расхождение даёт
ненулевой код возврата.

Секреты и тексты задач в отчёт не попадают: печатаются имена файлов, номера
строк, идентификаторы объектов и счётчики.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from app.core.config import get_settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
VERSIONS_DIR = BACKEND_DIR / "migrations" / "versions"
FIXTURE_DIR = BACKEND_DIR / "tests" / "fixtures" / "previous_release"
# Полный сценарий «задача от CEO до приёмки» появляется вместе с задачей 10.1.
E2E_RUNNER = BACKEND_DIR / "scripts" / "e2e_scenario.py"

# Отметка о депрекации в описании миграции: без неё разрушающая операция запрещена.
DEPRECATION_MARKERS = ("deprecat", "депрекац")

# Разрушающие и небезопасные операции и их названия для отчёта.
DESTRUCTIVE_OPERATIONS = {
    "drop_column": "удаление столбца",
    "drop_table": "удаление таблицы",
    "rename": "переименование объекта",
    "type_change": "изменение типа столбца",
    "not_null": "ужесточение NOT NULL на существующей таблице",
    "batch_alter": "использование batch_alter_table",
    "blocking_index": "блокирующий индекс на существующей таблице без CONCURRENTLY",
}

# Разрушающие операции в сыром SQL: в отчёт попадает только найденное слово.
RAW_SQL_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bDROP\s+TABLE\b", "drop_table"),
    (r"\bDROP\s+COLUMN\b", "drop_column"),
    (r"\bRENAME\s+(?:TO|COLUMN)\b", "rename"),
    (r"\bALTER\s+COLUMN\s+\S+\s+(?:SET\s+DATA\s+)?TYPE\b", "type_change"),
    (r"\bALTER\s+COLUMN\s+\S+\s+SET\s+NOT\s+NULL\b", "not_null"),
    (r"\bTRUNCATE\b", "drop_table"),
)
RAW_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"?[A-Za-z0-9_]+\"?\.)?\"?([A-Za-z0-9_]+)\"?",
    re.IGNORECASE,
)
RAW_CREATE_INDEX_RE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"?[A-Za-z0-9_]+\"?\s+)?ON\s+(ONLY\s+)?(?:\"?[A-Za-z0-9_]+\"?\.)?\"?([A-Za-z0-9_]+)\"?",
    re.IGNORECASE,
)

# Таблицы снимка состояния: счётчик строк и контрольная сумма их значений.
SNAPSHOT_TABLES: tuple[tuple[str, str], ...] = (
    ("users", "id::text"),
    ("workspaces", "id::text"),
    ("projects", "id::text"),
    ("tasks", "id::text || '|' || status"),
    ("task_steps", "id::text || '|' || status"),
    ("events", "id::text || '|' || type || '|' || coalesce(payload::text, '')"),
)

STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DestructiveOperation:
    """Разрушающая операция, найденная в миграции."""

    kind: str
    line: int
    detail: str


@dataclass(frozen=True, slots=True)
class Migration:
    """Миграция: ревизия, описание и найденные разрушающие операции."""

    path: Path
    revision: str
    down_revision: str | None
    description: str
    operations: tuple[DestructiveOperation, ...]

    @property
    def marked_deprecated(self) -> bool:
        """Есть ли в описании миграции явная отметка о депрекации."""

        lowered = self.description.lower()
        return any(marker in lowered for marker in DEPRECATION_MARKERS)


@dataclass(frozen=True, slots=True)
class StepResult:
    """Результат одного шага проверки апгрейда."""

    name: str
    status: str
    detail: str

    @property
    def failed(self) -> bool:
        return self.status == STATUS_FAILED


def _literal(node: ast.expr | None) -> str | None:
    """Строковое значение узла AST; None — значение не константа."""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _op_name(node: ast.expr) -> str | None:
    """Имя вызова op.<операция>; None — вызов не относится к операциям Alembic."""

    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "op":
            return node.attr
    return None


def _call_text(node: ast.Call) -> str:
    """Короткое описание вызова: строковые аргументы и именованные параметры."""

    parts: list[str] = []
    for argument in node.args:
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            parts.append(argument.value)
    for keyword in node.keywords:
        if keyword.arg is None or not isinstance(keyword.value, ast.Constant):
            continue
        value = keyword.value.value
        if isinstance(value, str):
            parts.append(f"{keyword.arg}={value}")
    return ", ".join(parts)


def _extract_string(node: ast.expr | None) -> str | None:
    """Извлекает SQL-строку из константы, конкатенации или f-строки."""

    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_string(node.left)
        right = _extract_string(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("__EXPR__")
        return "".join(parts)
    return None


def _is_text_call(node: ast.expr) -> bool:
    """Проверяет вызов `sa.text(...)` или напрямую импортированный `text(...)`."""

    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute) and node.func.attr == "text":
        return True
    return isinstance(node.func, ast.Name) and node.func.id == "text"


def _kw_value(node: ast.Call, name: str) -> ast.expr | None:
    for keyword in node.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _bool_kw(node: ast.Call, name: str) -> bool | None:
    val = _kw_value(node, name)
    if isinstance(val, ast.Constant) and isinstance(val.value, bool):
        return val.value
    return None


def _changes_type(node: ast.Call) -> bool:
    """Меняет ли op.alter_column тип столбца."""

    keywords = {keyword.arg for keyword in node.keywords}
    return "type_" in keywords or "postgresql_using" in keywords


def _renames_column(node: ast.Call) -> bool:
    """Переименовывает ли op.alter_column столбец через new_column_name."""

    val = _kw_value(node, "new_column_name")
    return val is not None and not (isinstance(val, ast.Constant) and val.value is None)


def _add_column_requires_not_null_without_default(node: ast.Call) -> bool:
    """Добавляет ли op.add_column NOT NULL столбец без server_default."""

    if len(node.args) < 2:
        return False
    col_node = node.args[1]
    if not isinstance(col_node, ast.Call):
        return False
    nullable = _bool_kw(col_node, "nullable")
    if nullable is not False:
        return False
    has_server_default = _kw_value(col_node, "server_default") is not None
    return not has_server_default


def _created_tables_in_upgrade(function: ast.FunctionDef) -> set[str]:
    """Таблицы, создаваемые в самой миграции (индексы на них не блокируют продовые таблицы)."""

    created: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        name = _op_name(node.func)
        if name == "create_table" and node.args:
            table = _literal(node.args[0])
            if table:
                created.add(table)
        elif name == "execute":
            for arg in node.args:
                if isinstance(arg, ast.Call) and _is_text_call(arg) and arg.args:
                    stmt = _extract_string(arg.args[0])
                else:
                    stmt = _extract_string(arg)
                if stmt:
                    for match in RAW_CREATE_TABLE_RE.finditer(stmt):
                        created.add(match.group(1))
    return created


def _raw_sql_operations(
    node: ast.Call,
    *,
    created_tables: set[str],
) -> list[DestructiveOperation]:
    """Разрушающие и блокирующие операции в сыром SQL внутри op.execute."""

    found: list[DestructiveOperation] = []
    for argument in node.args:
        statement: str | None = None
        if _is_text_call(argument) and isinstance(argument, ast.Call) and argument.args:
            statement = _extract_string(argument.args[0])
        else:
            statement = _extract_string(argument)
        if statement is None:
            continue
        upper = statement.upper()
        for pattern, kind in RAW_SQL_PATTERNS:
            match = re.search(pattern, upper)
            if match is not None:
                found.append(
                    DestructiveOperation(kind=kind, line=node.lineno, detail=match.group(0).strip())
                )
        for idx_match in RAW_CREATE_INDEX_RE.finditer(statement):
            concurrently = idx_match.group(1)
            only_clause = idx_match.group(2)
            table_name = idx_match.group(3)
            if not concurrently and not only_clause and table_name not in created_tables:
                found.append(
                    DestructiveOperation(
                        kind="blocking_index",
                        line=node.lineno,
                        detail=f"CREATE INDEX ON {table_name}",
                    )
                )
    return found


def _destructive_operations(function: ast.FunctionDef) -> tuple[DestructiveOperation, ...]:
    """Разрушающие и небезопасные операции в теле функции миграции."""

    created_tables = _created_tables_in_upgrade(function)
    found: list[DestructiveOperation] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        name = _op_name(node.func)
        if name is None:
            continue
        if name in ("drop_column", "drop_table"):
            found.append(DestructiveOperation(kind=name, line=node.lineno, detail=_call_text(node)))
        elif name in ("rename_table", "rename_column"):
            found.append(
                DestructiveOperation(kind="rename", line=node.lineno, detail=_call_text(node))
            )
        elif name == "batch_alter_table":
            found.append(
                DestructiveOperation(kind="batch_alter", line=node.lineno, detail=_call_text(node))
            )
        elif name == "alter_column":
            if _renames_column(node):
                found.append(
                    DestructiveOperation(kind="rename", line=node.lineno, detail=_call_text(node))
                )
            if _changes_type(node):
                found.append(
                    DestructiveOperation(
                        kind="type_change", line=node.lineno, detail=_call_text(node)
                    )
                )
            if _bool_kw(node, "nullable") is False:
                found.append(
                    DestructiveOperation(kind="not_null", line=node.lineno, detail=_call_text(node))
                )
        elif name == "add_column":
            table = _literal(node.args[0]) if node.args else None
            if table not in created_tables and _add_column_requires_not_null_without_default(node):
                found.append(
                    DestructiveOperation(kind="not_null", line=node.lineno, detail=_call_text(node))
                )
        elif name == "create_index":
            table = (
                _literal(node.args[1])
                if len(node.args) >= 2
                else _literal(_kw_value(node, "table_name"))
            )
            concurrently = _bool_kw(node, "postgresql_concurrently") is True
            if table and table not in created_tables and not concurrently:
                found.append(
                    DestructiveOperation(
                        kind="blocking_index", line=node.lineno, detail=_call_text(node)
                    )
                )
        elif name == "execute":
            found.extend(_raw_sql_operations(node, created_tables=created_tables))
    return tuple(sorted(found, key=lambda item: item.line))


def parse_migration(path: Path) -> Migration:
    """Разбирает файл миграции: ревизия, описание и разрушающие операции."""

    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    revision = ""
    down_revision: str | None = None
    for node in tree.body:
        # Ревизия объявлена как с аннотацией (revision: str = "..."), поэтому
        # разбираются оба вида присваивания.
        if isinstance(node, ast.AnnAssign):
            target: ast.expr = node.target
            value: ast.expr | None = node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            value = node.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        if target.id == "revision":
            revision = _literal(value) or ""
        elif target.id == "down_revision":
            down_revision = _literal(value)
    upgrade = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        ),
        None,
    )
    operations = () if upgrade is None else _destructive_operations(upgrade)
    return Migration(
        path=path,
        revision=revision,
        down_revision=down_revision,
        description=ast.get_docstring(tree) or "",
        operations=operations,
    )


def collect_migrations(directory: Path = VERSIONS_DIR) -> list[Migration]:
    """Миграции каталога в порядке имён файлов."""

    return [parse_migration(path) for path in sorted(directory.glob("*.py"))]


def ancestor_revisions(migrations: Sequence[Migration], revision: str) -> set[str]:
    """Ревизии, предшествующие указанной, включая её саму."""

    by_revision = {item.revision: item for item in migrations}
    seen: set[str] = set()
    current: str | None = revision
    while current and current in by_revision and current not in seen:
        seen.add(current)
        current = by_revision[current].down_revision
    return seen


def check_migrations(
    directory: Path = VERSIONS_DIR,
    baseline: str | None = None,
) -> tuple[list[str], list[str]]:
    """Проверяет миграции новее базовой ревизии.

    Возвращает нарушения (разрушающая операция без отметки о депрекации) и
    предупреждения (разрушающая операция с явной отметкой о депрекации).
    """

    migrations = collect_migrations(directory)
    if baseline is None:
        checked = list(migrations)
    else:
        known = ancestor_revisions(migrations, baseline)
        checked = [item for item in migrations if item.revision not in known]
    violations: list[str] = []
    warnings: list[str] = []
    for migration in checked:
        for operation in migration.operations:
            message = (
                f"{migration.path.name}:{operation.line}: "
                f"{DESTRUCTIVE_OPERATIONS[operation.kind]}: {operation.detail}"
            )
            if migration.marked_deprecated:
                warnings.append(f"{message} — в описании есть отметка о депрекации")
            else:
                violations.append(
                    f"{message} — нужна явная отметка о депрекации в описании миграции"
                )
    return violations, warnings


def _added_columns(function: ast.FunctionDef) -> set[tuple[str, str]]:
    """Столбцы, добавленные миграцией: пары (таблица, столбец)."""

    added: set[tuple[str, str]] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Call) or _op_name(node.func) != "add_column":
            continue
        if len(node.args) < 2:
            continue
        table = _literal(node.args[0])
        column_node = node.args[1]
        column: str | None = None
        if isinstance(column_node, ast.Call) and column_node.args:
            column = _literal(column_node.args[0])
        elif isinstance(column_node, ast.Name):
            column = column_node.id
        if table and column:
            added.add((table, column))
    return added


def columns_added_after(
    revision: str,
    directory: Path = VERSIONS_DIR,
) -> set[tuple[str, str]]:
    """Столбцы, добавленные миграциями новее указанной ревизии.

    Фикстура состояния предыдущего релиза не должна использовать такие столбцы:
    иначе её применение потребует правки.
    """

    migrations = collect_migrations(directory)
    known = ancestor_revisions(migrations, revision)
    added: set[tuple[str, str]] = set()
    for migration in migrations:
        if migration.revision in known:
            continue
        tree = ast.parse(migration.path.read_text(encoding="utf-8"), filename=str(migration.path))
        upgrade = next(
            (
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
            ),
            None,
        )
        if upgrade is not None:
            added.update(_added_columns(upgrade))
    return added


def _dsn(url: str) -> str:
    """URL базы в виде DSN для драйвера asyncpg."""

    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres://", "postgresql://"
    )


def _read_manifest(fixture: Path) -> dict[str, Any]:
    """Манифест фикстуры: версия, совместимая ревизия схемы и состав таблиц."""

    manifest_path = fixture.parent / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Манифест фикстуры повреждён: {manifest_path}")
    return data


async def _read_revision(connection: asyncpg.Connection) -> str | None:
    """Текущая ревизия схемы из таблицы alembic_version."""

    value = await connection.fetchval("SELECT version_num FROM alembic_version LIMIT 1")
    return str(value) if value else None


def _read_fixture(fixture: Path) -> str:
    """Текст SQL-фикстуры состояния предыдущего релиза."""

    return fixture.read_text(encoding="utf-8")


def _path_exists(path: Path) -> bool:
    """Есть ли файл на диске."""

    return path.exists()


def _runner_argument(runner: Path) -> Path:
    """Путь раннера относительно backend: раннер зовётся как scripts/e2e_scenario.py."""

    try:
        return runner.resolve().relative_to(BACKEND_DIR)
    except ValueError:
        return runner


def _run_scenario(runner: Path, database_url: str) -> subprocess.CompletedProcess[str]:
    """Зовёт раннер полного сценария: python scripts/e2e_scenario.py в каталоге backend."""

    return subprocess.run(  # noqa: S603 - путь раннера задан кодом
        [sys.executable, str(_runner_argument(runner))],
        cwd=BACKEND_DIR,
        env={**os.environ, "BERRY_DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        check=False,
    )


async def _apply_fixture(connection: asyncpg.Connection, fixture: Path) -> None:
    """Применяет SQL-фикстуру состояния предыдущего релиза."""

    await connection.execute(_read_fixture(fixture))


async def _snapshot(connection: asyncpg.Connection) -> dict[str, dict[str, object]]:
    """Снимок состояния: счётчик строк и контрольная сумма по каждой таблице."""

    snapshot: dict[str, dict[str, object]] = {}
    for table, expression in SNAPSHOT_TABLES:
        count = await connection.fetchval(
            f"SELECT count(*) FROM {table}"  # noqa: S608 - таблица из константы модуля
        )
        checksum = await connection.fetchval(
            f"SELECT md5(coalesce(string_agg({expression}, ',' ORDER BY id), '')) FROM {table}"  # noqa: S608 - таблица из константы модуля
        )
        snapshot[table] = {"count": int(count or 0), "checksum": str(checksum or "")}
    return snapshot


def compare_snapshots(
    before: dict[str, dict[str, object]],
    after: dict[str, dict[str, object]],
) -> list[str]:
    """Расхождения между снимками состояния до и после обновления."""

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


def _tail(output: str, limit: int = 5) -> str:
    """Последние строки вывода команды: в отчёт попадает только итог."""

    lines = [line for line in output.strip().splitlines() if line.strip()]
    return " | ".join(lines[-limit:])


async def run_upgrade_path(
    *,
    database_url: str,
    fixture: Path,
    versions_dir: Path,
    apply_fixture: bool = True,
    require_e2e: bool = False,
    e2e_runner: Path = E2E_RUNNER,
) -> list[StepResult]:
    """Проверяет путь «предыдущий релиз → текущий» и возвращает шаги с итогом."""

    results: list[StepResult] = []
    manifest = _read_manifest(fixture)
    compatible_revision = str(manifest.get("schema_revision", ""))

    connection = await asyncpg.connect(_dsn(database_url))
    try:
        revision = await _read_revision(connection)
        if revision is None:
            results.append(
                StepResult(
                    "previous_state",
                    STATUS_FAILED,
                    "в базе нет таблицы alembic_version: миграции предыдущего релиза не применены",
                )
            )
            return results
        if compatible_revision != revision:
            results.append(
                StepResult(
                    "previous_state",
                    STATUS_FAILED,
                    f"фикстура рассчитана на ревизию {compatible_revision}, "
                    f"а база на ревизии {revision}: "
                    f"база должна быть поднята предыдущим релизом",
                )
            )
            return results
        if apply_fixture:
            try:
                await _apply_fixture(connection, fixture)
            except Exception as exc:
                results.append(
                    StepResult(
                        "previous_state",
                        STATUS_FAILED,
                        f"фикстура не применилась: {type(exc).__name__}: {exc}",
                    )
                )
                return results
        before = await _snapshot(connection)
    finally:
        await connection.close()

    counts = ", ".join(f"{table}: {values['count']}" for table, values in before.items())
    results.append(
        StepResult(
            "previous_state",
            STATUS_OK,
            f"ревизия {revision}, состояние предыдущего релиза собрано ({counts})",
        )
    )

    violations, warnings = check_migrations(versions_dir, baseline=revision)
    for warning in warnings:
        print(f"предупреждение: {warning}")
    if violations:
        results.append(
            StepResult(
                "migrations",
                STATUS_FAILED,
                "разрушающие операции без отметки о депрекации: " + "; ".join(violations),
            )
        )
        return results
    results.append(StepResult("migrations", STATUS_OK, "разрушающих операций без отметки нет"))

    upgrade = await asyncio.to_thread(run_alembic, ("upgrade", "head"), database_url)
    if upgrade.returncode != 0:
        results.append(
            StepResult(
                "upgrade",
                STATUS_FAILED,
                f"alembic upgrade head завершился с кодом {upgrade.returncode}: "
                f"{_tail(upgrade.stderr or upgrade.stdout)}",
            )
        )
        return results
    results.append(StepResult("upgrade", STATUS_OK, "alembic upgrade head выполнен"))

    check = await asyncio.to_thread(run_alembic, ("check",), database_url)
    if check.returncode != 0:
        results.append(
            StepResult(
                "alembic_check",
                STATUS_FAILED,
                "alembic check нашёл расхождение моделей и миграций: "
                f"{_tail(check.stdout or check.stderr)}",
            )
        )
        return results
    results.append(StepResult("alembic_check", STATUS_OK, "модели и миграции совпадают"))

    connection = await asyncpg.connect(_dsn(database_url))
    try:
        after = await _snapshot(connection)
    finally:
        await connection.close()
    divergences = compare_snapshots(before, after)
    if divergences:
        results.append(
            StepResult("data", STATUS_FAILED, "расхождения данных: " + "; ".join(divergences))
        )
        return results
    results.append(StepResult("data", STATUS_OK, "счётчики и контрольные суммы совпали"))

    if not require_e2e:
        results.append(
            StepResult("e2e_scenario", STATUS_SKIPPED, "полный e2e-сценарий не запрошен")
        )
        return results
    if not _path_exists(e2e_runner):
        detail = f"полный e2e-сценарий недоступен: нет {e2e_runner.name}"
        results.append(StepResult("e2e_scenario", STATUS_FAILED, detail))
        return results
    scenario = await asyncio.to_thread(_run_scenario, e2e_runner, database_url)
    if scenario.returncode != 0:
        results.append(
            StepResult(
                "e2e_scenario",
                STATUS_FAILED,
                f"полный e2e-сценарий упал с кодом {scenario.returncode}: "
                f"{_tail(scenario.stdout or scenario.stderr)}",
            )
        )
        return results
    results.append(StepResult("e2e_scenario", STATUS_OK, "полный e2e-сценарий пройден"))
    return results


def _print_results(results: Sequence[StepResult]) -> None:
    """Печатает шаги проверки: статус, имя и короткий итог."""

    for result in results:
        print(f"[{result.status}] {result.name}: {result.detail}")


async def _run_migrations_command(args: argparse.Namespace) -> int:
    """Статическая проверка миграций: нарушения останавливают сборку."""

    baseline = args.baseline
    if baseline is None and not args.all:
        url = args.database_url or get_settings().database_url
        try:
            connection = await asyncpg.connect(_dsn(url))
        except Exception as exc:
            print(
                f"не удалось подключиться к базе: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            print("укажите ревизию явно: --baseline <ревизия>", file=sys.stderr)
            return 2
        try:
            baseline = await _read_revision(connection)
        finally:
            await connection.close()
        if baseline is None:
            print(
                "в базе нет таблицы alembic_version: база не поднята миграциями",
                file=sys.stderr,
            )
            return 2
    violations, warnings = check_migrations(args.versions_dir, baseline=baseline)
    for warning in warnings:
        print(f"предупреждение: {warning}")
    if violations:
        print("РАЗРУШАЮЩИЕ ОПЕРАЦИИ БЕЗ ОТМЕТКИ О ДЕПРЕКАЦИИ:")
        for violation in violations:
            print(f" - {violation}")
        return 1
    scope = "все миграции" if baseline is None else f"миграции новее {baseline}"
    print(f"Проверены {scope}: разрушающих операций без отметки о депрекации нет")
    return 0


async def _run_upgrade_path_command(args: argparse.Namespace) -> int:
    """Полный путь обновления: расхождение даёт ненулевой код возврата."""

    url = args.database_url or get_settings().database_url
    results = await run_upgrade_path(
        database_url=url,
        fixture=args.fixture,
        versions_dir=args.versions_dir,
        apply_fixture=not args.skip_fixture,
        require_e2e=args.require_e2e,
        e2e_runner=args.e2e_runner,
    )
    _print_results(results)
    if any(result.failed for result in results):
        print("ПРОВЕРКА АПГРЕЙДА НЕ ПРОЙДЕНА")
        return 1
    if any(result.status == STATUS_SKIPPED for result in results):
        print("Проверка апгрейда пройдена с пропущенными шагами")
        return 0
    print("Проверка апгрейда пройдена")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Разбор аргументов командной строки."""

    parser = argparse.ArgumentParser(description="Проверка апгрейда с предыдущего релиза")
    commands = parser.add_subparsers(dest="command", required=True)

    migrations = commands.add_parser(
        "migrations", help="статическая проверка новых миграций на разрушающие операции"
    )
    migrations.add_argument("--baseline", help="ревизия предыдущего релиза")
    migrations.add_argument("--all", action="store_true", help="проверить все миграции")
    migrations.add_argument("--database-url", help="база с ревизией предыдущего релиза")
    migrations.add_argument("--versions-dir", type=Path, default=VERSIONS_DIR)

    upgrade = commands.add_parser("upgrade-path", help="проверка пути обновления установки")
    upgrade.add_argument("--database-url", help="база предыдущего релиза")
    upgrade.add_argument("--fixture", type=Path, default=FIXTURE_DIR / "v0011_approvals.sql")
    upgrade.add_argument("--versions-dir", type=Path, default=VERSIONS_DIR)
    upgrade.add_argument("--e2e-runner", type=Path, default=E2E_RUNNER)
    upgrade.add_argument(
        "--skip-fixture", action="store_true", help="не применять фикстуру состояния"
    )
    upgrade.add_argument(
        "--require-e2e",
        action="store_true",
        help="запустить полный e2e-сценарий и считать его провал нарушением",
    )
    return parser


def main() -> int:
    """Точка входа: разбор аргументов и код возврата."""

    args = _build_parser().parse_args()
    if args.command == "migrations":
        return asyncio.run(_run_migrations_command(args))
    return asyncio.run(_run_upgrade_path_command(args))


if __name__ == "__main__":
    sys.exit(main())
