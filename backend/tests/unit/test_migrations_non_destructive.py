"""Статическая проверка миграций на разрушающие операции (D14, задача 7.1).

Проверка ищет в новых миграциях удаление столбца или таблицы, переименование и смену
типа столбца. Для такой операции миграция обязана содержать явную отметку о
депрекации в описании, иначе сборка останавливается.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.upgrade_check import (
    VERSIONS_DIR,
    ancestor_revisions,
    check_migrations,
    collect_migrations,
    parse_migration,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "previous_release"

MIGRATION_TEMPLATE = '''"""{description}

Revision ID: {revision}
Revises: 0011_approvals
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "{revision}"
down_revision: str | None = "0011_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
{body}


def downgrade() -> None:
    pass
'''


def _write_migration(directory: Path, revision: str, body: str, description: str) -> Path:
    """Пишет миграцию с заданным телом и описанием."""

    path = directory / f"{revision}.py"
    path.write_text(
        MIGRATION_TEMPLATE.format(
            description=description,
            revision=revision,
            body=body,
        ),
        encoding="utf-8",
    )
    return path


def test_drop_column_without_deprecation_note_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9001_drop_column",
        '    op.drop_column("tasks", "description")',
        "Убирает столбец описания задачи",
    )

    violations, warnings = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "9001_drop_column.py" in violations[0]
    assert "удаление столбца" in violations[0]
    assert "депрекации" in violations[0]
    assert not warnings


def test_drop_table_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9002_drop_table",
        '    op.drop_table("legacy_notes")',
        "Убирает устаревшую таблицу",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "удаление таблицы" in violations[0]


def test_rename_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9003_rename",
        '    op.rename_table("tool_approvals", "approvals")',
        "Переименовывает таблицу подтверждений",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "переименование объекта" in violations[0]


def test_type_change_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9004_type_change",
        '    op.alter_column("tasks", "title", type_=sa.String(length=1024),'
        " existing_type=sa.String())",
        "Расширяет столбец названия задачи",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "изменение типа столбца" in violations[0]


def test_nullable_alter_column_is_not_a_type_change(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9005_nullable",
        '    op.alter_column("tasks", "description", existing_type=sa.Text(), nullable=True)',
        "Разрешает пустое описание задачи",
    )

    violations, warnings = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations
    assert not warnings


def test_raw_sql_drop_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9006_raw_sql",
        '    op.execute(sa.text("DROP TABLE legacy_notes"))',
        "Убирает устаревшую таблицу сырым SQL",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "удаление таблицы" in violations[0]


def test_expand_migration_passes(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9007_expand",
        '    op.add_column("tasks", sa.Column("summary", sa.Text(), nullable=True))\n'
        "    op.create_index(\n"
        '        "ix_tasks_summary", "tasks", ["summary"], postgresql_concurrently=True\n'
        "    )",
        "Добавляет столбец и неблокирующий индекс",
    )

    violations, warnings = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations
    assert not warnings


def test_alter_column_new_column_name_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9010_rename_col",
        '    op.alter_column("tasks", "title", new_column_name="subject")',
        "Переименовывает столбец через реальный API Alembic",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "переименование объекта" in violations[0]


def test_alter_column_nullable_false_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9011_not_null",
        '    op.alter_column("tasks", "description", existing_type=sa.Text(), nullable=False)',
        "Ужесточает NOT NULL",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "NOT NULL" in violations[0]


def test_add_column_not_null_without_default_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9012_add_not_null",
        '    op.add_column("tasks", sa.Column("priority", sa.Integer(), nullable=False))',
        "Добавляет NOT NULL без server_default",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "NOT NULL" in violations[0]


def test_add_column_not_null_with_server_default_passes(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9013_add_default",
        "    op.add_column(\n"
        '        "tasks", sa.Column("priority", sa.Integer(), nullable=False, server_default="0")\n'
        "    )",
        "Добавляет NOT NULL с server_default",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations


def test_batch_alter_table_is_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9014_batch",
        '    with op.batch_alter_table("tasks") as batch:\n'
        '        batch.add_column(sa.Column("x", sa.Text(), nullable=True))',
        "Использует batch_alter_table",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert violations
    assert "batch_alter_table" in violations[0]


def test_direct_text_raw_sql_and_blocking_index_are_reported(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9015_raw_and_idx",
        '    op.execute(text("ALTER TABLE tasks ALTER COLUMN title SET NOT NULL"))\n'
        '    op.create_index("ix_tasks_title", "tasks", ["title"])',
        "Сырой text() и блокирующий индекс",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert len(violations) == 2
    assert any("NOT NULL" in v for v in violations)
    assert any("CONCURRENTLY" in v for v in violations)


def test_index_on_newly_created_table_passes(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9016_new_table",
        '    op.create_table("new_items", sa.Column("id", sa.UUID(), primary_key=True))\n'
        '    op.create_index("ix_new_items_id", "new_items", ["id"])',
        "Новая таблица с индексом",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations


def test_deprecation_note_allows_destructive_operation(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "9008_deprecated",
        '    op.drop_column("tasks", "description")',
        "Убирает столбец описания задачи. DEPRECATED: столбец не используется.",
    )

    violations, warnings = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations
    assert warnings
    assert "депрекации" in warnings[0]


def test_operations_in_downgrade_are_not_checked(tmp_path: Path) -> None:
    path = tmp_path / "9009_downgrade_only.py"
    path.write_text(
        MIGRATION_TEMPLATE.format(
            description="Расширение схемы",
            revision="9009_downgrade_only",
            body='    op.add_column("tasks", sa.Column("summary", sa.Text(), nullable=True))',
        ).replace(
            "def downgrade() -> None:\n    pass",
            'def downgrade() -> None:\n    op.drop_column("tasks", "summary")',
        ),
        encoding="utf-8",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert not violations


def test_only_migrations_after_baseline_are_checked(tmp_path: Path) -> None:
    _write_migration(
        tmp_path,
        "0011_approvals",
        '    op.rename_table("tool_approvals", "approvals")',
        "Единая сущность подтверждений",
    )
    _write_migration(
        tmp_path,
        "0012_office",
        '    op.drop_column("tasks", "description")',
        "Убирает столбец описания задачи",
    )

    violations, _ = check_migrations(tmp_path, baseline="0011_approvals")

    assert len(violations) == 1
    assert "0012_office.py" in violations[0]


def test_ancestor_revisions_include_baseline() -> None:
    migrations = collect_migrations(VERSIONS_DIR)

    known = ancestor_revisions(migrations, "0011_approvals")

    assert "0011_approvals" in known
    assert "0010_office_core" in known
    assert "0001_foundation" in known


def test_repository_migrations_are_parsed() -> None:
    migrations = collect_migrations(VERSIONS_DIR)

    assert migrations
    revisions = [migration.revision for migration in migrations]
    assert all(revisions), "у каждой миграции объявлена ревизия"
    assert len(set(revisions)) == len(revisions), "ревизии миграций уникальны"


def test_parse_migration_reads_revision_and_description() -> None:
    migration = parse_migration(VERSIONS_DIR / "0011_approvals.py")

    assert migration.revision == "0011_approvals"
    assert migration.down_revision == "0010_office_core"
    assert migration.description


def test_new_migrations_have_no_destructive_operations() -> None:
    """Новые миграции относительно предыдущего релиза разрушающих операций не содержат."""

    manifest = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
    baseline = str(manifest["schema_revision"])

    violations, _ = check_migrations(VERSIONS_DIR, baseline=baseline)

    assert violations == []
