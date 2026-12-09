"""Политика удержания через неблокирующее отсоединение партиций (v2, D10).

Очистка просроченных событий выполняется через `ALTER TABLE ... DETACH PARTITION ...
CONCURRENTLY` + `DROP TABLE` для полностью истёкших месячных партиций соответствующего
класса (`default` >= 90д, `audit` >= 365д, `metrics` >= 365д), не затрагивая другие
классы и не вызывая скачок WAL. Перед удалением проверяется, что ни одно событие в
партиции не требуется активным проекциям (курсор выше минимального `(base_txid, base_seq)`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.events.cursor import EventCursor
from app.events.partitions import (
    ENSURE_PARTITIONS_JOB,
    MonthlyPartition,
    ensure_event_partitions,
    list_monthly_partitions,
)
from app.events.projections import (
    Projection,
    registered_projections,
    snapshot_projection_cursor,
)

log = get_logger(__name__)

IDEMPOTENCY_PURGE_BATCH = 500


@dataclass(frozen=True, slots=True)
class RetentionResult:
    deleted: int
    protected_by_projections: int
    boundary_seq: int | None
    default_cutoff: datetime
    audit_cutoff: datetime
    metrics_cutoff: datetime
    boundary_txid: int | None = None
    detached_partitions: tuple[str, ...] = ()
    idempotency_deleted: int = 0


def _extract_engine(session: AsyncSession) -> AsyncEngine | None:
    bind = session.bind
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    return None


def _cutoff_for(
    retention_class: str,
    *,
    default_cutoff: datetime,
    audit_cutoff: datetime,
    metrics_cutoff: datetime,
) -> datetime:
    if retention_class == "audit":
        return audit_cutoff
    if retention_class == "metrics":
        return metrics_cutoff
    return default_cutoff


async def _partition_protected_count(
    session: AsyncSession,
    partition: MonthlyPartition,
    boundary: EventCursor | None,
) -> int:
    if boundary is None:
        return 0
    # Имя партиции проверено регулярным выражением MONTHLY_PARTITION_RE.
    result = await session.execute(
        text(
            f"SELECT count(*) FROM {partition.name} "  # noqa: S608 - имя проверено MONTHLY_PARTITION_RE
            "WHERE (txid, seq) > (CAST(:txid AS text)::xid8, :seq)"
        ),
        {"txid": str(boundary.txid), "seq": boundary.seq},
    )
    return int(result.scalar_one())


async def _partition_row_count(session: AsyncSession, partition: MonthlyPartition) -> int:
    result = await session.execute(
        text(f"SELECT count(*) FROM {partition.name}")  # noqa: S608 - имя проверено MONTHLY_PARTITION_RE
    )
    return int(result.scalar_one())


async def _detach_and_drop_partition(
    session: AsyncSession,
    partition: MonthlyPartition,
    *,
    engine: AsyncEngine | None,
    use_concurrently: bool,
) -> None:
    if use_concurrently and engine is not None:
        # DETACH PARTITION CONCURRENTLY не может выполняться внутри блока транзакции.
        async with engine.connect() as ac_conn:
            ac_conn = await ac_conn.execution_options(isolation_level="AUTOCOMMIT")
            await ac_conn.execute(
                text(
                    f"ALTER TABLE {partition.parent_name} "
                    f"DETACH PARTITION {partition.name} CONCURRENTLY"
                )
            )
            await ac_conn.execute(text(f"DROP TABLE IF EXISTS {partition.name}"))
    else:
        await session.execute(
            text(f"ALTER TABLE {partition.parent_name} DETACH PARTITION {partition.name}")
        )
        await session.execute(text(f"DROP TABLE IF EXISTS {partition.name}"))


async def _purge_expired_idempotency(
    session: AsyncSession,
    *,
    retention_class: str,
    cutoff: datetime,
    boundary: EventCursor | None,
    batch_size: int = IDEMPOTENCY_PURGE_BATCH,
) -> int:
    """Батчевая очистка просроченных записей `event_idempotency` (<= 500 строк за батч)."""

    total = 0
    while True:
        if boundary is not None:
            result = await session.execute(
                text(
                    """
                    DELETE FROM event_idempotency
                    WHERE (workspace_key, idempotency_key) IN (
                        SELECT workspace_key, idempotency_key
                        FROM event_idempotency
                        WHERE retention_class = :cls
                          AND occurred_at < :cutoff
                          AND event_seq <= :max_seq
                        LIMIT :batch
                    )
                    """
                ),
                {
                    "cls": retention_class,
                    "cutoff": cutoff,
                    "max_seq": boundary.seq,
                    "batch": batch_size,
                },
            )
        else:
            result = await session.execute(
                text(
                    """
                    DELETE FROM event_idempotency
                    WHERE (workspace_key, idempotency_key) IN (
                        SELECT workspace_key, idempotency_key
                        FROM event_idempotency
                        WHERE retention_class = :cls
                          AND occurred_at < :cutoff
                        LIMIT :batch
                    )
                    """
                ),
                {"cls": retention_class, "cutoff": cutoff, "batch": batch_size},
            )
        deleted_batch = int(result.rowcount or 0)  # type: ignore[attr-defined]
        total += deleted_batch
        if deleted_batch < batch_size:
            break
    return total


async def apply_retention(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    audit_retention_days: int | None = None,
    metrics_retention_days: int | None = None,
    projections: list[Projection] | None = None,
) -> RetentionResult:
    """Применяет партиционную политику удержания: DETACH PARTITION CONCURRENTLY + DROP TABLE."""

    settings = get_settings()
    moment = (now or datetime.now(UTC)).astimezone(UTC)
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
    metrics_cutoff = moment - timedelta(days=metrics_days)

    active = projections if projections is not None else registered_projections()
    boundary: EventCursor | None = None
    for projection in active:
        base_cursor = await snapshot_projection_cursor(session, projection)
        boundary = base_cursor if boundary is None else min(boundary, base_cursor)

    partitions = await list_monthly_partitions(session)
    candidates: list[tuple[MonthlyPartition, int]] = []
    protected = 0

    for partition in partitions:
        cutoff = _cutoff_for(
            partition.retention_class,
            default_cutoff=default_cutoff,
            audit_cutoff=audit_cutoff,
            metrics_cutoff=metrics_cutoff,
        )
        # Отсоединяем только полностью истёкшие месячные партиции (upper_bound <= cutoff).
        if partition.end > cutoff:
            continue
        protected_rows = await _partition_protected_count(session, partition, boundary)
        if protected_rows > 0:
            protected += protected_rows
            continue
        row_count = await _partition_row_count(session, partition)
        candidates.append((partition, row_count))

    engine = _extract_engine(session)
    use_concurrently = engine is not None and not session.in_nested_transaction()
    if use_concurrently and candidates:
        # Фиксируем снапшоты проекций перед выполнением вне-транзакционного DETACH CONCURRENTLY.
        await session.commit()

    deleted = 0
    detached_names: list[str] = []
    for partition, row_count in candidates:
        await _detach_and_drop_partition(
            session, partition, engine=engine, use_concurrently=use_concurrently
        )
        deleted += row_count
        detached_names.append(partition.name)

    idempotency_deleted = 0
    for cls, cutoff in (
        ("default", default_cutoff),
        ("audit", audit_cutoff),
        ("metrics", metrics_cutoff),
    ):
        idempotency_deleted += await _purge_expired_idempotency(
            session,
            retention_class=cls,
            cutoff=cutoff,
            boundary=boundary,
        )

    log.info(
        "event_log.retention_applied",
        deleted=deleted,
        detached_partitions=detached_names,
        idempotency_deleted=idempotency_deleted,
        protected_by_projections=protected,
        boundary_txid=boundary.txid if boundary is not None else None,
        boundary_seq=boundary.seq if boundary is not None else None,
        default_cutoff=default_cutoff.isoformat(),
        audit_cutoff=audit_cutoff.isoformat(),
        metrics_cutoff=metrics_cutoff.isoformat(),
    )
    return RetentionResult(
        deleted=deleted,
        protected_by_projections=protected,
        boundary_txid=boundary.txid if boundary is not None else None,
        boundary_seq=boundary.seq if boundary is not None else None,
        default_cutoff=default_cutoff,
        audit_cutoff=audit_cutoff,
        metrics_cutoff=metrics_cutoff,
        detached_partitions=tuple(detached_names),
        idempotency_deleted=idempotency_deleted,
    )


__all__ = [
    "ENSURE_PARTITIONS_JOB",
    "RetentionResult",
    "apply_retention",
    "ensure_event_partitions",
]
