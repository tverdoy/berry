"""Пулы воркера: активные ходы, пул ожидания, насыщение и возврат (D8, D9)."""

from __future__ import annotations

import uuid

import pytest
from app.core.config import get_settings
from app.observability.metrics import (
    WORKER_ACTIVE_TURNS,
    WORKER_WAITING_TURNS,
)
from app.worker.pool import (
    WAIT_KIND_APPROVAL,
    WAIT_KIND_QUESTION,
    TurnPools,
    TurnSlot,
    waiting_slot,
)
from prometheus_client import REGISTRY


def _make_pools(monkeypatch: pytest.MonkeyPatch, *, active: int = 1, waiting: int = 1) -> TurnPools:
    """Реестр пулов с заданными лимитами: лимиты берутся из настроек."""

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_max_concurrent_turns", active)
    monkeypatch.setattr(settings, "agent_max_concurrent_waiting_turns", waiting)
    return TurnPools()


def _value(name: str, labels: dict[str, str] | None = None) -> float | None:
    """Текущее значение серии метрики."""

    return REGISTRY.get_sample_value(name, labels or {})


def _saturated_total() -> float:
    value = _value("worker_waiting_pool_saturated_total")
    assert value is not None
    return value


async def _turn_in_pool(pools: TurnPools, turn_id: uuid.UUID) -> TurnSlot:
    """Резервирует слот активного пула и привязывает его к ходу."""

    slot = await pools.try_reserve_active()
    assert slot is not None
    pools.bind(slot, turn_id)
    return slot


async def test_waiting_turn_releases_active_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ход в ожидании освобождает слот активного пула и возвращается в него."""

    pools = _make_pools(monkeypatch, active=1, waiting=2)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    turn_id = uuid.uuid4()
    slot = await _turn_in_pool(pools, turn_id)

    assert pools.active_count == 1
    assert pools.waiting_count == 0

    assert await pools.enter_waiting(turn_id=turn_id, kind=WAIT_KIND_APPROVAL) is True
    assert pools.active_count == 0
    assert pools.waiting_count == 1

    await pools.leave_waiting(turn_id=turn_id)
    assert pools.active_count == 1
    assert pools.waiting_count == 0

    pools.release(slot)
    assert pools.active_count == 0


async def test_waiting_pool_saturation_keeps_turn_in_active_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Насыщение пула ожидания: ход остаётся в активном пуле, счётчик растёт."""

    pools = _make_pools(monkeypatch, active=2, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    first = uuid.uuid4()
    second = uuid.uuid4()
    first_slot = await _turn_in_pool(pools, first)
    second_slot = await _turn_in_pool(pools, second)

    before = _saturated_total()
    assert await pools.enter_waiting(turn_id=first, kind=WAIT_KIND_APPROVAL) is True
    assert pools.waiting_count == 1

    # Пул ожидания исчерпан: ход остаётся в активном пуле.
    assert await pools.enter_waiting(turn_id=second, kind=WAIT_KIND_QUESTION) is False
    assert pools.active_count == 1
    assert pools.waiting_count == 1
    assert _saturated_total() == before + 1

    pools.release(first_slot)
    pools.release(second_slot)


async def test_freed_waiting_slot_accepts_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Освободившийся слот пула ожидания принимает следующий ход без насыщения."""

    pools = _make_pools(monkeypatch, active=2, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    first = uuid.uuid4()
    second = uuid.uuid4()
    first_slot = await _turn_in_pool(pools, first)
    second_slot = await _turn_in_pool(pools, second)

    assert await pools.enter_waiting(turn_id=first, kind=WAIT_KIND_APPROVAL) is True
    assert await pools.enter_waiting(turn_id=second, kind=WAIT_KIND_QUESTION) is False
    saturated = _saturated_total()

    await pools.leave_waiting(turn_id=first)
    assert pools.waiting_count == 0

    # Освободившийся слот принял следующий ожидающий ход, счётчик насыщения не вырос.
    assert await pools.enter_waiting(turn_id=second, kind=WAIT_KIND_QUESTION) is True
    assert pools.waiting_count == 1
    assert _saturated_total() == saturated

    await pools.leave_waiting(turn_id=second)
    pools.release(first_slot)
    pools.release(second_slot)


async def test_release_frees_slot_of_turn_in_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Слот освобождается, когда ход в ожидании завершился или потерял исполнителя."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    turn_id = uuid.uuid4()
    slot = await _turn_in_pool(pools, turn_id)
    assert await pools.enter_waiting(turn_id=turn_id, kind=WAIT_KIND_APPROVAL) is True

    pools.release(slot)

    assert pools.active_count == 0
    assert pools.waiting_count == 0
    assert pools.has_active_slot() is True


async def test_gauges_track_pool_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Метрики размеров пулов соответствуют состоянию реестра."""

    pools = _make_pools(monkeypatch, active=2, waiting=2)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    turn_id = uuid.uuid4()
    slot = await _turn_in_pool(pools, turn_id)

    assert _value("worker_active_turns") == float(pools.active_count)
    assert _value("worker_waiting_turns") == float(pools.waiting_count)

    await pools.enter_waiting(turn_id=turn_id, kind=WAIT_KIND_APPROVAL)
    assert _value("worker_active_turns") == float(pools.active_count) == 0.0
    assert _value("worker_waiting_turns") == float(pools.waiting_count) == 1.0

    await pools.leave_waiting(turn_id=turn_id)
    pools.release(slot)
    assert _value("worker_active_turns") == 0.0
    assert _value("worker_waiting_turns") == 0.0
    assert WORKER_ACTIVE_TURNS is not None
    assert WORKER_WAITING_TURNS is not None


async def test_waiting_slot_measures_wait_without_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Время ожидания измеряется по виду ожидания: содержимого переписки в метрике нет."""

    pools = _make_pools(monkeypatch, active=1, waiting=1)
    monkeypatch.setattr("app.worker.pool._pools", pools)
    turn_id = uuid.uuid4()
    await _turn_in_pool(pools, turn_id)

    before = _value("worker_turn_wait_seconds_count", {"kind": WAIT_KIND_APPROVAL}) or 0.0

    async with waiting_slot(turn_id=turn_id, kind=WAIT_KIND_APPROVAL):
        assert pools.waiting_count == 1

    after = _value("worker_turn_wait_seconds_count", {"kind": WAIT_KIND_APPROVAL})
    assert after is not None
    assert after == before + 1
    # У метрики только метка вида ожидания: идентификаторов и содержимого в ней нет.
    families = {
        family.name: family
        for family in REGISTRY.collect()
        if family.name == "worker_turn_wait_seconds"
    }
    assert families
    for family in families.values():
        for sample in family.samples:
            # Метка `le` — граница серии гистограммы, содержимого ожидания в метрике нет.
            assert set(sample.labels) <= {"kind", "le"}
            assert "kind" in sample.labels
