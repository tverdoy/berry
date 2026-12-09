"""Двухуровневая детекция аномалий и застреваний Engineering Ops (v2, D12).

Уровень 1 (с 1-го дня, абсолютные пороги):
- кластеры ошибок (`failure_cluster` по `error_code` в `dimension`);
- высокий rework (`rework_spike`);
- всплеск стоимости задачи выше абсолютного порога и долларового пола (`cost_overrun`);
- просрочки ожидания человека (`human_wait_overrun`).

Уровень 2 (скользящее окно 7д против базового 28д):
- требует `>= min_samples` в ОБОИХ окнах (и в текущем, и в базовом);
- применяет реальные множители (`cycle_time_factor=1.5x`, `human_wait_factor=2.0x`,
  `cost_factor=3.0x`) и долларовый пол (`min_cost_floor_usd`), исключая ложные срабатывания
  на стационарном шуме;
- включает измерение (`dimension`: `error_code`/`role_key`/`node_type`) для частичного
  уникального индекса `uq_coo_findings_open WHERE status = 'open'`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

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
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    SUBJECT_NODE_TYPE,
    SUBJECT_PROJECT,
    SUBJECT_TASK,
)
from app.coo.health import check_board_health
from app.coo.metrics import (
    P50,
    MetricSeries,
    exact_percentile,
    merge_histograms,
    percentile,
    read_series,
    read_task_costs_in_window,
)
from app.core.config import Settings, get_settings

SEVERITY_STUCK = SEVERITY_WARNING
SEVERITY_BLOCKED = SEVERITY_CRITICAL
SEVERITY_ANOMALY = SEVERITY_WARNING
SEVERITY_CLUSTER = SEVERITY_CRITICAL


@dataclass(frozen=True, slots=True)
class DetectedFinding:
    """Кандидат находки: вид, серьёзность, объект, метрика, измерение и числа (D12)."""

    kind: str
    severity: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    metric_key: str | None = None
    dimension: str | None = None
    observed_value: float | None = None
    baseline_value: float | None = None
    threshold: float | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DetectionThresholds:
    """Двухуровневые пороги правил детекции из настроек сервиса (D12)."""

    stuck_task_seconds: int
    stuck_run_seconds: int
    min_samples: int
    human_wait_factor: float
    rework_delta: float
    cost_factor: float
    failure_share: float
    baseline_days: int
    cycle_time_factor: float = 1.5
    min_cost_floor_usd: float = 0.5
    window_days: int = 7
    abs_min_samples: int = 4
    abs_failure_min_count: int = 3
    abs_rework_share: float = 0.5
    abs_task_cost_usd: float = 5.0
    abs_human_wait_seconds: int = 14400

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> DetectionThresholds:
        resolved = settings or get_settings()
        return cls(
            stuck_task_seconds=resolved.coo_stuck_task_seconds,
            stuck_run_seconds=resolved.coo_stuck_run_seconds,
            min_samples=resolved.coo_min_samples,
            cycle_time_factor=resolved.coo_cycle_time_factor,
            human_wait_factor=resolved.coo_human_wait_factor,
            rework_delta=resolved.coo_rework_delta,
            cost_factor=resolved.coo_cost_factor,
            min_cost_floor_usd=resolved.coo_min_cost_floor_usd,
            failure_share=resolved.coo_failure_share,
            window_days=resolved.coo_window_days,
            baseline_days=resolved.coo_baseline_days,
            abs_min_samples=resolved.coo_abs_min_samples,
            abs_failure_min_count=resolved.coo_abs_failure_min_count,
            abs_rework_share=resolved.coo_abs_rework_share,
            abs_task_cost_usd=resolved.coo_abs_task_cost_usd,
            abs_human_wait_seconds=resolved.coo_abs_human_wait_seconds,
        )


@dataclass(frozen=True, slots=True)
class AnomalyBaseline:
    """Базовые значения 28-дневного окна проекта по разрезам (D12)."""

    cycle_time_p90: Mapping[str, float]
    cycle_time_samples: Mapping[str, int]
    rework_share: float | None
    rework_samples: int
    human_wait_median: float | None
    human_wait_samples: int
    task_cost_median: float | None
    task_cost_samples: int
    failure_counts: Mapping[str, int]
    failure_total: int


def median(values: Sequence[float]) -> float | None:
    """Медиана выборки; пустая выборка не даёт значения."""

    return exact_percentile(values, P50)


def share(*, sum_value: float, count: int) -> float | None:
    """Доля по выборке: сумма делённая на число наблюдений."""

    if count <= 0:
        return None
    return sum_value / count


def threshold_from_factor(*, baseline_value: float, factor: float) -> float:
    """Порог по множителю к базовому значению."""

    return baseline_value * factor


def threshold_from_delta(*, baseline_value: float, delta: float) -> float:
    """Порог по прибавке к базовому значению (доля rework)."""

    return baseline_value + delta


def merged_median(series: Sequence[MetricSeries]) -> float | None:
    """Медиана по рядам одной метрики: гистограмма или взвешенная медиана p50."""

    histograms = [item.histogram for item in series if item.histogram is not None]
    if histograms:
        return percentile(merge_histograms(histograms), P50)
    weighted_values: list[float] = []
    for item in series:
        if item.p50 is not None and item.count > 0:
            weighted_values.extend([item.p50] * min(item.count, 1000))
    return exact_percentile(weighted_values, P50)


def compute_baseline(
    *,
    cycle_time_series: Sequence[MetricSeries],
    rework_series: Sequence[MetricSeries],
    human_wait_series: Sequence[MetricSeries],
    failure_series: Sequence[MetricSeries],
    task_day_costs: Sequence[float],
) -> AnomalyBaseline:
    """Базовые значения 28-дневного окна проекта по рядам метрик."""

    cycle_p90: dict[str, float] = {}
    cycle_samples: dict[str, int] = {}
    for item in cycle_time_series:
        if item.p90 is None:
            continue
        cycle_p90[item.dimension] = item.p90
        cycle_samples[item.dimension] = item.count

    rework = next((item for item in rework_series if item.dimension == ""), None)
    rework_share_value = (
        share(sum_value=rework.sum_value, count=rework.count) if rework is not None else None
    )

    failure_counts = {item.dimension: item.count for item in failure_series}
    positive_costs = [cost for cost in task_day_costs if cost > 0]
    return AnomalyBaseline(
        cycle_time_p90=cycle_p90,
        cycle_time_samples=cycle_samples,
        rework_share=rework_share_value,
        rework_samples=rework.count if rework is not None else 0,
        human_wait_median=merged_median(human_wait_series),
        human_wait_samples=sum(item.count for item in human_wait_series),
        task_cost_median=median(positive_costs),
        task_cost_samples=len(positive_costs),
        failure_counts=failure_counts,
        failure_total=sum(failure_counts.values()),
    )


def evaluate_cycle_time(
    *,
    window_series: Sequence[MetricSeries],
    baseline: AnomalyBaseline,
    min_samples: int,
    cycle_time_factor: float = 1.5,
) -> list[DetectedFinding]:
    """Цикл узла выше `baseline_p90 * cycle_time_factor` при `min_samples` в обоих окнах (D12)."""

    findings: list[DetectedFinding] = []
    for item in window_series:
        baseline_p90 = baseline.cycle_time_p90.get(item.dimension)
        baseline_samples = baseline.cycle_time_samples.get(item.dimension, 0)
        if (
            baseline_p90 is None
            or baseline_p90 <= 0
            or baseline_samples < min_samples
            or item.count < min_samples
            or item.p90 is None
        ):
            continue
        threshold = threshold_from_factor(baseline_value=baseline_p90, factor=cycle_time_factor)
        if item.p90 <= threshold:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_CYCLE_TIME_OUTLIER,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_NODE_TYPE,
                subject_id=item.dimension,
                metric_key=METRIC_CYCLE_TIME,
                dimension=item.dimension,
                observed_value=item.p90,
                baseline_value=baseline_p90,
                threshold=threshold,
                evidence={
                    "dimension": item.dimension,
                    "samples": item.count,
                    "baseline_samples": baseline_samples,
                },
            )
        )
    return findings


def evaluate_rework(
    *,
    window_series: Sequence[MetricSeries],
    baseline: AnomalyBaseline,
    min_samples: int,
    rework_delta: float,
    project_id: uuid.UUID,
    abs_min_samples: int | None = None,
    abs_rework_share: float | None = None,
) -> list[DetectedFinding]:
    """Двухуровневая проверка rework: 7д vs 28д (min_samples в обоих) + порог 1-го дня."""

    current = next((item for item in window_series if item.dimension == ""), None)
    if current is None or current.count <= 0:
        return []
    observed = share(sum_value=current.sum_value, count=current.count)
    if observed is None:
        return []

    # Уровень 2: сравнение с базовым окном (требуется min_samples в ОБОИХ окнах).
    if (
        baseline.rework_share is not None
        and baseline.rework_samples >= min_samples
        and current.count >= min_samples
    ):
        threshold = threshold_from_delta(baseline_value=baseline.rework_share, delta=rework_delta)
        if observed > threshold:
            return [
                DetectedFinding(
                    kind=FINDING_KIND_REWORK_SPIKE,
                    severity=SEVERITY_ANOMALY,
                    subject_type=SUBJECT_PROJECT,
                    subject_id=str(project_id),
                    metric_key=METRIC_REWORK_RATE,
                    dimension="project",
                    observed_value=observed,
                    baseline_value=baseline.rework_share,
                    threshold=threshold,
                    evidence={
                        "samples": current.count,
                        "baseline_samples": baseline.rework_samples,
                        "share": observed,
                        "rule": "baseline_delta",
                    },
                )
            ]
        return []

    # Уровень 1 (с 1-го дня): абсолютный порог высокого rework при отсутствии базы.
    if (
        abs_min_samples is not None
        and abs_rework_share is not None
        and current.count >= abs_min_samples
        and observed >= abs_rework_share
    ):
        return [
            DetectedFinding(
                kind=FINDING_KIND_REWORK_SPIKE,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_PROJECT,
                subject_id=str(project_id),
                metric_key=METRIC_REWORK_RATE,
                dimension="project",
                observed_value=observed,
                baseline_value=baseline.rework_share,
                threshold=abs_rework_share,
                evidence={
                    "samples": current.count,
                    "baseline_samples": baseline.rework_samples,
                    "share": observed,
                    "rule": "absolute_day1",
                },
            )
        ]
    return []


def evaluate_human_wait(
    *,
    window_series: Sequence[MetricSeries],
    baseline: AnomalyBaseline,
    min_samples: int,
    human_wait_factor: float,
    project_id: uuid.UUID,
    abs_min_samples: int | None = None,
    abs_human_wait_seconds: int | None = None,
) -> list[DetectedFinding]:
    """Двухуровневая проверка ожидания человека: 7д vs 28д + абсолютный SLA с 1-го дня."""

    window_samples = sum(item.count for item in window_series)
    observed = merged_median(window_series)
    if observed is None or window_samples <= 0:
        return []

    if (
        baseline.human_wait_median is not None
        and baseline.human_wait_median > 0
        and baseline.human_wait_samples >= min_samples
        and window_samples >= min_samples
    ):
        threshold = threshold_from_factor(
            baseline_value=baseline.human_wait_median, factor=human_wait_factor
        )
        if observed > threshold:
            return [
                DetectedFinding(
                    kind=FINDING_KIND_HUMAN_WAIT_OVERRUN,
                    severity=SEVERITY_ANOMALY,
                    subject_type=SUBJECT_PROJECT,
                    subject_id=str(project_id),
                    metric_key=METRIC_HUMAN_WAIT,
                    dimension="human_wait",
                    observed_value=observed,
                    baseline_value=baseline.human_wait_median,
                    threshold=threshold,
                    evidence={
                        "samples": window_samples,
                        "baseline_samples": baseline.human_wait_samples,
                        "median": observed,
                        "rule": "baseline_factor",
                    },
                )
            ]
        return []

    if (
        abs_min_samples is not None
        and abs_human_wait_seconds is not None
        and window_samples >= abs_min_samples
        and observed > float(abs_human_wait_seconds)
    ):
        return [
            DetectedFinding(
                kind=FINDING_KIND_HUMAN_WAIT_OVERRUN,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_PROJECT,
                subject_id=str(project_id),
                metric_key=METRIC_HUMAN_WAIT,
                dimension="human_wait",
                observed_value=observed,
                baseline_value=baseline.human_wait_median,
                threshold=float(abs_human_wait_seconds),
                evidence={
                    "samples": window_samples,
                    "baseline_samples": baseline.human_wait_samples,
                    "median": observed,
                    "rule": "absolute_day1",
                },
            )
        ]
    return []


def evaluate_cost(
    *,
    window_task_costs: Mapping[str, float],
    baseline: AnomalyBaseline,
    min_samples: int,
    cost_factor: float,
    min_cost_floor_usd: float = 0.5,
    abs_task_cost_usd: float | None = None,
) -> list[DetectedFinding]:
    """Двухуровневая проверка стоимости задачи с минимальным долларовым полом (D12)."""

    use_baseline = (
        baseline.task_cost_median is not None
        and baseline.task_cost_median > 0
        and baseline.task_cost_samples >= min_samples
    )
    if use_baseline and baseline.task_cost_median is not None:
        threshold = max(
            threshold_from_factor(baseline_value=baseline.task_cost_median, factor=cost_factor),
            min_cost_floor_usd,
        )
        rule = "baseline_factor"
    elif abs_task_cost_usd is not None:
        threshold = max(abs_task_cost_usd, min_cost_floor_usd)
        rule = "absolute_day1"
    else:
        return []

    findings: list[DetectedFinding] = []
    for task_id, cost in sorted(window_task_costs.items()):
        if cost < min_cost_floor_usd or cost <= threshold:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_COST_OVERRUN,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_TASK,
                subject_id=task_id,
                task_id=uuid.UUID(task_id),
                metric_key=METRIC_TASK_COST,
                dimension=task_id,
                observed_value=cost,
                baseline_value=baseline.task_cost_median if use_baseline else None,
                threshold=threshold,
                evidence={
                    "task_id": task_id,
                    "samples": len(window_task_costs),
                    "baseline_samples": baseline.task_cost_samples,
                    "rule": rule,
                },
            )
        )
    return findings


def evaluate_failures(
    *,
    window_series: Sequence[MetricSeries],
    baseline: AnomalyBaseline,
    min_samples: int,
    failure_share_threshold: float,
    project_id: uuid.UUID,
    abs_failure_min_count: int | None = None,
) -> list[DetectedFinding]:
    """Кластеры ошибок: отдельная находка на каждый `error_code` (измерение в ключе, D12)."""

    total = sum(item.count for item in window_series)
    if total <= 0:
        return []
    required_count = abs_failure_min_count if abs_failure_min_count is not None else min_samples
    findings: list[DetectedFinding] = []
    for item in sorted(window_series, key=lambda s: (-s.count, s.dimension)):
        if item.count < required_count:
            continue
        current_share = item.count / total
        if current_share < failure_share_threshold:
            continue
        baseline_count = baseline.failure_counts.get(item.dimension, 0)
        baseline_value = (
            baseline_count / baseline.failure_total if baseline.failure_total > 0 else None
        )
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_FAILURE_CLUSTER,
                severity=SEVERITY_CLUSTER,
                subject_type=SUBJECT_PROJECT,
                subject_id=str(project_id),
                metric_key=METRIC_FAILURE_REASON,
                dimension=item.dimension,
                observed_value=current_share,
                baseline_value=baseline_value,
                threshold=failure_share_threshold,
                evidence={
                    "error_code": item.dimension,
                    "dimension": item.dimension,
                    "failures": item.count,
                    "total_failures": total,
                    "share": current_share,
                },
            )
        )
    return findings


def baseline_window(*, window_start: datetime, baseline_days: int) -> tuple[datetime, datetime]:
    """Базовое окно проекта: `baseline_days` суток непосредственно перед окном анализа."""

    return window_start - timedelta(days=baseline_days), window_start


async def detect_stuck(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Снимок текущих проблем здоровья (исключая `waiting_human` и комментарии) как кандидаты."""

    settings = get_settings()
    if thresholds is not None:
        settings = settings.model_copy(
            update={
                "coo_stuck_task_seconds": thresholds.stuck_task_seconds,
                "coo_stuck_run_seconds": thresholds.stuck_run_seconds,
            }
        )
    report = await check_board_health(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=now,
        settings=settings,
    )
    findings: list[DetectedFinding] = []
    for alert in (
        *report.stalled_tasks,
        *report.stalled_runs,
        *report.stalled_imp_triage,
        *report.expired_human_waits,
        *report.expired_leases,
    ):
        findings.append(
            DetectedFinding(
                kind=alert.kind,
                severity=alert.severity,
                subject_type=alert.subject_type,
                subject_id=alert.subject_id,
                task_id=alert.task_id,
                run_id=alert.run_id,
                metric_key=METRIC_HUMAN_WAIT
                if alert.subject_type in ("question", "approval")
                else None,
                dimension=alert.subject_type,
                observed_value=alert.idle_seconds,
                threshold=alert.threshold_seconds,
                evidence={
                    "status": alert.status,
                    "idle_seconds": alert.idle_seconds,
                    "limit_seconds": alert.threshold_seconds,
                    "last_event_at": alert.last_event_at.isoformat()
                    if alert.last_event_at
                    else None,
                },
            )
        )
    return findings


