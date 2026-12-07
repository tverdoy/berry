"""Пулы воркера: активные ходы и ходы, ожидающие решения человека (D8, D9).

Воркер держит два пула: активные ходы с лимитом `BERRY_AGENT_MAX_CONCURRENT_TURNS` и
ходы, ожидающие подтверждения, вопроса или приёмки, с лимитом
`BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS`. Ход, вошедший в ожидание, освобождает слот
активного пула и занимает слот пула ожидания; после решения ход возвращается в активный
пул и освобождает слот пула ожидания.

Лимиты берутся из настроек при каждой проверке: настройка меняется без пересоздания
реестра, а тесты задают нужные значения.

Насыщение пула ожидания не ломает контракт human-in-the-loop: ход остаётся в активном
пуле, счётчик `worker_waiting_pool_saturated_total` растёт, в лог пишется предупреждение,
а срок ожидания продолжает действовать (D9).

Метрики пула содержат только числа и вид ожидания: идентификаторы пользователей, имена
задач, тексты вопросов и комментарии решений в них не попадают.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.observability.metrics import (
    WORKER_ACTIVE_TURNS,
    WORKER_WAITING_TURNS,
    record_turn_wait,
    record_worker_waiting_pool_saturated,
)

log = get_logger(__name__)

# Виды ожидания человека: в метрике времени ожидания только вид, без содержимого.
WAIT_KIND_APPROVAL = "approval"
WAIT_KIND_QUESTION = "question"
WAIT_KIND_ACCEPTANCE = "acceptance"


@dataclass
class TurnSlot:
    """Слот активного пула, занятый ходом.

    Слот резервируется до взятия задачи, а идентификатор хода известен только после
    её взятия: поэтому слот сначала свободен, а потом привязывается к ходу.
    """

    turn_id: uuid.UUID | None = None
    active: bool = True


class TurnPools:
    """Реестр пулов воркера: активные ходы и ходы, ожидающие решения человека.

    Активный пул ограничен `BERRY_AGENT_MAX_CONCURRENT_TURNS`, пул ожидания —
    `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS`. Слот активного пула освобождается при
    входе в ожидание и занимается обратно при выходе из него.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._free = asyncio.Event()
        self._free.set()
        self._reserved = 0
        self._slots: dict[uuid.UUID, TurnSlot] = {}
        self._waiting: dict[uuid.UUID, str] = {}

    @property
    def active_limit(self) -> int:
        """Предел ходов активного пула."""

        return max(1, self._settings.agent_max_concurrent_turns)

    @property
    def waiting_limit(self) -> int:
        """Предел ходов пула ожидания."""

        return max(1, self._settings.agent_max_concurrent_waiting_turns)

    @property
    def active_count(self) -> int:
        """Число занятых слотов активного пула."""

        return self._reserved

    @property
    def waiting_count(self) -> int:
        """Число ходов, ожидающих решения человека."""

        return len(self._waiting)

    def has_active_slot(self) -> bool:
        """Есть ли свободный слот активного пула."""

        return self._reserved < self.active_limit

    async def try_reserve_active(self) -> TurnSlot | None:
        """Занимает слот активного пула, если свободный есть; иначе `None`.

        Проверка и захват идут без точки ожидания: между ними другой ход не может
        занять слот.
        """

        if self._reserved >= self.active_limit:
            return None
        self._reserved += 1
        self._update_gauges()
        return TurnSlot()

    async def reserve_active(self) -> TurnSlot:
        """Занимает слот активного пула, дожидаясь его освобождения."""

        await self._acquire_active()
        return TurnSlot()

    def bind(self, slot: TurnSlot, turn_id: uuid.UUID) -> None:
        """Привязывает слот к ходу: идентификатор хода известен после взятия задачи."""

        slot.turn_id = turn_id
        self._slots[turn_id] = slot
        self._update_gauges()

    def release(self, slot: TurnSlot) -> None:
        """Освобождает слоты хода: ход завершён, отменён или потерял исполнителя."""

        turn_id = slot.turn_id
        if turn_id is not None:
            self._slots.pop(turn_id, None)
            self._drop_waiting(turn_id)
        if not slot.active:
            return
        slot.active = False
        self._reserved -= 1
        self._free.set()
        self._update_gauges()

    async def enter_waiting(self, *, turn_id: uuid.UUID, kind: str) -> bool:
        """Переводит ход в пул ожидания. `False` — пул ожидания насыщен (D9).

        При насыщении ход остаётся в активном пуле: счётчик насыщения растёт, в лог
        пишется предупреждение, а срок ожидания продолжает действовать.
        """

        slot = self._slots.get(turn_id)
        if slot is None:
            # Ход вне пулов воркера: учёт не ведётся, ожидание работает как раньше.
            return True
        if turn_id in self._waiting:
            return True
        if self.waiting_count >= self.waiting_limit:
            record_worker_waiting_pool_saturated()
            log.warning(
                "worker.waiting_pool_saturated",
                turn_id=str(turn_id),
                wait_kind=kind,
                waiting_turns=self.waiting_count,
                waiting_limit=self.waiting_limit,
            )
            return False
        self._waiting[turn_id] = kind
        # Слот активного пула освобождается только после того, как занят слот пула
        # ожидания: ход не остаётся без слота ни на один шаг.
        if slot.active:
            slot.active = False
            self._reserved -= 1
            self._free.set()
        self._update_gauges()
        return True

    async def leave_waiting(self, *, turn_id: uuid.UUID) -> None:
        """Возвращает ход из пула ожидания в активный пул (D8).

        Слот пула ожидания освобождается после возвращения в активный пул: пока ход не
        получил слот активного пула, он остаётся учтённым ожидающим.
        """

        if turn_id not in self._waiting:
            return
        slot = self._slots.get(turn_id)
        try:
            if slot is not None:
                await self._acquire_active()
                slot.active = True
        finally:
            self._drop_waiting(turn_id)

    async def _acquire_active(self) -> None:
        """Ждёт свободного слота активного пула и занимает его."""

        while True:
            if self._reserved < self.active_limit:
                self._reserved += 1
                self._update_gauges()
                return
            await self._wait_for_slot()

    async def _wait_for_slot(self) -> None:
        """Ждёт освобождения слота активного пула."""

        self._free.clear()
        # Слот мог освободиться между проверкой и ожиданием: тогда ждать не нужно.
        if self._reserved < self.active_limit:
            self._free.set()
            return
        await self._free.wait()

    def _drop_waiting(self, turn_id: uuid.UUID) -> None:
        """Убирает ход из пула ожидания и освобождает его слот."""

        if self._waiting.pop(turn_id, None) is None:
            return
        self._update_gauges()

    def _update_gauges(self) -> None:
        WORKER_ACTIVE_TURNS.set(self._reserved)
        WORKER_WAITING_TURNS.set(len(self._waiting))


_pools: TurnPools | None = None


def get_pools() -> TurnPools:
    """Реестр пулов воркера: один на процесс."""

    global _pools
    if _pools is None:
        _pools = TurnPools()
    return _pools


@asynccontextmanager
async def waiting_slot(*, turn_id: uuid.UUID, kind: str) -> AsyncIterator[None]:
    """Учёт ожидания человека: ход уходит в пул ожидания и возвращается в активный.

    Длительность ожидания измеряется в `worker_turn_wait_seconds{kind}`: только вид
    ожидания и время, без содержимого переписки, текста вопроса и комментария решения.
    """

    pools = get_pools()
    started = time.monotonic()
    await pools.enter_waiting(turn_id=turn_id, kind=kind)
    try:
        yield
    finally:
        try:
            await pools.leave_waiting(turn_id=turn_id)
        finally:
            record_turn_wait(kind=kind, seconds=time.monotonic() - started)
