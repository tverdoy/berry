"""Детекция застреваний и аномалий офиса: правила по состоянию и по базовому окну (D5, D6).

Застревание — это отсутствие событий и истёкшие сроки. Правило смотрит на состояние задач,
прогонов, попыток, вопросов и подтверждений и на последнее событие журнала, относящееся к
объекту: прогресс измеряется журналом, а не содержимым задачи (D5).

Аномалия — отклонение от базового окна проекта. Базовое окно — закрытые сутки перед текущим
окном, пороги приходят из настроек, а находка не создаётся, если выборка меньше
`BERRY_COO_MIN_SAMPLES` (D6).

Тексты задач, вопросов, ответов, значения payload handoff и содержимое планов здесь не
читаются: наружу отдаются только идентификаторы, статусы, коды и числа.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import SESSION_KIND_ROLE, AgentSession, AgentUsage
from app.coo.contracts import (
    FINDING_KIND_COST_OVERRUN,
    FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_KIND_HUMAN_WAIT_OVERRUN,
    FINDING_KIND_REWORK_SPIKE,
    FINDING_KIND_STUCK,
    METRIC_CYCLE_TIME,
    METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE,
    METRIC_TASK_COST,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    SUBJECT_APPROVAL,
    SUBJECT_ATTEMPT,
    SUBJECT_NODE_TYPE,
    SUBJECT_PROJECT,
    SUBJECT_QUESTION,
    SUBJECT_RUN,
    SUBJECT_TASK,
)
from app.coo.events import (
    COO_ANALYSIS_FINISHED,
    COO_ANALYSIS_STARTED,
    COO_FINDING_DETECTED,
    IMP_CONVERTED,
    IMP_CREATED,
    IMP_DECIDED,
)
from app.coo.metrics import P50, MetricSeries, merge_histograms, percentile, read_series
from app.core.config import Settings, get_settings
from app.events.models import Event
from app.office.contracts import (
    APPROVAL_PENDING,
    QUESTION_PENDING,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Question, Task
from app.workflow.contracts import ATTEMPT_RUNNING, RUN_RUNNING, RUN_WAITING_HUMAN
from app.workflow.models import NodeAttempt, WorkflowRun

# Статусы задачи, для которых ожидается движение (D5).
STUCK_TASK_STATUSES = (TASK_IN_PROGRESS, TASK_BLOCKED_ON_HUMAN, TASK_AWAITING_ACCEPTANCE)
# Активные статусы прогона: работа идёт или ждёт человека (D5).
STUCK_RUN_STATUSES = (RUN_RUNNING, RUN_WAITING_HUMAN)

# События слоя COO не считаются прогрессом задачи или прогона: иначе находка о застревании
# продлевала бы сама себя.
COO_PROGRESS_EXCLUDED_TYPES = (
    COO_ANALYSIS_STARTED,
    COO_ANALYSIS_FINISHED,
    COO_FINDING_DETECTED,
    IMP_CREATED,
    IMP_DECIDED,
    IMP_CONVERTED,
)

# Серьёзность находки по правилу (D5, D6).
SEVERITY_STUCK = SEVERITY_WARNING
SEVERITY_BLOCKED = SEVERITY_CRITICAL
SEVERITY_ANOMALY = SEVERITY_WARNING
SEVERITY_CLUSTER = SEVERITY_CRITICAL

# Тип события журнала, по которому считается прогресс задачи.
EVENT_WORKFLOW_RUN_FINISHED = "workflow.run_finished"


@dataclass(frozen=True, slots=True)
class DetectedFinding:
    """Кандидат находки: вид, серьёзность, объект, метрика и числа (D6)."""

    kind: str
    severity: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    metric_key: str | None = None
    observed_value: float | None = None
    baseline_value: float | None = None
    threshold: float | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DetectionThresholds:
    """Пороги правил детекции из настроек сервиса (D5, D6)."""

    stuck_task_seconds: int
    stuck_run_seconds: int
    min_samples: int
    human_wait_factor: float
    rework_delta: float
    cost_factor: float
    failure_share: float
    baseline_days: int

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> DetectionThresholds:
        """Пороги из настроек; по умолчанию — текущая конфигурация сервиса."""

        resolved = settings or get_settings()
        return cls(
            stuck_task_seconds=resolved.coo_stuck_task_seconds,
            stuck_run_seconds=resolved.coo_stuck_run_seconds,
            min_samples=resolved.coo_min_samples,
            human_wait_factor=resolved.coo_human_wait_factor,
            rework_delta=resolved.coo_rework_delta,
            cost_factor=resolved.coo_cost_factor,
            failure_share=resolved.coo_failure_share,
            baseline_days=resolved.coo_baseline_days,
        )


@dataclass(frozen=True, slots=True)
class AnomalyBaseline:
    """Базовые значения окна проекта: медианы, доли и перцентили по разрезам (D6)."""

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

    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def share(*, sum_value: float, count: int) -> float | None:
    """Доля по корзине метрики: сумма делённая на число наблюдений."""

    if count <= 0:
        return None
    return sum_value / count


def threshold_from_factor(*, baseline_value: float, factor: float) -> float:
    """Порог по множителю к базовому значению (ожидание человека, стоимость)."""

    return baseline_value * factor


def threshold_from_delta(*, baseline_value: float, delta: float) -> float:
    """Порог по прибавке к базовому значению (доля rework)."""

    return baseline_value + delta


def merged_median(series: Sequence[MetricSeries]) -> float | None:
    """Медиана объединённых гистограмм рядов: несколько разрезов одной метрики."""

    histograms = [item.histogram for item in series if item.histogram is not None]
    if not histograms:
        return None
    return percentile(merge_histograms(histograms), P50)


def compute_baseline(
    *,
    cycle_time_series: Sequence[MetricSeries],
    rework_series: Sequence[MetricSeries],
    human_wait_series: Sequence[MetricSeries],
    failure_series: Sequence[MetricSeries],
    task_day_costs: Sequence[float],
) -> AnomalyBaseline:
    """Базовые значения окна проекта по рядам метрик (D6).

    Ряды цикла по типам нод дают p90 и число попыток, доля rework — сумма делённая на число
    попыток, ожидание человека — медиана объединённых гистограмм, стоимость — медиана
    стоимостей «задача за сутки», отказы — число случаев по кодам.
    """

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
) -> list[DetectedFinding]:
    """Цикл типа ноды выше p90 базового окна (D6)."""

    findings: list[DetectedFinding] = []
    for item in window_series:
        baseline_p90 = baseline.cycle_time_p90.get(item.dimension)
        baseline_samples = baseline.cycle_time_samples.get(item.dimension, 0)
        if baseline_p90 is None or baseline_samples < min_samples or item.p90 is None:
            continue
        if item.p90 <= baseline_p90:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_CYCLE_TIME_OUTLIER,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_NODE_TYPE,
                subject_id=item.dimension,
                metric_key=METRIC_CYCLE_TIME,
                observed_value=item.p90,
                baseline_value=baseline_p90,
                threshold=baseline_p90,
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
) -> list[DetectedFinding]:
    """Доля rework выше базовой доли плюс настроенная дельта (D6)."""

    current = next((item for item in window_series if item.dimension == ""), None)
    if current is None or current.count <= 0:
        return []
    if baseline.rework_share is None or baseline.rework_samples < min_samples:
        return []
    observed = share(sum_value=current.sum_value, count=current.count)
    if observed is None:
        return []
    threshold = threshold_from_delta(baseline_value=baseline.rework_share, delta=rework_delta)
    if observed <= threshold:
        return []
    return [
        DetectedFinding(
            kind=FINDING_KIND_REWORK_SPIKE,
            severity=SEVERITY_ANOMALY,
            subject_type=SUBJECT_PROJECT,
            subject_id=str(project_id),
            metric_key=METRIC_REWORK_RATE,
            observed_value=observed,
            baseline_value=baseline.rework_share,
            threshold=threshold,
            evidence={
                "samples": current.count,
                "baseline_samples": baseline.rework_samples,
                "share": observed,
            },
        )
    ]


def evaluate_human_wait(
    *,
    window_series: Sequence[MetricSeries],
    baseline: AnomalyBaseline,
    min_samples: int,
    human_wait_factor: float,
    project_id: uuid.UUID,
) -> list[DetectedFinding]:
    """Медианное ожидание человека выше базовой медианы в заданное число раз (D6)."""

    if baseline.human_wait_median is None or baseline.human_wait_samples < min_samples:
        return []
    observed = merged_median(window_series)
    if observed is None:
        return []
    threshold = threshold_from_factor(
        baseline_value=baseline.human_wait_median, factor=human_wait_factor
    )
    if observed <= threshold:
        return []
    return [
        DetectedFinding(
            kind=FINDING_KIND_HUMAN_WAIT_OVERRUN,
            severity=SEVERITY_ANOMALY,
            subject_type=SUBJECT_PROJECT,
            subject_id=str(project_id),
            metric_key=METRIC_HUMAN_WAIT,
            observed_value=observed,
            baseline_value=baseline.human_wait_median,
            threshold=threshold,
            evidence={
                "samples": sum(item.count for item in window_series),
                "baseline_samples": baseline.human_wait_samples,
                "median": observed,
            },
        )
    ]


def evaluate_cost(
    *,
    window_task_costs: Mapping[str, float],
    baseline: AnomalyBaseline,
    min_samples: int,
    cost_factor: float,
) -> list[DetectedFinding]:
    """Стоимость задачи выше базовой медианы в заданное число раз (D6).

    Наблюдаемое значение — стоимость задачи за сутки окна, базовое — медиана стоимости
    «задача за сутки» базового окна: так сравниваются окна разной длины.
    """

    if baseline.task_cost_median is None or baseline.task_cost_samples < min_samples:
        return []
    threshold = threshold_from_factor(baseline_value=baseline.task_cost_median, factor=cost_factor)
    findings: list[DetectedFinding] = []
    for task_id, cost in sorted(window_task_costs.items()):
        if cost <= threshold:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_COST_OVERRUN,
                severity=SEVERITY_ANOMALY,
                subject_type=SUBJECT_TASK,
                subject_id=task_id,
                task_id=uuid.UUID(task_id),
                metric_key=METRIC_TASK_COST,
                observed_value=cost,
                baseline_value=baseline.task_cost_median,
                threshold=threshold,
                evidence={
                    "task_id": task_id,
                    "samples": baseline.task_cost_samples,
                    "baseline_samples": baseline.task_cost_samples,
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
) -> list[DetectedFinding]:
    """Один код отказа даёт не меньше доли всех отказов окна (D6).

    Находка одна на проект: уникальный индекс находок различает правило, объект и метрику,
    а не разрез метрики. Поэтому побеждает код с наибольшей долей.
    """

    total = sum(item.count for item in window_series)
    if total <= 0:
        return []
    best_code: str | None = None
    best_share = 0.0
    best_count = 0
    for item in window_series:
        if item.count < min_samples:
            continue
        current_share = item.count / total
        if current_share < failure_share_threshold:
            continue
        if best_code is None or (current_share, item.count, item.dimension) > (
            best_share,
            best_count,
            best_code,
        ):
            best_code = item.dimension
            best_share = current_share
            best_count = item.count
    if best_code is None:
        return []
    baseline_count = baseline.failure_counts.get(best_code, 0)
    baseline_value = baseline_count / baseline.failure_total if baseline.failure_total > 0 else None
    return [
        DetectedFinding(
            kind=FINDING_KIND_FAILURE_CLUSTER,
            severity=SEVERITY_CLUSTER,
            subject_type=SUBJECT_PROJECT,
            subject_id=str(project_id),
            metric_key=METRIC_FAILURE_REASON,
            observed_value=best_share,
            baseline_value=baseline_value,
            threshold=failure_share_threshold,
            evidence={
                "error_code": best_code,
                "failures": best_count,
                "total_failures": total,
                "share": best_share,
            },
        )
    ]


def baseline_window(*, window_start: datetime, baseline_days: int) -> tuple[datetime, datetime]:
    """Базовое окно проекта: закрытые сутки перед окном анализа (D6)."""

    return window_start - timedelta(days=baseline_days), window_start


async def _last_task_progress(
    session: AsyncSession, *, workspace_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """Время последнего события журнала по задачам: прогресс измеряется журналом (D5)."""

    if not task_ids:
        return {}
    identifiers = [str(task_id) for task_id in task_ids]
    # Событие относится к задаче, если в payload есть task_id, а у событий самой задачи
    # (создание, смена статуса) — entity_id.
    key = func.coalesce(Event.payload["task_id"].astext, Event.payload["entity_id"].astext)
    stmt = (
        select(key, func.max(Event.occurred_at))
        .where(
            Event.workspace_id == workspace_id,
            Event.type.notin_(COO_PROGRESS_EXCLUDED_TYPES),
            key.in_(identifiers),
        )
        .group_by(key)
    )
    result: dict[uuid.UUID, datetime] = {}
    for identifier, moment in (await session.execute(stmt)).all():
        if identifier is None or moment is None:
            continue
        try:
            parsed = uuid.UUID(str(identifier))
        except ValueError:
            continue
        result[parsed] = moment
    return result


async def _last_run_progress(
    session: AsyncSession, *, workspace_id: uuid.UUID, run_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """Время последнего события журнала по прогонам (D5)."""

    if not run_ids:
        return {}
    identifiers = [str(run_id) for run_id in run_ids]
    key = Event.payload["run_id"].astext
    stmt = (
        select(key, func.max(Event.occurred_at))
        .where(
            Event.workspace_id == workspace_id,
            Event.type.notin_(COO_PROGRESS_EXCLUDED_TYPES),
            key.in_(identifiers),
        )
        .group_by(key)
    )
    result: dict[uuid.UUID, datetime] = {}
    for identifier, moment in (await session.execute(stmt)).all():
        if identifier is None or moment is None:
            continue
        try:
            parsed = uuid.UUID(str(identifier))
        except ValueError:
            continue
        result[parsed] = moment
    return result


async def detect_stuck_tasks(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Задачи без прогресса дольше порога (D5)."""

    moment = now or datetime.now(UTC)
    limits = thresholds or DetectionThresholds.from_settings()
    tasks = list(
        (
            await session.execute(
                select(Task).where(
                    Task.workspace_id == workspace_id,
                    Task.project_id == project_id,
                    Task.status.in_(STUCK_TASK_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    if not tasks:
        return []
    progress = await _last_task_progress(
        session, workspace_id=workspace_id, task_ids=[task.id for task in tasks]
    )
    findings: list[DetectedFinding] = []
    for task in tasks:
        last_event = progress.get(task.id)
        # Если событий не было, точкой отсчёта служит последнее изменение состояния задачи.
        reference = last_event or task.updated_at
        idle_seconds = (moment - reference).total_seconds()
        if idle_seconds <= limits.stuck_task_seconds:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_STUCK,
                subject_type=SUBJECT_TASK,
                subject_id=str(task.id),
                task_id=task.id,
                observed_value=idle_seconds,
                threshold=float(limits.stuck_task_seconds),
                evidence={
                    "status": task.status,
                    "idle_seconds": idle_seconds,
                    "limit_seconds": float(limits.stuck_task_seconds),
                    "last_event_at": last_event.isoformat() if last_event else None,
                },
            )
        )
    return findings


async def detect_stuck_runs(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Прогоны без событий дольше порога (D5)."""

    moment = now or datetime.now(UTC)
    limits = thresholds or DetectionThresholds.from_settings()
    runs = list(
        (
            await session.execute(
                select(WorkflowRun).where(
                    WorkflowRun.workspace_id == workspace_id,
                    WorkflowRun.project_id == project_id,
                    WorkflowRun.status.in_(STUCK_RUN_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    if not runs:
        return []
    progress = await _last_run_progress(
        session, workspace_id=workspace_id, run_ids=[run.id for run in runs]
    )
    findings: list[DetectedFinding] = []
    for run in runs:
        last_event = progress.get(run.id)
        reference = last_event or run.updated_at
        idle_seconds = (moment - reference).total_seconds()
        if idle_seconds <= limits.stuck_run_seconds:
            continue
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_STUCK,
                subject_type=SUBJECT_RUN,
                subject_id=str(run.id),
                task_id=run.task_id,
                run_id=run.id,
                observed_value=idle_seconds,
                threshold=float(limits.stuck_run_seconds),
                evidence={
                    "status": run.status,
                    "idle_seconds": idle_seconds,
                    "limit_seconds": float(limits.stuck_run_seconds),
                    "last_event_at": last_event.isoformat() if last_event else None,
                },
            )
        )
    return findings


async def detect_expired_questions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Ожидающие вопросы с истёкшим сроком: запись не переведена в итоговый статус (D5)."""

    moment = now or datetime.now(UTC)
    questions = list(
        (
            await session.execute(
                select(Question).where(
                    Question.workspace_id == workspace_id,
                    Question.project_id == project_id,
                    Question.status == QUESTION_PENDING,
                    Question.expires_at <= moment,
                )
            )
        )
        .scalars()
        .all()
    )
    findings: list[DetectedFinding] = []
    for question in questions:
        overdue = (moment - question.expires_at).total_seconds()
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_BLOCKED,
                subject_type=SUBJECT_QUESTION,
                subject_id=str(question.id),
                task_id=question.task_id,
                metric_key=METRIC_HUMAN_WAIT,
                observed_value=overdue,
                threshold=0.0,
                evidence={
                    "status": question.status,
                    "overdue_seconds": overdue,
                    "expires_at": question.expires_at.isoformat(),
                },
            )
        )
    return findings


async def detect_expired_approvals(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Ожидающие подтверждения с истёкшим сроком: запись не переведена в итоговый статус (D5)."""

    moment = now or datetime.now(UTC)
    task_ids = list(
        (
            await session.execute(
                select(Task.id).where(
                    Task.workspace_id == workspace_id, Task.project_id == project_id
                )
            )
        )
        .scalars()
        .all()
    )
    session_ids = list(
        (
            await session.execute(
                select(AgentSession.id).where(
                    AgentSession.workspace_id == workspace_id,
                    AgentSession.project_id == project_id,
                )
            )
        )
        .scalars()
        .all()
    )
    scope = []
    if task_ids:
        scope.append(Approval.task_id.in_(task_ids))
    if session_ids:
        scope.append(Approval.session_id.in_(session_ids))
    if not scope:
        return []
    approvals = list(
        (
            await session.execute(
                select(Approval).where(
                    Approval.status == APPROVAL_PENDING,
                    Approval.expires_at <= moment,
                    or_(*scope),
                )
            )
        )
        .scalars()
        .all()
    )
    findings: list[DetectedFinding] = []
    for approval in approvals:
        overdue = (moment - approval.expires_at).total_seconds()
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_BLOCKED,
                subject_type=SUBJECT_APPROVAL,
                subject_id=str(approval.id),
                task_id=approval.task_id,
                run_id=approval.run_id,
                metric_key=METRIC_HUMAN_WAIT,
                observed_value=overdue,
                threshold=0.0,
                evidence={
                    "status": approval.status,
                    "overdue_seconds": overdue,
                    "expires_at": approval.expires_at.isoformat(),
                },
            )
        )
    return findings


async def detect_expired_leases(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
) -> list[DetectedFinding]:
    """Попытки с истёкшим сроком исполнения: исполнитель потерян (D5)."""

    moment = now or datetime.now(UTC)
    attempts = list(
        (
            await session.execute(
                select(NodeAttempt)
                .join(WorkflowRun, WorkflowRun.id == NodeAttempt.run_id)
                .where(
                    WorkflowRun.workspace_id == workspace_id,
                    WorkflowRun.project_id == project_id,
                    NodeAttempt.status == ATTEMPT_RUNNING,
                    NodeAttempt.lease_expires_at.is_not(None),
                    NodeAttempt.lease_expires_at <= moment,
                )
            )
        )
        .scalars()
        .all()
    )
    findings: list[DetectedFinding] = []
    for attempt in attempts:
        if attempt.lease_expires_at is None:
            continue
        overdue = (moment - attempt.lease_expires_at).total_seconds()
        findings.append(
            DetectedFinding(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_BLOCKED,
                subject_type=SUBJECT_ATTEMPT,
                subject_id=str(attempt.id),
                task_id=attempt.task_id,
                run_id=attempt.run_id,
                observed_value=overdue,
                threshold=0.0,
                evidence={
                    "status": attempt.status,
                    "overdue_seconds": overdue,
                    "lease_expires_at": attempt.lease_expires_at.isoformat(),
                },
            )
        )
    return findings


async def detect_stuck(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    thresholds: DetectionThresholds | None = None,
) -> list[DetectedFinding]:
    """Все правила вида `stuck` проекта (D5)."""

    moment = now or datetime.now(UTC)
    limits = thresholds or DetectionThresholds.from_settings()
    findings: list[DetectedFinding] = []
    findings.extend(
        await detect_stuck_tasks(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            now=moment,
            thresholds=limits,
        )
    )
    findings.extend(
        await detect_stuck_runs(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            now=moment,
            thresholds=limits,
        )
    )
    findings.extend(
        await detect_expired_questions(
            session, workspace_id=workspace_id, project_id=project_id, now=moment
        )
    )
    findings.extend(
        await detect_expired_approvals(
            session, workspace_id=workspace_id, project_id=project_id, now=moment
        )
    )
    findings.extend(
        await detect_expired_leases(
            session, workspace_id=workspace_id, project_id=project_id, now=moment
        )
    )
    return findings


async def _task_costs_by_day(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, float]:
    """Стоимость «задача за сутки» окна: прогоны журнала, иначе расход сессий ролей (D2).

    Значение — среднее за сутки окна: так стоимость сравнима между окнами разной длины.
    """

    rows = (
        await session.execute(
            select(
                Event.payload["task_id"].astext,
                Event.payload["spent_cost_usd"].astext,
                Event.occurred_at,
            ).where(
                Event.workspace_id == workspace_id,
                Event.type == EVENT_WORKFLOW_RUN_FINISHED,
                Event.payload["project_id"].astext == str(project_id),
                Event.occurred_at >= window_start,
                Event.occurred_at < window_end,
            )
        )
    ).all()
    run_costs: dict[str, float] = {}
    run_days: dict[str, set[str]] = {}
    for task_key, cost_key, occurred_at in rows:
        if task_key is None:
            continue
        try:
            spent = float(cost_key) if cost_key is not None else 0.0
        except ValueError:
            spent = 0.0
        run_costs[task_key] = run_costs.get(task_key, 0.0) + spent
        run_days.setdefault(task_key, set()).add(occurred_at.date().isoformat())
    usage_rows = (
        await session.execute(
            select(AgentSession.task_id, AgentUsage.cost, AgentUsage.created_at)
            .join(AgentUsage, AgentUsage.session_id == AgentSession.id)
            .where(
                AgentSession.workspace_id == workspace_id,
                AgentSession.project_id == project_id,
                AgentSession.kind == SESSION_KIND_ROLE,
                AgentSession.task_id.is_not(None),
                AgentUsage.created_at >= window_start,
                AgentUsage.created_at < window_end,
            )
        )
    ).all()
    usage_costs: dict[str, float] = {}
    usage_days: dict[str, set[str]] = {}
    for task_id, usage_cost, created_at in usage_rows:
        if task_id is None:
            continue
        key = str(task_id)
        usage_costs[key] = usage_costs.get(key, 0.0) + float(usage_cost or 0)
        usage_days.setdefault(key, set()).add(created_at.date().isoformat())
    costs: dict[str, float] = {}
    for key, total in run_costs.items():
        costs[key] = total / max(1, len(run_days.get(key, ())))
    for key, total in usage_costs.items():
        if key in run_costs:
            continue
        costs[key] = total / max(1, len(usage_days.get(key, ())))
    return costs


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
    """Правила аномалий по базовому окну проекта (D6)."""

    limits = thresholds or DetectionThresholds.from_settings()
    base_start, base_end = baseline_window(
        window_start=window_start, baseline_days=limits.baseline_days
    )
    moment = now or datetime.now(UTC)

    async def series(metric_key: str, start: datetime, end: datetime) -> list[MetricSeries]:
        return await read_series(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            metric_key=metric_key,
            now=moment,
        )

    cycle_window = await series(METRIC_CYCLE_TIME, window_start, window_end)
    cycle_base = await series(METRIC_CYCLE_TIME, base_start, base_end)
    rework_window = await series(METRIC_REWORK_RATE, window_start, window_end)
    rework_base = await series(METRIC_REWORK_RATE, base_start, base_end)
    wait_window = await series(METRIC_HUMAN_WAIT, window_start, window_end)
    wait_base = await series(METRIC_HUMAN_WAIT, base_start, base_end)
    failure_window = await series(METRIC_FAILURE_REASON, window_start, window_end)
    failure_base = await series(METRIC_FAILURE_REASON, base_start, base_end)
    window_costs = await _task_costs_by_day(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
    )
    base_costs = list(
        (
            await _task_costs_by_day(
                session,
                workspace_id=workspace_id,
                project_id=project_id,
                window_start=base_start,
                window_end=base_end,
            )
        ).values()
    )

    baseline = compute_baseline(
        cycle_time_series=cycle_base,
        rework_series=rework_base,
        human_wait_series=wait_base,
        failure_series=failure_base,
        task_day_costs=base_costs,
    )
    findings: list[DetectedFinding] = []
    findings.extend(
        evaluate_cycle_time(
            window_series=cycle_window, baseline=baseline, min_samples=limits.min_samples
        )
    )
    findings.extend(
        evaluate_rework(
            window_series=rework_window,
            baseline=baseline,
            min_samples=limits.min_samples,
            rework_delta=limits.rework_delta,
            project_id=project_id,
        )
    )
    findings.extend(
        evaluate_human_wait(
            window_series=wait_window,
            baseline=baseline,
            min_samples=limits.min_samples,
            human_wait_factor=limits.human_wait_factor,
            project_id=project_id,
        )
    )
    findings.extend(
        evaluate_cost(
            window_task_costs=window_costs,
            baseline=baseline,
            min_samples=limits.min_samples,
            cost_factor=limits.cost_factor,
        )
    )
    findings.extend(
        evaluate_failures(
            window_series=failure_window,
            baseline=baseline,
            min_samples=limits.min_samples,
            failure_share_threshold=limits.failure_share,
            project_id=project_id,
        )
    )
    return findings
