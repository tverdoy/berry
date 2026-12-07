"""Пороги нагрузочного теста и их проверка (D15, задача 9.3).

Пороги зафиксированы в скрипте нагрузки: не менее 200 событий в секунду при p95 не
более 50 мс, задержка взятия задачи не более 2 с, доля ошибок не более 1 процента,
разгон 2 минуты и прогон 10 минут. Недостижение порога даёт ненулевой код возврата.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from scripts.load_test import (
    DURATION_SECONDS,
    MAX_ERROR_RATE,
    MAX_PUBLISH_P95_SECONDS,
    MAX_QUEUE_PICKUP_SECONDS,
    MAX_READ_P95_SECONDS,
    MIN_PUBLISH_THROUGHPUT,
    WARMUP_SECONDS,
    JournalReport,
    OfficeReport,
    evaluate_journal,
    evaluate_office,
)


def test_thresholds_match_release_criteria() -> None:
    assert MIN_PUBLISH_THROUGHPUT == 200.0
    assert MAX_PUBLISH_P95_SECONDS == 0.05
    assert MAX_READ_P95_SECONDS == 0.10
    assert MAX_QUEUE_PICKUP_SECONDS == 2.0
    assert MAX_ERROR_RATE == 0.01
    assert WARMUP_SECONDS == 120
    assert DURATION_SECONDS == 600


def _journal_report() -> JournalReport:
    return JournalReport(
        published=1000,
        warmup_published=100,
        publish_throughput_per_second=250.0,
        publish_p95_seconds=0.02,
        publish_mean_seconds=0.01,
        read_p95_seconds=0.03,
        read_mean_seconds=0.02,
        read_samples=10,
        events_in_workspace=1000,
        cleaned_up=1000,
    )


def _office_report() -> OfficeReport:
    return OfficeReport(
        tasks=100,
        errors=0,
        error_rate=0.0,
        queue_pickup_p95_seconds=0.5,
        queue_pickup_max_seconds=1.0,
        task_p95_seconds=3.0,
        questions_answered=50,
        approvals_decided=50,
    )


def test_journal_report_within_thresholds_has_no_failures() -> None:
    assert evaluate_journal(_journal_report()) == []


def test_low_throughput_is_reported() -> None:
    report = replace(_journal_report(), publish_throughput_per_second=120.0)

    failures = evaluate_journal(report)

    assert failures
    assert "пропускная способность" in failures[0]


def test_high_publish_latency_is_reported() -> None:
    report = replace(_journal_report(), publish_p95_seconds=0.08)

    failures = evaluate_journal(report)

    assert failures
    assert "p95 публикации" in failures[0]


def test_high_read_latency_is_reported() -> None:
    report = replace(_journal_report(), read_p95_seconds=0.2)

    failures = evaluate_journal(report)

    assert failures
    assert "p95 чтения" in failures[0]


def test_office_report_within_thresholds_has_no_failures() -> None:
    assert evaluate_office(_office_report()) == []


def test_queue_pickup_delay_above_threshold_is_reported() -> None:
    report = replace(_office_report(), queue_pickup_p95_seconds=2.5)

    failures = evaluate_office(report)

    assert failures
    assert "задержки взятия задачи" in failures[0]


def test_error_rate_above_threshold_is_reported() -> None:
    report = replace(_office_report(), error_rate=0.05)

    failures = evaluate_office(report)

    assert failures
    assert "доля ошибок" in failures[0]


@pytest.mark.parametrize("error_rate", [0.0, 0.005, 0.01])
def test_error_rate_within_threshold_passes(error_rate: float) -> None:
    report = replace(_office_report(), error_rate=error_rate)

    assert evaluate_office(report) == []
