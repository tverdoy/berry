"""Чтение метрик COO: квантили по гистограмме, сложение корзин и окно закрытых суток."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.coo.metrics import closed_window, merge_histograms, percentile
from app.coo.projection import DURATION_BOUNDS, empty_histogram, observe


def _histogram(
    values: list[float], *, bounds: tuple[float, ...] = DURATION_BOUNDS
) -> dict[str, Any]:
    histogram = empty_histogram(bounds)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


def test_percentile_interpolates_inside_bucket() -> None:
    # 10 с попадает в (5, 15], а 20 с и 30 с — в (15, 30]: граница относится к своей корзине.
    histogram = _histogram([10.0, 20.0, 30.0])

    assert percentile(histogram, 0.5) == pytest.approx(18.75)
    assert percentile(histogram, 0.9) == pytest.approx(27.75)
    assert percentile(histogram, 1.0) == pytest.approx(30.0)


def test_single_observation_gives_its_own_value_on_median() -> None:
    histogram = _histogram([10.0])

    assert percentile(histogram, 0.5) == pytest.approx(10.0)


def test_percentile_of_empty_or_flat_histogram_is_none() -> None:
    assert percentile(empty_histogram(DURATION_BOUNDS), 0.5) is None
    assert percentile({"bounds": [], "counts": []}, 0.5) is None


def test_percentile_does_not_extrapolate_tail() -> None:
    # Значение за последней границей: квантиль не выходит за пределы границ гистограммы.
    histogram = _histogram([200000.0])

    assert percentile(histogram, 0.5) == pytest.approx(DURATION_BOUNDS[-1])
    assert percentile(histogram, 0.9) == pytest.approx(DURATION_BOUNDS[-1])


def test_merge_sums_counts_of_equal_bounds() -> None:
    first = _histogram([10.0, 20.0])
    second = _histogram([30.0])

    merged = merge_histograms([first, second])

    assert merged["bounds"] == list(DURATION_BOUNDS)
    assert merged["counts"] == [
        a + b for a, b in zip(first["counts"], second["counts"], strict=True)
    ]
    assert percentile(merged, 0.5) == pytest.approx(18.75)


def test_merge_skips_histograms_with_other_bounds() -> None:
    first = _histogram([10.0])
    other = _histogram([10.0], bounds=(2.0, 4.0))

    merged = merge_histograms([first, other])

    assert merged["bounds"] == list(DURATION_BOUNDS)
    assert merged["counts"] == first["counts"]


def test_closed_window_ends_at_start_of_current_day() -> None:
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

    start, end = closed_window(days=14, now=now)

    assert start == datetime(2026, 11, 23, tzinfo=UTC)
    assert end == datetime(2026, 12, 7, tzinfo=UTC)