async def detect_stuck_tasks(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Застрявшие задачи (через детерминированный монитор здоровья доски)."""

    return [
        item
        for item in await detect_stuck(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            now=now,
            thresholds=thresholds,
        )
        if item.subject_type == "task"
    ]


async def detect_stuck_runs(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Застрявшие активные прогоны (исключая `waiting_human`)."""

    return [
        item
        for item in await detect_stuck(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            now=now,
            thresholds=thresholds,
        )
        if item.subject_type == "run"
    ]


async def detect_expired_questions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Ожидающие вопросы с истёкшим сроком."""

    return [
        item
        for item in await detect_stuck(
            session, workspace_id=workspace_id, project_id=project_id, now=now
        )
        if item.subject_type == "question"
    ]


async def detect_expired_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Ожидающие подтверждения с истёкшим сроком."""

    return [
        item
        for item in await detect_stuck(
            session, workspace_id=workspace_id, project_id=project_id, now=now
        )
        if item.subject_type == "approval"
    ]


async def detect_expired_leases(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Узлы исполнения с истёкшим lease."""

    return [
        item
        for item in await detect_stuck(
            session, workspace_id=workspace_id, project_id=project_id, now=now
        )
        if item.subject_type == "attempt"
    ]


async def detect_anomalies(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Двухуровневая детекция аномалий: абсолютные пороги с 1-го дня + 7д против 28д (D12)."""

    moment = now or datetime.now(UTC)
    limits = thresholds or DetectionThresholds.from_settings()
    base_start, base_end = baseline_window(
        window_start=window_start, baseline_days=limits.baseline_days
    )

    window_series = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        now=moment,
    )
    base_series = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=base_start,
        window_end=base_end,
        now=moment,
    )
    window_costs = await read_task_costs_in_window(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
    )
    base_costs = await read_task_costs_in_window(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=base_start,
        window_end=base_end,
    )

    def _by_key(items: Sequence[MetricSeries], key: str) -> list[MetricSeries]:
        return [item for item in items if item.metric_key == key]

    baseline = compute_baseline(
        cycle_time_series=_by_key(base_series, METRIC_CYCLE_TIME),
        rework_series=_by_key(base_series, METRIC_REWORK_RATE),
        human_wait_series=_by_key(base_series, METRIC_HUMAN_WAIT),
        failure_series=_by_key(base_series, METRIC_FAILURE_REASON),
        task_day_costs=list(base_costs.values()),
    )

    return [
        *evaluate_cycle_time(
            window_series=_by_key(window_series, METRIC_CYCLE_TIME),
            baseline=baseline,
            min_samples=limits.min_samples,
            cycle_time_factor=limits.cycle_time_factor,
        ),
        *evaluate_rework(
            window_series=_by_key(window_series, METRIC_REWORK_RATE),
            baseline=baseline,
            min_samples=limits.min_samples,
            rework_delta=limits.rework_delta,
            project_id=project_id,
            abs_min_samples=limits.abs_min_samples,
            abs_rework_share=limits.abs_rework_share,
        ),
        *evaluate_human_wait(
            window_series=_by_key(window_series, METRIC_HUMAN_WAIT),
            baseline=baseline,
            min_samples=limits.min_samples,
            human_wait_factor=limits.human_wait_factor,
            project_id=project_id,
            abs_min_samples=limits.abs_min_samples,
            abs_human_wait_seconds=limits.abs_human_wait_seconds,
        ),
        *evaluate_cost(
            window_task_costs=window_costs,
            baseline=baseline,
            min_samples=limits.min_samples,
            cost_factor=limits.cost_factor,
            min_cost_floor_usd=limits.min_cost_floor_usd,
            abs_task_cost_usd=limits.abs_task_cost_usd,
        ),
        *evaluate_failures(
            window_series=_by_key(window_series, METRIC_FAILURE_REASON),
            baseline=baseline,
            min_samples=limits.min_samples,
            failure_share_threshold=limits.failure_share,
            project_id=project_id,
            abs_failure_min_count=limits.abs_failure_min_count,
        ),
    ]
