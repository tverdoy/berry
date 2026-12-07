"""Отставание миграций: сколько ревизий Alembic не применено к схеме базы (D8).

Метрика нужна алерту об отставании миграций: без неё расхождение схемы базы и кода
видно только по неуспешному readiness, а по журналу — не всегда.
"""

from __future__ import annotations

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.migrations import MIGRATIONS_DIR, get_current_revision, get_expected_head


def _script_directory() -> ScriptDirectory:
    """Каталог миграций: тот же, что и у проверки готовности."""

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(config)


def _applied_revisions(script: ScriptDirectory, current: str) -> set[str]:
    """Ревизии, уже применённые к базе: текущая и все её предки."""

    by_revision = {revision.revision: revision for revision in script.walk_revisions()}
    applied: set[str] = set()
    revision: str | None = current
    while revision is not None and revision in by_revision and revision not in applied:
        applied.add(revision)
        down_revision = by_revision[revision].down_revision
        # Ветвление миграций задаётся списком: предком такого узла не является ни одна
        # ревизия, поэтому обход останавливается.
        revision = down_revision if isinstance(down_revision, str) else None
    return applied


async def pending_migrations(session: AsyncSession) -> int:
    """Число ревизий миграций, не применённых к схеме базы."""

    expected = get_expected_head()
    if expected is None:
        return 0
    current = await get_current_revision(session)
    if current == expected:
        return 0
    script = _script_directory()
    known = {revision.revision for revision in script.walk_revisions()}
    applied = _applied_revisions(script, current) if current is not None else set()
    return len(known - applied)
