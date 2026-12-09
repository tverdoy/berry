"""Детекция COO: базовые значения, пороги и решения правил (D5, D6).

Проверяются чистые части детекции: расчёт базовых значений окна, перцентили, пороги по
множителю и по дельте, а также решение каждого правила аномалий. Порог выборки отсекает
выводы по малой выборке, а решение правила объяснимо: наблюдаемое значение, базовое
значение и сработавший порог сохраняются в находке.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from app.coo.contracts import (
    FINDING_KIND_COST_OVERRUN,
    FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_KIND_HUMAN_WAIT_OVERRUN,
    FINDING_KIND_REWORK_SPIKE,
    METRIC_CYCLE_TIME,
    METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE,
    METRIC_TASK_COST,
)
from app.coo.detection import (
    AnomalyBaseline,
    DetectionThresholds,
    baseline_window,
    compute_baseline,
    evaluate_cost,
    evaluate_cycle_time,
    evaluate_failures,
    evaluate_human_wait,
    evaluate_rework,
    median,
    merged_median,
    share,
    threshold_from_delta,
    threshold_from_factor,
)
from app.coo.findings import validate_evidence
from app.coo.metrics import P50, P90, MetricSeries, percentile
from app.coo.projection import DURATION_BOUNDS, empty_histogram, observe

PROJECT_ID = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _histogram(values: list[float]) -> dict[str, object]:
    histogram = empty_histogram(DURATION_BOUNDS)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


def _series(
    *,
    metric_key: str,
    dimension: str,
    count: int,
    sum_value: float = 0.0,
    values: list[float] | None = None,
) -> MetricSeries:
    """Ряд метрики как его читает модуль метрик: перцентили по гистограмме."""

    histogram = _histogram(values) if values else None
    return MetricSeries(
        metric_key=metric_key,
        dimension=dimension,
        count=count,
        sum_value=sum_value,
        mean=sum_value / count if count else None,
        p50=percentile(histogram, P50) if histogram else None,
        p90=percentile(histogram, P90) if histogram else None,
        histogram=histogram,
    )


def _empty_baseline() -> AnomalyBaseline:
    return AnomalyBaseline(
        cycle_time_p90={},
        cycle_time_samples={},
        rework_share=None,
        rework_samples=0,
        human_wait_median=None,
        human_wait_samples=0,
        task_cost_median=None,
        task_cost_samples=0,
        failure_counts={},
        failure_total=0,
    )


def test_median_of_even_and_odd_samples() -> None:
    assert median([3.0, 1.0, 2.0]) == pytest.approx(2.0)
    assert median([4.0, 1.0, 3.0, 2.0]) == pytest.approx(2.5)
    assert median([]) is None


def test_share_of_metric_bucket() -> None:
    assert share(sum_value=3.0, count=12) == pytest.approx(0.25)
    # Корзина без наблюдений доли не даёт: правило не должно делить на ноль.
    assert share(sum_value=0.0, count=0) is None


def test_thresholds_from_factor_and_delta() -> None:
    assert threshold_from_factor(baseline_value=100.0, factor=3.0) == pytest.approx(300.0)
    assert threshold_from_delta(baseline_value=0.2, delta=0.15) == pytest.approx(0.35)


def test_baseline_window_is_previous_closed_days() -> None:
    start, end = baseline_window(window_start=NOW, baseline_days=14)

    assert end == NOW
    assert (end - start).days == 14


def test_baseline_reads_p90_and_rework_share() -> None:
    cycle_values = [50.0] * 12
    wait_values = [10.0] * 10
    baseline = compute_baseline(
        cycle_time_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=12,
                sum_value=600.0,
                values=cycle_values,
            )
        ],
        rework_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=2.0)
        ],
        human_wait_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=10,
                sum_value=100.0,
                values=wait_values,
            )
        ],
        failure_series=[
            _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=4)
        ],
        task_day_costs=[1.0, 2.0, 3.0],
    )

    assert baseline.cycle_time_samples["agent"] == 12
    assert baseline.cycle_time_p90["agent"] == pytest.approx(
        percentile(_histogram(cycle_values), P90)
    )
    assert baseline.rework_share == pytest.approx(0.1)
    assert baseline.rework_samples == 20
    assert baseline.human_wait_median == pytest.approx(percentile(_histogram(wait_values), P50))
    assert baseline.human_wait_samples == 10
    assert baseline.task_cost_median == pytest.approx(2.0)
    assert baseline.task_cost_samples == 3
    assert baseline.failure_total == 4


def test_merged_median_joins_dimensions_of_same_metric() -> None:
    # Медиана по объединённой гистограмме не равна медиане ни одного разреза: объединение
    # учитывает вклад обоих видов ожидания.
    question = _series(
        metric_key=METRIC_HUMAN_WAIT,
        dimension="question",
        count=8,
        sum_value=80.0,
        values=[10.0] * 8,
    )
    acceptance = _series(
        metric_key=METRIC_HUMAN_WAIT,
        dimension="task_acceptance",
        count=2,
        sum_value=120.0,
        values=[60.0] * 2,
    )

    merged = merged_median([question, acceptance])

    assert merged is not None
    assert merged > (question.p50 or 0.0)
    assert merged < (acceptance.p50 or 0.0)


def test_cycle_time_outlier_fires_above_baseline_p90() -> None:
    baseline_values = [50.0] * 12
    window_values = [100.0] * 12
    baseline = compute_baseline(
        cycle_time_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=12,
                sum_value=600.0,
                values=baseline_values,
            )
        ],
        rework_series=[],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_cycle_time(
        window_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=12,
                sum_value=1200.0,
                values=window_values,
            )
        ],
        baseline=baseline,
        min_samples=10,
        cycle_time_factor=1.5,
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == FINDING_KIND_CYCLE_TIME_OUTLIER
    assert finding.metric_key == METRIC_CYCLE_TIME
    assert finding.subject_type == "node_type"
    assert finding.subject_id == "agent"
    assert finding.dimension == "agent"
    assert finding.observed_value == pytest.approx(percentile(_histogram(window_values), P90))
    baseline_p90 = percentile(_histogram(baseline_values), P90)
    assert baseline_p90 is not None
    assert finding.baseline_value == pytest.approx(baseline_p90)
    assert finding.threshold == pytest.approx(baseline_p90 * 1.5)


def test_cycle_time_outlier_needs_enough_baseline_samples() -> None:
    baseline = compute_baseline(
        cycle_time_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=3,
                sum_value=150.0,
                values=[50.0] * 3,
            )
        ],
        rework_series=[],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_cycle_time(
        window_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=5,
                sum_value=500.0,
                values=[100.0] * 5,
            )
        ],
        baseline=baseline,
        min_samples=10,
    )

    assert findings == []


def test_rework_spike_fires_above_baseline_plus_delta() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=2.0)
        ],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_rework(
        window_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=9.0)
        ],
        baseline=baseline,
        min_samples=10,
        rework_delta=0.15,
        project_id=PROJECT_ID,
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == FINDING_KIND_REWORK_SPIKE
    assert finding.observed_value == pytest.approx(0.45)
    assert finding.baseline_value == pytest.approx(0.1)
    # Порог — базовая доля плюс дельта: 0,1 + 0,15 = 0,25.
    assert finding.threshold == pytest.approx(0.25)


def test_rework_spike_does_not_fire_below_threshold() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=2.0)
        ],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_rework(
        window_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=4.0)
        ],
        baseline=baseline,
        min_samples=10,
        rework_delta=0.15,
        project_id=PROJECT_ID,
    )

    assert findings == []


def test_rework_spike_needs_enough_baseline_samples() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=3, sum_value=1.0)
        ],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_rework(
        window_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=9.0)
        ],
        baseline=baseline,
        min_samples=10,
        rework_delta=0.15,
        project_id=PROJECT_ID,
    )

    assert findings == []


def test_human_wait_overrun_fires_above_baseline_median_times_factor() -> None:
    baseline_values = [10.0] * 10
    window_values = [50.0] * 10
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[],
        human_wait_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=10,
                sum_value=100.0,
                values=baseline_values,
            )
        ],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_human_wait(
        window_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=10,
                sum_value=500.0,
                values=window_values,
            )
        ],
        baseline=baseline,
        min_samples=10,
        human_wait_factor=2.0,
        project_id=PROJECT_ID,
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == FINDING_KIND_HUMAN_WAIT_OVERRUN
    assert finding.observed_value == pytest.approx(percentile(_histogram(window_values), P50))
    baseline_value = finding.baseline_value
    assert baseline_value is not None
    assert baseline_value == pytest.approx(percentile(_histogram(baseline_values), P50))
    assert finding.threshold == pytest.approx(baseline_value * 2.0)


def test_human_wait_overrun_needs_enough_baseline_samples() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[],
        human_wait_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=2,
                sum_value=20.0,
                values=[10.0, 10.0],
            )
        ],
        failure_series=[],
        task_day_costs=[],
    )

    findings = evaluate_human_wait(
        window_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=10,
                sum_value=500.0,
                values=[50.0] * 10,
            )
        ],
        baseline=baseline,
        min_samples=10,
        human_wait_factor=2.0,
        project_id=PROJECT_ID,
    )

    assert findings == []


def test_cost_overrun_fires_per_task_above_baseline_median() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[1.0, 1.0, 2.0, 2.0, 3.0],
    )
    expensive = str(uuid.uuid4())
    cheap = str(uuid.uuid4())

    findings = evaluate_cost(
        window_task_costs={expensive: 20.0, cheap: 1.0},
        baseline=baseline,
        min_samples=5,
        cost_factor=3.0,
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == FINDING_KIND_COST_OVERRUN
    assert finding.subject_id == expensive
    assert finding.task_id == uuid.UUID(expensive)
    assert finding.metric_key == METRIC_TASK_COST
    assert finding.observed_value == pytest.approx(20.0)
    assert finding.baseline_value == pytest.approx(2.0)
    assert finding.threshold == pytest.approx(6.0)


def test_cost_overrun_needs_enough_baseline_samples() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[],
        human_wait_series=[],
        failure_series=[],
        task_day_costs=[1.0, 2.0],
    )

    findings = evaluate_cost(
        window_task_costs={str(uuid.uuid4()): 20.0},
        baseline=baseline,
        min_samples=5,
        cost_factor=3.0,
    )

    assert findings == []


def test_failure_cluster_reports_code_with_largest_share() -> None:
    baseline = compute_baseline(
        cycle_time_series=[],
        rework_series=[],
        human_wait_series=[],
        failure_series=[
            _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=2)
        ],
        task_day_costs=[],
    )

    findings = evaluate_failures(
        window_series=[
            _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=12),
            _series(metric_key=METRIC_FAILURE_REASON, dimension="node_timeout", count=3),
        ],
        baseline=baseline,
        min_samples=10,
        failure_share_threshold=0.4,
        project_id=PROJECT_ID,
    )

    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == FINDING_KIND_FAILURE_CLUSTER
    assert finding.evidence["error_code"] == "provider_timeout"
    assert finding.evidence["failures"] == 12
    assert finding.evidence["total_failures"] == 15
    assert finding.observed_value == pytest.approx(0.8)
    assert finding.threshold == pytest.approx(0.4)


def test_failure_cluster_needs_enough_cases() -> None:
    baseline = _empty_baseline()

    findings = evaluate_failures(
        window_series=[
            _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=3)
        ],
        baseline=baseline,
        min_samples=10,
        failure_share_threshold=0.4,
        project_id=PROJECT_ID,
    )

    assert findings == []


def test_rule_evidence_is_valid_for_finding_record() -> None:
    """Доказательства всех правил проходят проверку формы: находка записывается (D7)."""

    baseline = compute_baseline(
        cycle_time_series=[
            _series(
                metric_key=METRIC_CYCLE_TIME,
                dimension="agent",
                count=12,
                sum_value=600.0,
                values=[50.0] * 12,
            )
        ],
        rework_series=[
            _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=2.0)
        ],
        human_wait_series=[
            _series(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=10,
                sum_value=100.0,
                values=[10.0] * 10,
            )
        ],
        failure_series=[
            _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=4)
        ],
        task_day_costs=[1.0, 2.0, 3.0],
    )
    task_id = str(uuid.uuid4())

    findings = [
        *evaluate_cycle_time(
            window_series=[
                _series(
                    metric_key=METRIC_CYCLE_TIME,
                    dimension="agent",
                    count=10,
                    sum_value=1000.0,
                    values=[100.0] * 10,
                )
            ],
            baseline=baseline,
            min_samples=10,
        ),
        *evaluate_rework(
            window_series=[
                _series(metric_key=METRIC_REWORK_RATE, dimension="", count=20, sum_value=9.0)
            ],
            baseline=baseline,
            min_samples=10,
            rework_delta=0.15,
            project_id=PROJECT_ID,
        ),
        *evaluate_human_wait(
            window_series=[
                _series(
                    metric_key=METRIC_HUMAN_WAIT,
                    dimension="question",
                    count=10,
                    sum_value=1000.0,
                    values=[100.0] * 10,
                )
            ],
            baseline=baseline,
            min_samples=10,
            human_wait_factor=2.0,
            project_id=PROJECT_ID,
        ),
        *evaluate_cost(
            window_task_costs={task_id: 20.0},
            baseline=baseline,
            min_samples=3,
            cost_factor=3.0,
        ),
        *evaluate_failures(
            window_series=[
                _series(metric_key=METRIC_FAILURE_REASON, dimension="provider_timeout", count=12)
            ],
            baseline=baseline,
            min_samples=10,
            failure_share_threshold=0.4,
            project_id=PROJECT_ID,
        ),
    ]

    assert len(findings) == 5
    for finding in findings:
        assert validate_evidence(finding.evidence) == finding.evidence


def test_thresholds_come_from_settings() -> None:
    thresholds = DetectionThresholds.from_settings()

    assert thresholds.stuck_task_seconds == 86400
    assert thresholds.stuck_run_seconds == 7200
    assert thresholds.min_samples == 10
    assert thresholds.human_wait_factor == pytest.approx(2.0)
    assert thresholds.rework_delta == pytest.approx(0.15)
    assert thresholds.cost_factor == pytest.approx(3.0)
    assert thresholds.failure_share == pytest.approx(0.4)
    assert thresholds.baseline_days == 28
