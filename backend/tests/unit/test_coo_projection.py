"""Проекция метрик COO: типы-источники совпадают с реестром, гистограмма считает наблюдения."""

from __future__ import annotations

from datetime import UTC, datetime

import app.agent
import app.coo
import app.identity
import app.office
import app.tools
import app.workflow  # noqa: F401 - регистрация типов событий движка
from app.coo.projection import (
    SOURCE_EVENT_TYPES,
    bucket_start,
    empty_histogram,
    observe,
)
from app.events.registry import get_latest_definition


def test_source_event_types_are_registered() -> None:
    """Переименование типа события в реестре не должно пройти мимо проекции метрик."""

    for event_type in SOURCE_EVENT_TYPES:
        assert get_latest_definition(event_type) is not None, event_type


def test_histogram_counts_observations_by_bounds() -> None:
    histogram = empty_histogram((1.0, 5.0, 15.0))
    for value in (0.5, 1.0, 3.0, 5.0, 20.0):
        histogram = observe(histogram, value)

    assert histogram["bounds"] == [1.0, 5.0, 15.0]
    # Не выше 1.0: 0.5 и 1.0; не выше 5.0: 3.0 и 5.0; не выше 15.0: пусто; хвост: 20.0.
    assert histogram["counts"] == [2, 2, 0, 1]


def test_bucket_start_is_utc_day() -> None:
    assert bucket_start(datetime(2026, 12, 7, 23, 30, tzinfo=UTC)) == datetime(
        2026, 12, 7, tzinfo=UTC
    )
