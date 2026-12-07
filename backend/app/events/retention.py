"""Политика удержания: безопасное удаление событий с истёкшим сроком хранения.

Удаляются только события, которые не относятся к классу аудита в пределах срока аудита и
не требуются активным проекциям: перед удалением каждая активная проекция снимает снапшот,
и удаление ограничивается `seq` не выше минимального `base_seq` снапшотов.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import get_settings
from app.core.logging import get_logger
from app.events.models import Event
from app.events.projections import Projection, registered_projections, snapshot_projection

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RetentionResult:
    deleted: int
    protected_by_projections: int
    boundary_seq: int | None
    default_cutoff: datetime
    audit_cutoff: datetime
    metrics_cutoff: datetime


def _expired_condition(
    default_cutoff: datetime, audit_cutoff: datetime, metrics_cutoff: datetime
) -> ColumnElement[bool]:
    return or_(
        and_(Event.retention_class == "default", Event.occurred_at < default_cutoff),
        and_(Event.retention_class == "audit", Event.occurred_at < audit_cutoff),
        and_(Event.retention_class == "metrics", Event.occurred_at < metrics_cutoff),
    )


async def apply_retention(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    audit_retention_days: int | None = None,
    metrics_retention_days: int | None = None,
    projections: list[Projection] | None = None,
) -> RetentionResult:
    """Применяет политику удержания в текущей транзакции."""

    settings = get_settings()
    moment = now or datetime.now(UTC)
    default_days = retention_days if retention_days is not None else settings.event_retention_days
    audit_days = (
        audit_retention_days if audit_retention_days is not None else settings.audit_retention_days
    )
    metrics_days = (
        metrics_retention_days
        if metrics_retention_days is not None
        else settings.coo_event_retention_days
    )
    default_cutoff = moment - timedelta(days=default_days)
    audit_cutoff = moment - timedelta(days=audit_days)
    # События класса metrics живут по своему сроку и не попадают под сроки default и audit (D10).
    metrics_cutoff = moment - timedelta(days=metrics_days)

    active = projections if projections is not None else registered_projections()
    boundary: int | None = None
    for projection in active:
        base_seq = await snapshot_projection(session, projection)
        boundary = base_seq if boundary is None else min(boundary, base_seq)

    expired = _expired_condition(default_cutoff, audit_cutoff, metrics_cutoff)
    protected = 0
    if boundary is not None:
        protected = int(
            (
                await session.execute(
                    select(func.count()).select_from(Event).where(expired, Event.seq > boundary)
                )
            ).scalar_one()
        )

    await session.execute(text("SET LOCAL berry.retention = 'on'"))
    stmt = delete(Event).where(expired)
    if boundary is not None:
        stmt = stmt.where(Event.seq <= boundary)
    result = await session.execute(stmt)
    deleted = result.rowcount if isinstance(result, CursorResult) else 0

    log.info(
        "event_log.retention_applied",
        deleted=deleted,
        protected_by_projections=protected,
        boundary_seq=boundary,
        default_cutoff=default_cutoff.isoformat(),
        audit_cutoff=audit_cutoff.isoformat(),
        metrics_cutoff=metrics_cutoff.isoformat(),
    )
    return RetentionResult(
        deleted=deleted,
        protected_by_projections=protected,
        boundary_seq=boundary,
        default_cutoff=default_cutoff,
        audit_cutoff=audit_cutoff,
        metrics_cutoff=metrics_cutoff,
    )
