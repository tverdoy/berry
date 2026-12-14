#!/usr/bin/env python3
"""Статический линтер безопасности SQL-миграций PostgreSQL (`backend/sql_migrations/*.sql`).

Правила:
- MIG-001: Обязательно наличие базовой схемы `0001_initial_schema.sql`.
- MIG-002: Строгое именование `NNNN_<name>.sql` с уникальными и монотонными числовыми
  префиксами (`0001`, `0002`, ... без дублей и пропусков).
- MIG-003: Запрет psql backslash meta-команд (`^\\...`, например `\\restrict`, `\\connect`)
  во всех SQL-миграциях.
- MIG-004: Сохранение append-only защиты журнала событий: `0001_initial_schema.sql` обязан
  определять функцию и триггер `events_append_only` на `events`, а инкрементальные миграции
  не могут удалять их без явной аннотации `-- berry-migration-allow: <reason>`.
- MIG-005..MIG-008 (для инкрементальных миграций `NNNN >= 0002`): запрет разрушительных
  и тяжёлых по блокировкам операций без явной аннотации `-- berry-migration-allow: <reason>`:
  * `DROP COLUMN` (MIG-005);
  * `RENAME COLUMN` (MIG-006);
  * `ALTER TABLE ... ALTER COLUMN ... SET NOT NULL` без expand/contract
    `CHECK (<col> IS NOT NULL) NOT VALID` + `VALIDATE CONSTRAINT` (MIG-007);
  * `CREATE [UNIQUE] INDEX` без `CONCURRENTLY` на существующих непартиционированных
    таблицах (MIG-008).
- MIG-009: Аннотация `-- berry-migration-allow: <reason>` обязана содержать непустую причину.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

BASELINE_FILENAME = "0001_initial_schema.sql"
MIGRATION_NAME_RE = re.compile(r"^(\d{4})_[a-z0-9][a-z0-9_]*\.sql$")
ALLOW_ANNOTATION_RE = re.compile(r"--\s*berry-migration-allow\s*:(.*)$", re.IGNORECASE)
DOLLAR_TAG_RE = re.compile(r"^\$([a-zA-Z_][a-zA-Z0-9_]*)?\$")

IDENT_PART = r'(?:"[^"]+"|[a-zA-Z_][a-zA-Z0-9_$]*)'
QUALIFIED_IDENT = rf"(?:{IDENT_PART}\.)?{IDENT_PART}"

CREATE_TABLE_RE = re.compile(
    rf"\bCREATE\s+(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP|TEMPORARY|UNLOGGED\s+)?"
    rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<table>{QUALIFIED_IDENT})\b",
    re.IGNORECASE,
)
PARTITION_BY_RE = re.compile(r"\bPARTITION\s+BY\b", re.IGNORECASE)

EVENTS_FUNC_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:public\.)?events_append_only\s*\(\s*\)",
    re.IGNORECASE,
)
EVENTS_TRIGGER_RE = re.compile(
    r"\bCREATE\s+TRIGGER\s+events_append_only\s+BEFORE\s+"
    r"(?:DELETE\s+OR\s+UPDATE|UPDATE\s+OR\s+DELETE)\s+ON\s+(?:public\.)?events\b",
    re.IGNORECASE,
)
DROP_EVENTS_APPEND_ONLY_RE = re.compile(
    r"\bDROP\s+(?:TRIGGER|FUNCTION)\s+(?:IF\s+EXISTS\s+)?"
    r"(?:public\.)?events_append_only\b",
    re.IGNORECASE,
)

ALTER_TABLE_RE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{QUALIFIED_IDENT})\b",
    re.IGNORECASE,
)
DROP_COLUMN_RE = re.compile(r"\bDROP\s+COLUMN\b", re.IGNORECASE)
RENAME_COLUMN_RE = re.compile(
    rf"\bRENAME\s+(?:COLUMN\s+|(?!TO\b|CONSTRAINT\b){IDENT_PART}\s+TO\b)",
    re.IGNORECASE,
)
ADD_NOT_NULL_CHECK_RE = re.compile(
    rf"\bADD\s+(?:CONSTRAINT\s+(?P<cname>{IDENT_PART})\s+)?"
    rf"CHECK\s*\(\s*\(?\s*(?P<col>{IDENT_PART})\s+IS\s+NOT\s+NULL\s*\)?\s*\)"
    rf"(?P<not_valid>\s+NOT\s+VALID)?\b",
    re.IGNORECASE,
)
VALIDATE_CONSTRAINT_RE = re.compile(
    rf"\bVALIDATE\s+CONSTRAINT\s+(?P<cname>{IDENT_PART})\b",
    re.IGNORECASE,
)
DROP_CONSTRAINT_RE = re.compile(
    rf"\bDROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?(?P<cname>{IDENT_PART})\b",
    re.IGNORECASE,
)
SET_NOT_NULL_RE = re.compile(
    rf"\bALTER\s+(?:COLUMN\s+)?(?P<col>{IDENT_PART})\s+SET\s+NOT\s+NULL\b",
    re.IGNORECASE,
)
CREATE_INDEX_RE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+"
    r"(?P<concurrently>CONCURRENTLY\s+)?"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    rf"(?:(?!ON\b)(?P<index_name>{IDENT_PART})\s+)?"
    rf"ON\s+(?:ONLY\s+)?(?P<table>{QUALIFIED_IDENT})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Violation:
    """Нарушение статического правила безопасности миграции."""

    rule: str
    file: str
    line: int
    message: str


@dataclass(frozen=True)
class SqlStatement:
    """Разобранный SQL-оператор с комментариями и очищенным кодом."""

    start_line: int
    normalized_sql: str
    comments: tuple[tuple[int, str], ...]


def _normalize_ident(raw: str) -> str:
    """Убирает префикс схемы и кавычки идентификатора PostgreSQL."""
    parts = raw.strip().split(".")
    leaf = parts[-1].strip()
    if len(leaf) >= 2 and leaf[0] == '"' and leaf[-1] == '"':
        leaf = leaf[1:-1].replace('""', '"')
    return leaf.lower()


def _parse_statements_and_check_meta(
    text: str,
    rel_file: str,
) -> tuple[list[SqlStatement], list[Violation]]:
    """Разбивает SQL-файл на операторы, одновременно проверяя psql-метакоманды."""
    statements: list[SqlStatement] = []
    violations: list[Violation] = []

    n = len(text)
    i = 0
    line = 1
    at_line_start = True

    stmt_chars: list[str] = []
    stmt_start_line: int | None = None
    stmt_comments: list[tuple[int, str]] = []
    leading_comments: list[tuple[int, str]] = []
    blank_lines_since_comment = 0
    last_flushed_line: int | None = None

    def flush_statement() -> None:
        nonlocal stmt_chars, stmt_start_line, stmt_comments, leading_comments, last_flushed_line
        sql = "".join(stmt_chars).strip()
        if sql and stmt_start_line is not None:
            statements.append(
                SqlStatement(
                    start_line=stmt_start_line,
                    normalized_sql=sql,
                    comments=tuple(leading_comments + stmt_comments),
                )
            )
            last_flushed_line = line
        stmt_chars = []
        stmt_start_line = None
        stmt_comments = []
        leading_comments = []

    while i < n:
        ch = text[i]

        # Перевод строки
        if ch == "\n":
            line += 1
            at_line_start = True
            last_flushed_line = None
            if stmt_start_line is not None:
                stmt_chars.append("\n")
            else:
                blank_lines_since_comment += 1
                if blank_lines_since_comment >= 2:
                    # Пустая строка сбрасывает привязку предыдущего блока комментариев.
                    leading_comments = []
            i += 1
            continue

        if ch == "\r":
            i += 1
            continue

        # Горизонтальные пробелы
        if ch in (" ", "\t"):
            if stmt_start_line is not None:
                stmt_chars.append(ch)
            i += 1
            continue

        # Метакоманда psql в начале строки вне строк и комментариев
        if at_line_start and ch == "\\":
            eol = text.find("\n", i)
            cmd_preview = (text[i:] if eol == -1 else text[i:eol]).strip()
            violations.append(
                Violation(
                    rule="MIG-003",
                    file=rel_file,
                    line=line,
                    message=(
                        f"Запрещённая метакоманда psql '{cmd_preview[:40]}': "
                        "SQL-миграции обязаны выполняться чистым драйвером без psql."
                    ),
                )
            )
            at_line_start = False
            i = n if eol == -1 else eol
            continue

        at_line_start = False

        # Однострочный комментарий `-- ...`
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            eol = text.find("\n", i)
            comment_text = text[i:] if eol == -1 else text[i:eol]
            if stmt_start_line is None:
                if last_flushed_line == line and statements:
                    prev = statements[-1]
                    statements[-1] = SqlStatement(
                        start_line=prev.start_line,
                        normalized_sql=prev.normalized_sql,
                        comments=prev.comments + ((line, comment_text),),
                    )
                else:
                    leading_comments.append((line, comment_text))
                    blank_lines_since_comment = 0
            else:
                stmt_comments.append((line, comment_text))
                stmt_chars.append(" ")
            i = n if eol == -1 else eol
            continue

        # Блочный комментарий `/* ... */` (с поддержкой вложенности PostgreSQL)
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            start_comment_line = line
            start_idx = i
            i += 2
            while i < n and depth > 0:
                if text[i] == "\n":
                    line += 1
                    i += 1
                elif text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            comment_text = text[start_idx:i]
            if stmt_start_line is None:
                leading_comments.append((start_comment_line, comment_text))
                blank_lines_since_comment = 0
            else:
                stmt_comments.append((start_comment_line, comment_text))
                stmt_chars.append(" ")
            continue

        # Одинарно-кавычковая строка `'...'`
        if ch == "'":
            if stmt_start_line is None:
                stmt_start_line = line
            stmt_chars.append("''")
            i += 1
            while i < n:
                if text[i] == "\n":
                    line += 1
                    i += 1
                elif text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            continue

        # Двойные кавычки идентификатора `"..."` (сохраняем текст для разбора имён)
        if ch == '"':
            if stmt_start_line is None:
                stmt_start_line = line
            start_idx = i
            i += 1
            while i < n:
                if text[i] == "\n":
                    line += 1
                    i += 1
                elif text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            stmt_chars.append(text[start_idx:i])
            continue

        # Dollar-quoted строка `$$...$$` или `$tag$...$tag$`
        if ch == "$":
            tag_match = DOLLAR_TAG_RE.match(text[i:])
            if tag_match is not None:
                tag = tag_match.group(0)
                if stmt_start_line is None:
                    stmt_start_line = line
                stmt_chars.append("$$ $$")
                i += len(tag)
                end_pos = text.find(tag, i)
                if end_pos == -1:
                    line += text[i:].count("\n")
                    i = n
                else:
                    line += text[i:end_pos].count("\n")
                    i = end_pos + len(tag)
                continue

        # Конец оператора `;`
        if ch == ";":
            flush_statement()
            i += 1
            continue

        if stmt_start_line is None:
            stmt_start_line = line
        stmt_chars.append(ch)
        i += 1

    flush_statement()
    return statements, violations


def _extract_allow_annotation(
    stmt: SqlStatement,
    rel_file: str,
) -> tuple[bool, list[Violation]]:
    """Проверяет наличие аннотации `-- berry-migration-allow: <reason>` у оператора."""
    violations: list[Violation] = []
    allowed = False
    for comment_line, comment_text in stmt.comments:
        for raw_line in comment_text.splitlines():
            match = ALLOW_ANNOTATION_RE.search(raw_line)
            if match is None:
                continue
            reason = match.group(1).strip()
            if not reason:
                violations.append(
                    Violation(
                        rule="MIG-009",
                        file=rel_file,
                        line=comment_line,
                        message=(
                            "Аннотация `-- berry-migration-allow:` обязана содержать "
                            "непустое обоснование `<reason>`."
                        ),
                    )
                )
            else:
                allowed = True
    return allowed, violations


def _update_schema_state(
    stmt: SqlStatement,
    *,
    is_baseline: bool,
    existing_tables: set[str],
    new_tables: set[str],
    partitioned_tables: set[str],
    pending_nn_checks: dict[tuple[str, str], str],
    validated_nn_checks: set[tuple[str, str]],
) -> None:
    """Обновляет отслеживаемое состояние таблиц, партиций и NOT NULL check-ограничений."""
    sql = stmt.normalized_sql

    create_tbl = CREATE_TABLE_RE.search(sql)
    if create_tbl is not None:
        table = _normalize_ident(create_tbl.group("table"))
        if is_baseline:
            existing_tables.add(table)
        else:
            new_tables.add(table)
        if PARTITION_BY_RE.search(sql) is not None:
            partitioned_tables.add(table)
        return

    alter_tbl = ALTER_TABLE_RE.search(sql)
    if alter_tbl is None:
        return
    table = _normalize_ident(alter_tbl.group("table"))

    for chk in ADD_NOT_NULL_CHECK_RE.finditer(sql):
        col = _normalize_ident(chk.group("col"))
        cname_raw = chk.group("cname")
        is_not_valid = chk.group("not_valid") is not None
        if is_not_valid:
            if cname_raw:
                pending_nn_checks[(table, _normalize_ident(cname_raw))] = col
        else:
            validated_nn_checks.add((table, col))

    for val in VALIDATE_CONSTRAINT_RE.finditer(sql):
        cname = _normalize_ident(val.group("cname"))
        col = pending_nn_checks.pop((table, cname), None)
        if col is not None:
            validated_nn_checks.add((table, col))

    for drop_c in DROP_CONSTRAINT_RE.finditer(sql):
        cname = _normalize_ident(drop_c.group("cname"))
        pending_nn_checks.pop((table, cname), None)


def check_migrations(
    migrations_dir: Path,
    *,
    repo_root: Path | None = None,
) -> list[Violation]:
    """Проверяет все файлы `*.sql` в каталоге миграций и возвращает список нарушений."""
    violations: list[Violation] = []

    def rel_label(path: Path) -> str:
        if repo_root is not None:
            try:
                return path.relative_to(repo_root).as_posix()
            except ValueError:
                pass
        return path.name

    if not migrations_dir.is_dir():
        return [
            Violation(
                rule="MIG-001",
                file=rel_label(migrations_dir),
                line=1,
                message="Каталог SQL-миграций не найден.",
            )
        ]

    sql_files = sorted(migrations_dir.glob("*.sql"))
    baseline_path = migrations_dir / BASELINE_FILENAME
    if not baseline_path.is_file():
        violations.append(
            Violation(
                rule="MIG-001",
                file=rel_label(baseline_path),
                line=1,
                message=f"Отсутствует базовая миграция `{BASELINE_FILENAME}`.",
            )
        )

    parsed_files: list[tuple[int, Path]] = []
    seen_prefixes: dict[int, str] = {}

    for path in sql_files:
        match = MIGRATION_NAME_RE.match(path.name)
        if match is None:
            violations.append(
                Violation(
                    rule="MIG-002",
                    file=rel_label(path),
                    line=1,
                    message=(
                        f"Некорректное имя файла миграции `{path.name}`: "
                        "ожидается формат `NNNN_<snake_case>.sql`."
                    ),
                )
            )
            continue
        prefix = int(match.group(1))
        if prefix == 0:
            violations.append(
                Violation(
                    rule="MIG-002",
                    file=rel_label(path),
                    line=1,
                    message="Числовой префикс миграции должен начинаться с `0001`.",
                )
            )
            continue
        if prefix in seen_prefixes:
            violations.append(
                Violation(
                    rule="MIG-002",
                    file=rel_label(path),
                    line=1,
                    message=(
                        f"Дублирующийся числовой префикс `{prefix:04d}`: "
                        f"конфликт с `{seen_prefixes[prefix]}`."
                    ),
                )
            )
            continue
        seen_prefixes[prefix] = path.name
        parsed_files.append((prefix, path))

    parsed_files.sort(key=lambda item: (item[0], item[1].name))

    # Проверка монотонности нумерации (0001, 0002, ..., без пропусков)
    expected_prefix = 1
    for prefix, path in parsed_files:
        if prefix != expected_prefix:
            violations.append(
                Violation(
                    rule="MIG-002",
                    file=rel_label(path),
                    line=1,
                    message=(
                        f"Нарушена монотонная нумерация миграций: ожидался префикс "
                        f"`{expected_prefix:04d}`, обнаружен `{prefix:04d}`."
                    ),
                )
            )
            expected_prefix = prefix + 1
        else:
            expected_prefix += 1

    existing_tables: set[str] = set()
    partitioned_tables: set[str] = set()
    pending_nn_checks: dict[tuple[str, str], str] = {}
    validated_nn_checks: set[tuple[str, str]] = set()

    for prefix, path in parsed_files:
        rel_file = rel_label(path)
        raw_text = path.read_text(encoding="utf-8")
        statements, meta_violations = _parse_statements_and_check_meta(raw_text, rel_file)
        violations.extend(meta_violations)

        is_baseline = prefix == 1 and path.name == BASELINE_FILENAME
        if is_baseline:
            has_func = any(EVENTS_FUNC_RE.search(s.normalized_sql) for s in statements)
            has_trigger = any(EVENTS_TRIGGER_RE.search(s.normalized_sql) for s in statements)
            if not has_func:
                violations.append(
                    Violation(
                        rule="MIG-004",
                        file=rel_file,
                        line=1,
                        message=(
                            "В базовой схеме отсутствует триггерная функция "
                            "`events_append_only()`."
                        ),
                    )
                )
            if not has_trigger:
                violations.append(
                    Violation(
                        rule="MIG-004",
                        file=rel_file,
                        line=1,
                        message=(
                            "В базовой схеме отсутствует триггер `events_append_only` "
                            "на `BEFORE DELETE OR UPDATE ON public.events`."
                        ),
                    )
                )
            for stmt in statements:
                _update_schema_state(
                    stmt,
                    is_baseline=True,
                    existing_tables=existing_tables,
                    new_tables=existing_tables,
                    partitioned_tables=partitioned_tables,
                    pending_nn_checks=pending_nn_checks,
                    validated_nn_checks=validated_nn_checks,
                )
            continue

        # Инкрементальная миграция (NNNN >= 0002)
        new_tables_in_migration: set[str] = set()
        for stmt in statements:
            sql = stmt.normalized_sql
            allowed, allow_errors = _extract_allow_annotation(stmt, rel_file)
            violations.extend(allow_errors)

            if not allowed:
                if DROP_EVENTS_APPEND_ONLY_RE.search(sql):
                    violations.append(
                        Violation(
                            rule="MIG-004",
                            file=rel_file,
                            line=stmt.start_line,
                            message=(
                                "Запрещено удалять триггер или функцию `events_append_only` "
                                "без `-- berry-migration-allow: <reason>`."
                            ),
                        )
                    )

                if DROP_COLUMN_RE.search(sql):
                    violations.append(
                        Violation(
                            rule="MIG-005",
                            file=rel_file,
                            line=stmt.start_line,
                            message=(
                                "Запрещён `DROP COLUMN` в инкрементальной миграции без "
                                "аннотации `-- berry-migration-allow: <reason>` "
                                "(используйте expand/contract в отдельном релизе)."
                            ),
                        )
                    )

                if RENAME_COLUMN_RE.search(sql):
                    violations.append(
                        Violation(
                            rule="MIG-006",
                            file=rel_file,
                            line=stmt.start_line,
                            message=(
                                "Запрещён `RENAME COLUMN` в инкрементальной миграции без "
                                "аннотации `-- berry-migration-allow: <reason>` "
                                "(ломает zero-downtime совместимость со старой версией API)."
                            ),
                        )
                    )

                alter_tbl = ALTER_TABLE_RE.search(sql)
                if alter_tbl is not None:
                    table = _normalize_ident(alter_tbl.group("table"))
                    for set_nn in SET_NOT_NULL_RE.finditer(sql):
                        col = _normalize_ident(set_nn.group("col"))
                        if (
                            table not in new_tables_in_migration
                            and (table, col) not in validated_nn_checks
                        ):
                            violations.append(
                                Violation(
                                    rule="MIG-007",
                                    file=rel_file,
                                    line=stmt.start_line,
                                    message=(
                                        f"`ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL` "
                                        "без предварительного expand/contract "
                                        f"`CHECK ({col} IS NOT NULL) NOT VALID` + "
                                        "`VALIDATE CONSTRAINT` берёт ACCESS EXCLUSIVE lock с полным "
                                        "сканом таблицы; добавьте check-ограничение или "
                                        "`-- berry-migration-allow: <reason>`."
                                    ),
                                )
                            )

                idx_match = CREATE_INDEX_RE.search(sql)
                if idx_match is not None and idx_match.group("concurrently") is None:
                    table = _normalize_ident(idx_match.group("table"))
                    if (
                        table not in partitioned_tables
                        and table not in new_tables_in_migration
                    ):
                        violations.append(
                            Violation(
                                rule="MIG-008",
                                file=rel_file,
                                line=stmt.start_line,
                                message=(
                                    f"`CREATE INDEX` на существующей непартиционированной таблице "
                                    f"`{table}` без `CONCURRENTLY` блокирует запись; используйте "
                                    "`CREATE [UNIQUE] INDEX CONCURRENTLY` или "
                                    "`-- berry-migration-allow: <reason>`."
                                ),
                            )
                        )

            _update_schema_state(
                stmt,
                is_baseline=False,
                existing_tables=existing_tables,
                new_tables=new_tables_in_migration,
                partitioned_tables=partitioned_tables,
                pending_nn_checks=pending_nn_checks,
                validated_nn_checks=validated_nn_checks,
            )

        existing_tables.update(new_tables_in_migration)

    return violations


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI статического линтера SQL-миграций."""
    parser = argparse.ArgumentParser(
        description="Статическая проверка безопасности SQL-миграций berry."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Путь к корню репозитория (по умолчанию определяется автоматически).",
    )
    parser.add_argument(
        "--migrations-dir",
        type=Path,
        default=None,
        help="Явный путь к каталогу SQL-миграций (по умолчанию backend/sql_migrations).",
    )
    args = parser.parse_args(argv)

    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    migrations_dir = (
        args.migrations_dir.resolve()
        if args.migrations_dir is not None
        else repo_root / "backend" / "sql_migrations"
    )

    violations = check_migrations(migrations_dir, repo_root=repo_root)
    if violations:
        print(f"[FAIL ({len(violations)})] migrations")
        for item in violations:
            print(f"  - [{item.rule}] {item.file}:{item.line}: {item.message}")
        return 1

    sql_count = len(list(migrations_dir.glob("*.sql")))
    print(f"[OK] migrations ({sql_count} SQL-файл(ов) проверено)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
