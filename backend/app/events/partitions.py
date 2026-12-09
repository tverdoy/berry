"""Управление 2-уровневыми месячными партициями таблицы `events` (v2, D10)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger

log = get_logger(__name__)

RETENTION_CLASSES: tuple[str, ...] = ("default", "audit", "metrics")
MONTHLY_PARTITION_RE = re.compile(r"^events_(default|audit|metrics)_(\d{4})_(\d{2})$")
ENSURE_PARTITIONS_JOB = "events.ensure_partitions"


@dataclass(frozen=True, slots=True)
class MonthlyPartition:
    """Месячная партиция журнала событий с границами UTC `[start, end)`."""

    name: str
    parent_name: str
    retention_class: str
    year: int
    month: int
    start: datetime
    end: datetime


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def month_bounds(moment: datetime) -> tuple[datetime, datetime, int, int]:
    """Возвращает границы UTC-месяца `[start, end)` и пару `(year, month)`."""

    utc = moment.astimezone(UTC)
    start = datetime(utc.year, utc.month, 1, tzinfo=UTC)
    next_year, next_month = _shift_month(utc.year, utc.month, 1)
    end = datetime(next_year, next_month, 1, tzinfo=UTC)
    return start, end, utc.year, utc.month


def partition_name(retention_class: str, year: int, month: int) -> str:
    """Имя месячной партиции `events_<class>_<YYYY>_<MM>`."""

    if retention_class not in RETENTION_CLASSES:
        raise ValueError(f"Недопустимый класс удержания: {retention_class}")
    return f"events_{retention_class}_{year:04d}_{month:02d}"


async def ensure_partition_for(
    session: AsyncSession,
    *,
    retention_class: str,
    occurred_at: datetime,
) -> str:
    """Гарантирует существование месячной партиции для `(retention_class, occurred_at)`.

    Если партиция уже существует (`to_regclass`), DDL не выполняется (безопасно для `berry_app`).
    """

    start, end, year, month = month_bounds(occurred_at)
    name = partition_name(retention_class, year, month)
    parent = f"events_{retention_class}"

    existing = (await session.execute(text("SELECT to_regclass(:name)"), {"name": name})).scalar()
    if existing is not None:
        return name

    # Имена проверены по белому списку RETENTION_CLASSES и целочисленным year/month.
    await session.execute(
        text(
            f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF {parent} "
            f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
        )
    )
    # Применяем ролевые права/владельца к новой партиции (если роли существуют и есть права).
    await session.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'berry_app') THEN
                    REVOKE UPDATE, DELETE, TRUNCATE ON {name} FROM berry_app;
                    GRANT SELECT, INSERT ON {name} TO berry_app;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'berry_retention') THEN
                    ALTER TABLE {name} OWNER TO berry_retention;
                END IF;
            EXCEPTION WHEN insufficient_privilege THEN
                NULL;
            END $$;
            """  # noqa: S608 - имя партиции сформировано из whitelist класса и чисел year/month
        )
    )
    return name


async def ensure_event_partitions(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    months_back: int = 0,
    months_ahead: int = 3,
) -> list[str]:
    """Заблаговременно создаёт месячные партиции для всех трёх классов удержания."""

    moment = (now or datetime.now(UTC)).astimezone(UTC)
    created: list[str] = []
    for delta in range(-months_back, months_ahead + 1):
        year, month = _shift_month(moment.year, moment.month, delta)
        target_moment = datetime(year, month, 1, tzinfo=UTC)
        for retention_class in RETENTION_CLASSES:
            name = partition_name(retention_class, year, month)
            existed = (
                await session.execute(text("SELECT to_regclass(:name)"), {"name": name})
            ).scalar() is not None
            await ensure_partition_for(
                session, retention_class=retention_class, occurred_at=target_moment
            )
            if not existed:
                created.append(name)
    if created:
        log.info("event_log.partitions_ensured", created_count=len(created), partitions=created)
    return created


async def list_monthly_partitions(session: AsyncSession) -> list[MonthlyPartition]:
    """Возвращает все присоединённые месячные партиции `events`, отсортированные по времени."""

    result = await session.execute(
        text(
            """
            SELECT c.relname AS child_name, p.relname AS parent_name
            FROM pg_inherits i
            JOIN pg_class c ON c.oid = i.inhrelid
            JOIN pg_class p ON p.oid = i.inhparent
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND p.relname IN ('events_default', 'events_audit', 'events_metrics')
            ORDER BY c.relname
            """
        )
    )
    partitions: list[MonthlyPartition] = []
    for row in result.all():
        child_name = str(row[0])
        parent_name = str(row[1])
        match = MONTHLY_PARTITION_RE.fullmatch(child_name)
        if match is None:
            continue
        retention_class = match.group(1)
        year = int(match.group(2))
        month = int(match.group(3))
        start = datetime(year, month, 1, tzinfo=UTC)
        next_year, next_month = _shift_month(year, month, 1)
        end = datetime(next_year, next_month, 1, tzinfo=UTC)
        partitions.append(
            MonthlyPartition(
                name=child_name,
                parent_name=parent_name,
                retention_class=retention_class,
                year=year,
                month=month,
                start=start,
                end=end,
            )
        )
    partitions.sort(key=lambda item: (item.start, item.retention_class))
    return partitions
