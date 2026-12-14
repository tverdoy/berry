"""Фикстура состояния предыдущего релиза (задача 7.2).

Фикстура — версионированный SQL с указанием совместимой ревизии схемы. Она
применяется к базе предыдущего релиза и не должна требовать столбцов, которых
на этой ревизии ещё нет.
"""

from __future__ import annotations

import json
import os
import re

import asyncpg  # type: ignore[import-untyped]
import pytest
from app.events.models import Event
from app.identity.models import Project, User, Workspace
from app.office.models import Task
from scripts.upgrade_check import FIXTURE_DIR, collect_migrations, columns_added_after
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

MANIFEST_PATH = FIXTURE_DIR / "manifest.json"


@pytest.fixture(scope="module")
def manifest() -> dict[str, object]:
    """Манифест фикстуры: версия, совместимая ревизия и файл данных."""

    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _fixture_sql(manifest: dict[str, object]) -> str:
    path = FIXTURE_DIR / str(manifest["file"])
    return path.read_text(encoding="utf-8")


def _dsn() -> str:
    return os.environ["BERRY_DATABASE_URL"].replace("+asyncpg", "")


async def _apply_fixture(manifest: dict[str, object]) -> None:
    """Применяет фикстуру к тестовой базе."""

    connection = await asyncpg.connect(_dsn())
    try:
        await connection.execute(_fixture_sql(manifest))
    finally:
        await connection.close()


def test_manifest_declares_version_and_compatible_revision(manifest: dict[str, object]) -> None:
    assert manifest["fixture_version"] == 2
    revision = manifest["schema_revision"]
    assert isinstance(revision, str)
    assert revision
    assert (FIXTURE_DIR / str(manifest["file"])).is_file()
    assert manifest["description"]


def test_compatible_revision_exists_in_migrations(manifest: dict[str, object]) -> None:
    revisions = {migration.revision for migration in collect_migrations()}

    assert str(manifest["schema_revision"]) in revisions


def test_fixture_does_not_use_columns_added_after_the_revision(
    manifest: dict[str, object],
) -> None:
    added = columns_added_after(str(manifest["schema_revision"]))
    sql = _fixture_sql(manifest)
    used_by_table: dict[str, set[str]] = {}
    for match in re.finditer(
        r"INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)",
        sql,
        flags=re.IGNORECASE,
    ):
        table_name = match.group(1).strip().strip('"')
        columns = {col.strip().strip('"') for col in match.group(2).split(",")}
        used_by_table.setdefault(table_name, set()).update(columns)

    for table, column in sorted(added):
        assert column not in used_by_table.get(table, set()), (
            f"фикстура использует столбец {table}.{column} из более новой миграции"
        )


async def test_fixture_applies_and_creates_expected_rows(
    manifest: dict[str, object],
    db_session: AsyncSession,
) -> None:
    await _apply_fixture(manifest)

    session = db_session
    users = await session.execute(select(func.count()).select_from(User))
    workspaces = await session.execute(select(func.count()).select_from(Workspace))
    projects = await session.execute(select(func.count()).select_from(Project))
    tasks = await session.execute(select(func.count()).select_from(Task))
    events = await session.execute(select(func.count()).select_from(Event))

    assert users.scalar_one() == 1
    assert workspaces.scalar_one() == 1
    assert projects.scalar_one() == 1
    assert tasks.scalar_one() == 1
    assert events.scalar_one() == 2


async def test_fixture_rows_keep_fixed_identifiers(
    manifest: dict[str, object],
    db_session: AsyncSession,
) -> None:
    await _apply_fixture(manifest)

    session = db_session
    task = await session.execute(select(Task))
    row = task.scalar_one()

    assert str(row.id) == "55555555-5555-4555-8555-555555555555"
    assert row.status == "in_progress"
    assert row.current_role == "ceo"


async def test_fixture_applies_without_changes(manifest: dict[str, object]) -> None:
    """Повторное применение фикстуры не проходит: строки уже есть."""

    await _apply_fixture(manifest)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _apply_fixture(manifest)
