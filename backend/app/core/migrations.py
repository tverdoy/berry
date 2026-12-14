"""Состояние схемы БД: текущая и требуемая версии миграций (для readiness)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


@lru_cache(maxsize=1)
def get_expected_head() -> str | None:
    """Возвращает кэшированную head-ревизию из каталога миграций."""

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    script = ScriptDirectory.from_config(config)
    return script.get_current_head()


async def get_current_revision(session: AsyncSession) -> str | None:
    """Возвращает применённую ревизию из таблицы alembic_version."""

    result = await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
    row = result.first()
    if row is None:
        return None
    return str(row[0])
