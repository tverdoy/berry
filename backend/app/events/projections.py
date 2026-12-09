"""Проекции (read-модели): `(txid, seq)`, `FOR UPDATE SKIP LOCKED` и `REPEATABLE READ` (v2, D10)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.logging import get_logger
from app.events.cursor import ZERO_CURSOR, EventCursor
from app.events.models import (
    GLOBAL_WORKSPACE_KEY,
    Event,
    ProjectionCheckpoint,
    ProjectionSnapshot,
    WorkspaceActivity,
)
from app.events.reader import get_head_cursor, read_journal

log = get_logger(__name__)

BATCH_SIZE = 500


class Projection(ABC):
    """Контракт проекции: применить событие, сбросить, снять и восстановить снапшот."""

    name: str

    @abstractmethod
    async def apply(self, session: AsyncSession, event: Event) -> None:
        """Применяет одно событие к read-модели."""

    @abstractmethod
    async def reset(self, session: AsyncSession) -> None:
        """Очищает состояние проекции."""

    @abstractmethod
    async def snapshot(self, session: AsyncSession) -> dict[str, Any]:
        """Сериализует состояние проекции для снапшота."""

    @abstractmethod
    async def restore(self, session: AsyncSession, state: dict[str, Any]) -> None:
        """Восстанавливает состояние проекции из снапшота."""


_PROJECTIONS: dict[str, Projection] = {}


def register_projection(projection: Projection) -> None:
    if projection.name in _PROJECTIONS:
        raise ValueError(f"Проекция уже зарегистрирована: {projection.name}")
    _PROJECTIONS[projection.name] = projection


def unregister_projection(name: str) -> None:
    _PROJECTIONS.pop(name, None)


def registered_projections() -> list[Projection]:
    return [_PROJECTIONS[name] for name in sorted(_PROJECTIONS)]


async def _ensure_checkpoint_row(session: AsyncSession, name: str) -> None:
    stmt = (
        pg_insert(ProjectionCheckpoint)
        .values(name=name, last_txid=0, last_seq=0)
        .on_conflict_do_nothing(index_elements=[ProjectionCheckpoint.name])
    )
    await session.execute(stmt)


async def get_checkpoint_cursor(session: AsyncSession, name: str) -> EventCursor:
    """Композитная контрольная точка проекции `(last_txid, last_seq)`."""

    checkpoint = await session.get(ProjectionCheckpoint, name)
    if checkpoint is None:
        return ZERO_CURSOR
    return EventCursor(txid=int(checkpoint.last_txid), seq=int(checkpoint.last_seq))


async def get_checkpoint(session: AsyncSession, name: str) -> int:
    """Последний применённый `seq` проекции (для обратной совместимости)."""

    cursor = await get_checkpoint_cursor(session, name)
    return cursor.seq


async def set_checkpoint(
    session: AsyncSession, name: str, seq: int, *, txid: int = 0
) -> None:
    """Устанавливает контрольную точку проекции `(txid, seq)`."""

    checkpoint = await session.get(ProjectionCheckpoint, name)
    if checkpoint is None:
        session.add(ProjectionCheckpoint(name=name, last_txid=txid, last_seq=seq))
    else:
        checkpoint.last_txid = txid
        checkpoint.last_seq = seq
    await session.flush()


async def get_snapshot(session: AsyncSession, name: str) -> ProjectionSnapshot | None:
    return await session.get(ProjectionSnapshot, name)


@dataclass(frozen=True, slots=True)
class Freshness:
    """Свежесть проекции относительно журнала."""

    projection: str
    last_seq: int
    head_seq: int
    lag_events: int
    eventual: bool
    last_txid: int = 0
    head_txid: int = 0


async def projection_freshness(session: AsyncSession, projection: Projection) -> Freshness:
    """Сравнивает композитный курсор проекции `(last_txid, last_seq)` с головой журнала."""

    cursor = await get_checkpoint_cursor(session, projection.name)
    head = await get_head_cursor(session)
    lag = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Event)
                .where(tuple_(Event.txid, Event.seq) > (cursor.txid, cursor.seq))
            )
        ).scalar_one()
    )
    return Freshness(
        projection=projection.name,
        last_txid=cursor.txid,
        last_seq=cursor.seq,
        head_txid=head.txid,
        head_seq=head.seq,
        lag_events=lag,
        eventual=lag > 0,
    )


async def apply_pending(
    session: AsyncSession, projection: Projection, *, batch_size: int = BATCH_SIZE
) -> int:
    """Применяет события после `(last_txid, last_seq)` под эксклюзивным локом чекпоинта.

    `SELECT ... FOR UPDATE SKIP LOCKED` гарантирует, что две параллельные реплики воркера
    никогда не применят один и тот же батч дважды и не заблокируют друг друга.
    """

    await _ensure_checkpoint_row(session, projection.name)
    checkpoint = (
        await session.execute(
            select(ProjectionCheckpoint)
            .where(ProjectionCheckpoint.name == projection.name)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if checkpoint is None:
        return 0

    cursor = EventCursor(txid=int(checkpoint.last_txid), seq=int(checkpoint.last_seq))
    events = await read_journal(
        session, after_cursor=cursor, limit=batch_size, only_below_xmin=True
    )
    for event in events:
        await projection.apply(session, event)
    if events:
        last = events[-1]
        checkpoint.last_txid = int(last.txid)
        checkpoint.last_seq = int(last.seq)
        await session.flush()
    return len(events)


async def catch_up(
    session: AsyncSession, projection: Projection, *, batch_size: int = BATCH_SIZE
) -> int:
    """Догоняет журнал до текущего безопасного водяного знака `xmin`."""

    total = 0
    while True:
        applied = await apply_pending(session, projection, batch_size=batch_size)
        total += applied
        if applied == 0:
            return total


def _extract_engine(session: AsyncSession) -> AsyncEngine | None:
    bind = session.bind
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    return None


async def snapshot_projection_cursor(
    session: AsyncSession, projection: Projection
) -> EventCursor:
    """Снимает `REPEATABLE READ` снапшот проекции и возвращает `(base_txid, base_seq)`.

    Если сессия не содержит незакоммиченных локальных изменений и не находится в savepoint,
    снимок состояния и чекпоинта читается в отдельной read-only `REPEATABLE READ` транзакции
    без блокировки писателей. Иначе снимок берётся под `FOR UPDATE` чекпоинта.
    """

    engine = _extract_engine(session)
    use_repeatable_read = (
        engine is not None
        and not session.in_nested_transaction()
        and not session.new
        and not session.dirty
        and not session.deleted
    )

    if use_repeatable_read and engine is not None:
        async with engine.connect() as rr_conn:
            rr_conn = await rr_conn.execution_options(isolation_level="REPEATABLE READ")
            async with rr_conn.begin():
                rr_session = AsyncSession(bind=rr_conn, expire_on_commit=False, autoflush=False)
                try:
                    base_cursor = await get_checkpoint_cursor(rr_session, projection.name)
                    state = await projection.snapshot(rr_session)
                finally:
                    await rr_session.close()
    else:
        await _ensure_checkpoint_row(session, projection.name)
        checkpoint = (
            await session.execute(
                select(ProjectionCheckpoint)
                .where(ProjectionCheckpoint.name == projection.name)
                .with_for_update()
            )
        ).scalar_one()
        base_cursor = EventCursor(txid=int(checkpoint.last_txid), seq=int(checkpoint.last_seq))
        state = await projection.snapshot(session)

    snapshot = await session.get(ProjectionSnapshot, projection.name)
    if snapshot is None:
        session.add(
            ProjectionSnapshot(
                name=projection.name,
                base_txid=base_cursor.txid,
                base_seq=base_cursor.seq,
                state=state,
            )
        )
    else:
        snapshot.base_txid = base_cursor.txid
        snapshot.base_seq = base_cursor.seq
        snapshot.state = state
    await session.flush()
    return base_cursor


async def snapshot_projection(session: AsyncSession, projection: Projection) -> int:
    """Сохраняет согласованный снапшот проекции на её контрольной точке. Возвращает `base_seq`."""

    cursor = await snapshot_projection_cursor(session, projection)
    return cursor.seq


async def rebuild(
    session: AsyncSession,
    projection: Projection,
    *,
    use_snapshot: bool = True,
    batch_size: int = BATCH_SIZE,
) -> int:
    """Пересобирает проекцию под эксклюзивной блокировкой чекпоинта.

    С `use_snapshot=True` пересборка начинается от `(base_txid, base_seq)` снапшота;
    с `use_snapshot=False` — строго с начала журнала `(0, 0)`.
    """

    await _ensure_checkpoint_row(session, projection.name)
    checkpoint = (
        await session.execute(
            select(ProjectionCheckpoint)
            .where(ProjectionCheckpoint.name == projection.name)
            .with_for_update()
        )
    ).scalar_one()

    snapshot = await get_snapshot(session, projection.name) if use_snapshot else None
    await projection.reset(session)
    if snapshot is not None:
        await projection.restore(session, snapshot.state)
        base_cursor = EventCursor(txid=int(snapshot.base_txid), seq=int(snapshot.base_seq))
    else:
        base_cursor = ZERO_CURSOR
    checkpoint.last_txid = base_cursor.txid
    checkpoint.last_seq = base_cursor.seq
    await session.flush()

    total = await catch_up(session, projection, batch_size=batch_size)
    log.info(
        "projection.rebuilt",
        projection=projection.name,
        base_txid=base_cursor.txid,
        base_seq=base_cursor.seq,
        applied=total,
        from_snapshot=snapshot is not None,
    )
    return total


class WorkspaceActivityProjection(Projection):
    """Счётчики событий по workspace и типу: read-модель с SQL-фильтрацией по workspace."""

    name = "workspace_activity"

    async def apply(self, session: AsyncSession, event: Event) -> None:
        workspace_key = (
            str(event.workspace_id) if event.workspace_id is not None else GLOBAL_WORKSPACE_KEY
        )
        stmt = pg_insert(WorkspaceActivity).values(
            workspace_key=workspace_key,
            event_type=event.type,
            event_count=1,
            last_seq=event.seq,
            last_occurred_at=event.occurred_at,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[WorkspaceActivity.workspace_key, WorkspaceActivity.event_type],
            set_={
                "event_count": WorkspaceActivity.event_count + 1,
                "last_seq": event.seq,
                "last_occurred_at": event.occurred_at,
            },
        )
        await session.execute(stmt)

    async def reset(self, session: AsyncSession) -> None:
        await session.execute(delete(WorkspaceActivity))

    async def snapshot(self, session: AsyncSession) -> dict[str, Any]:
        rows = await self.read_state(session)
        return {"rows": rows}

    async def restore(self, session: AsyncSession, state: dict[str, Any]) -> None:
        rows = state.get("rows", [])
        if not isinstance(rows, list):
            raise ValueError("Снапшот проекции повреждён: ожидается список строк")
        for row in rows:
            session.add(
                WorkspaceActivity(
                    workspace_key=str(row["workspace_key"]),
                    event_type=str(row["event_type"]),
                    event_count=int(row["event_count"]),
                    last_seq=int(row["last_seq"]),
                    last_occurred_at=datetime.fromisoformat(str(row["last_occurred_at"])),
                )
            )
        await session.flush()

    async def read_state(
        self, session: AsyncSession, *, workspace_key: str | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(WorkspaceActivity)
        if workspace_key is not None:
            stmt = stmt.where(WorkspaceActivity.workspace_key == workspace_key)
        stmt = stmt.order_by(WorkspaceActivity.workspace_key, WorkspaceActivity.event_type)
        rows = (await session.execute(stmt)).scalars().all()
        return [
            {
                "workspace_key": row.workspace_key,
                "event_type": row.event_type,
                "event_count": row.event_count,
                "last_seq": row.last_seq,
                "last_occurred_at": row.last_occurred_at.isoformat(),
            }
            for row in rows
        ]


workspace_activity_projection = WorkspaceActivityProjection()
