"""Проекции (read-модели): применение событий, пересборка и снапшоты.

Проекция строится из журнала и может быть пересобрана. Пока журнал целостен, пересборка
идёт с начала журнала; после применения политики удержания — от последнего снапшота.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.events.models import (
    GLOBAL_WORKSPACE_KEY,
    Event,
    ProjectionCheckpoint,
    ProjectionSnapshot,
    WorkspaceActivity,
)
from app.events.reader import read_journal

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


async def get_checkpoint(session: AsyncSession, name: str) -> int:
    checkpoint = await session.get(ProjectionCheckpoint, name)
    return 0 if checkpoint is None else checkpoint.last_seq


async def set_checkpoint(session: AsyncSession, name: str, seq: int) -> None:
    checkpoint = await session.get(ProjectionCheckpoint, name)
    if checkpoint is None:
        session.add(ProjectionCheckpoint(name=name, last_seq=seq))
    else:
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


async def projection_freshness(session: AsyncSession, projection: Projection) -> Freshness:
    """Сравнивает контрольную точку проекции с головой журнала.

    Отставшая проекция должна читаться с явной пометкой eventual: иначе устаревшее
    состояние выдаётся за актуальное.
    """

    last_seq = await get_checkpoint(session, projection.name)
    head_seq = int((await session.execute(select(func.max(Event.seq)))).scalar() or 0)
    lag = max(0, head_seq - last_seq)
    return Freshness(
        projection=projection.name,
        last_seq=last_seq,
        head_seq=head_seq,
        lag_events=lag,
        eventual=lag > 0,
    )


async def apply_pending(
    session: AsyncSession, projection: Projection, *, batch_size: int = BATCH_SIZE
) -> int:
    """Применяет события после контрольной точки. Возвращает число применённых событий."""

    last_seq = await get_checkpoint(session, projection.name)
    events = await read_journal(session, after_seq=last_seq, limit=batch_size)
    for event in events:
        await projection.apply(session, event)
    if events:
        await set_checkpoint(session, projection.name, events[-1].seq)
    return len(events)


async def catch_up(
    session: AsyncSession, projection: Projection, *, batch_size: int = BATCH_SIZE
) -> int:
    """Догоняет журнал до конца."""

    total = 0
    while True:
        applied = await apply_pending(session, projection, batch_size=batch_size)
        total += applied
        if applied == 0:
            return total


async def snapshot_projection(session: AsyncSession, projection: Projection) -> int:
    """Сохраняет снапшот проекции на её контрольной точке. Возвращает `base_seq`."""

    base_seq = await get_checkpoint(session, projection.name)
    state = await projection.snapshot(session)
    snapshot = await session.get(ProjectionSnapshot, projection.name)
    if snapshot is None:
        session.add(ProjectionSnapshot(name=projection.name, base_seq=base_seq, state=state))
    else:
        snapshot.base_seq = base_seq
        snapshot.state = state
    await session.flush()
    return base_seq


async def rebuild(
    session: AsyncSession,
    projection: Projection,
    *,
    use_snapshot: bool = True,
    batch_size: int = BATCH_SIZE,
) -> int:
    """Пересобирает проекцию.

    С `use_snapshot=True` пересборка начинается от снапшота, если он есть (это нужно после
    политики удержания); без снапшота — с начала журнала. `use_snapshot=False` всегда
    пересобирает с начала журнала.
    """

    snapshot = await get_snapshot(session, projection.name) if use_snapshot else None
    await projection.reset(session)
    if snapshot is not None:
        await projection.restore(session, snapshot.state)
        base_seq = snapshot.base_seq
    else:
        base_seq = 0
    await set_checkpoint(session, projection.name, base_seq)
    total = await catch_up(session, projection, batch_size=batch_size)
    log.info(
        "projection.rebuilt",
        projection=projection.name,
        base_seq=base_seq,
        applied=total,
        from_snapshot=snapshot is not None,
    )
    return total


class WorkspaceActivityProjection(Projection):
    """Счётчики событий по workspace и типу: минимальная read-модель для UI и метрик."""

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

    async def read_state(self, session: AsyncSession) -> list[dict[str, Any]]:
        rows = (
            (
                await session.execute(
                    select(WorkspaceActivity).order_by(
                        WorkspaceActivity.workspace_key, WorkspaceActivity.event_type
                    )
                )
            )
            .scalars()
            .all()
        )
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
