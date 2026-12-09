"""Предложения улучшения (IMP): создание, проверка analysis_id, cooldown и доказательства (v2, D12).

Предложение порождается только по находкам своего проекта и своего анализа. Доказательства
и снимок метрики `metric_snapshot_before` собирает система. Тексты хранятся в состоянии и
никогда не попадают в журнал событий. `CooConflictError` выставляет `code = coo_code` для
точных доменных кодов HTTP 409.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    CONSISTENCY_EVENTUAL,
    ERROR_IMP_ALREADY_OPEN,
    ERROR_IMP_COOLDOWN_ACTIVE,
    ERROR_INVALID_EVIDENCE,
    ERROR_INVALID_FINDINGS,
    ERROR_PROJECTION_LAGGED,
    ERROR_TOO_MANY_FINDINGS,
    IMP_CATEGORIES,
    IMP_PROPOSED,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
)
from app.coo.events import IMP_CREATED
from app.coo.metrics import MetricSeries, read_series
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, ValidationError
from app.core.logging import get_logger
from app.events.publisher import publish
from app.observability.metrics import record_coo_improvement
from app.office.contracts import NOTIFICATION_IMP_PROPOSED
from app.office.notifications import create_notifications, get_recipient_resolver

log = get_logger(__name__)

ERROR_INVALID_ARGUMENTS = "invalid_arguments"

SEVERITY_ORDER: dict[str, int] = {
    SEVERITY_INFO: 0,
    SEVERITY_WARNING: 1,
    SEVERITY_CRITICAL: 2,
}

ALLOWED_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        "analysis_id",
        "baseline_value",
        "base_seq",
        "consistency",
        "count",
        "dimension",
        "end",
        "finding_id",
        "findings",
        "findings_count",
        "kind",
        "mean",
        "metric_key",
        "metrics",
        "observed_value",
        "p50",
        "p90",
        "run_id",
        "severity",
        "start",
        "subject_id",
        "subject_type",
        "sum_value",
        "task_id",
        "tentative",
        "threshold",
        "window",
    }
)

EVIDENCE_TOP_KEYS: frozenset[str] = frozenset(
    {
        "analysis_id",
        "base_seq",
        "consistency",
        "findings",
        "findings_count",
        "metrics",
        "severity",
        "window",
    }
)
EVIDENCE_WINDOW_KEYS: frozenset[str] = frozenset({"start", "end"})
EVIDENCE_FINDING_KEYS: frozenset[str] = frozenset(
    {
        "baseline_value",
        "dimension",
        "finding_id",
        "kind",
        "metric_key",
        "observed_value",
        "run_id",
        "severity",
        "subject_id",
        "subject_type",
        "task_id",
        "tentative",
        "threshold",
    }
)
EVIDENCE_METRIC_KEYS: frozenset[str] = frozenset(
    {
        "count",
        "dimension",
        "mean",
        "metric_key",
        "p50",
        "p90",
        "sum_value",
    }
)


class CooError(AppError):
    """Ошибка слоя COO с доменным кодом (D13)."""

    coo_code: str = ""


class CooValidationError(ValidationError, CooError):
    """Некорректные данные предложения улучшения: 400 и доменный код COO."""

    def __init__(
        self,
        message: str,
        *,
        coo_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.coo_code = coo_code
        if coo_code:
            self.code = coo_code


class CooConflictError(ConflictError, CooError):
    """Конфликт состояния предложения улучшения: 409 и точный доменный код COO (D12)."""

    def __init__(
        self,
        message: str,
        *,
        coo_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.coo_code = coo_code
        if coo_code:
            self.code = coo_code


def coo_code_of(error: BaseException) -> str | None:
    """Доменный код ошибки COO; None, если ошибка не из слоя COO."""

    if isinstance(error, CooError):
        return error.coo_code or None
    return None


def _evidence_error(message: str) -> CooValidationError:
    return CooValidationError(message, coo_code=ERROR_INVALID_EVIDENCE)


def _check_evidence(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            if name not in ALLOWED_EVIDENCE_KEYS:
                raise _evidence_error(
                    f"Поле доказательств {name!r} недопустимо: в доказательствах только "
                    "идентификаторы, числа, пороги, окно, base_seq и consistency"
                )
            _check_evidence(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_evidence(item)


def _plain_evidence(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_evidence(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise _evidence_error("В доказательствах допустимы только строки, числа и списки")


def _check_section(value: Any, allowed: frozenset[str], section: str) -> None:
    if not isinstance(value, dict) or not set(value) <= allowed:
        raise _evidence_error(
            f'Поля раздела "{section}" доказательств недопустимы: '
            f"ожидаются поля из {sorted(allowed)}"
        )


def _check_evidence_structure(evidence: Mapping[str, Any]) -> None:
    if not set(evidence) <= EVIDENCE_TOP_KEYS:
        raise _evidence_error(
            f"Поля доказательств недопустимы: ожидаются поля из {sorted(EVIDENCE_TOP_KEYS)}"
        )
    window = evidence.get("window")
    if window is not None:
        _check_section(window, EVIDENCE_WINDOW_KEYS, "window")
    findings = evidence.get("findings")
    if findings is not None:
        if not isinstance(findings, list):
            raise _evidence_error('Раздел "findings" доказательств должен быть списком')
        for item in findings:
            _check_section(item, EVIDENCE_FINDING_KEYS, "findings")
    metrics = evidence.get("metrics")
    if metrics is not None:
        if not isinstance(metrics, list):
            raise _evidence_error('Раздел "metrics" доказательств должен быть списком')
        for item in metrics:
            _check_section(item, EVIDENCE_METRIC_KEYS, "metrics")


def validate_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Проверяет доказательства и возвращает их копию (D7)."""

    _check_evidence(evidence)
    plain = _plain_evidence(evidence)
    result = {str(key): item for key, item in plain.items()}
    _check_evidence_structure(result)
    return result


def max_severity(findings: Sequence[CooFinding]) -> str:
    if not findings:
        return SEVERITY_INFO
    return max(
        (item.severity for item in findings),
        key=lambda severity: SEVERITY_ORDER.get(severity, 0),
    )


def _finding_evidence(finding: CooFinding) -> dict[str, Any]:
    data: dict[str, Any] = {
        "finding_id": str(finding.id),
        "kind": finding.kind,
        "severity": finding.severity,
        "subject_type": finding.subject_type,
        "subject_id": finding.subject_id,
        "task_id": str(finding.task_id) if finding.task_id is not None else None,
        "run_id": str(finding.run_id) if finding.run_id is not None else None,
        "metric_key": finding.metric_key,
        "observed_value": finding.observed_value,
        "baseline_value": finding.baseline_value,
        "threshold": finding.threshold,
        "tentative": finding.tentative,
    }
    if finding.dimension is not None:
        data["dimension"] = finding.dimension
    return data


def _metric_evidence(series: MetricSeries) -> dict[str, Any]:
    return {
        "metric_key": series.metric_key,
        "dimension": series.dimension,
        "count": series.count,
        "sum_value": series.sum_value,
        "mean": series.mean,
        "p50": series.p50,
        "p90": series.p90,
    }


def compose_evidence(
    findings: Sequence[CooFinding],
    analysis: CooAnalysis | None,
    series: Sequence[MetricSeries] = (),
) -> dict[str, Any]:
    """Доказательства предложения: числа и ссылки из системы (D7, D12)."""

    window: dict[str, Any] | None = None
    if analysis is not None:
        window = {
            "start": analysis.window_start.isoformat(),
            "end": analysis.window_end.isoformat(),
        }
    evidence = {
        "analysis_id": str(analysis.id) if analysis is not None else None,
        "window": window,
        "base_seq": analysis.base_seq if analysis is not None else None,
        "consistency": analysis.consistency if analysis is not None else None,
        "findings_count": len(findings),
        "severity": max_severity(findings),
        "findings": [_finding_evidence(item) for item in findings],
        "metrics": [_metric_evidence(item) for item in series],
    }
    return validate_evidence(evidence)


def select_matching_series(
    series: Sequence[MetricSeries],
    *,
    metric_key: str | None,
    dimension: str | None,
) -> list[MetricSeries]:
    """Выбирает релевантные ряды метрики без двойного подсчёта (exact > aggregate)."""

    if metric_key is None:
        return []
    same_key = [item for item in series if item.metric_key == metric_key]
    if not same_key:
        return []
    if dimension and dimension != metric_key:
        exact = [item for item in same_key if item.dimension == dimension]
        if exact:
            return exact
    # Для агрегированных метрик (`""` / `human_wait` / `None`) не дублируем total + разрез.
    totals = [item for item in same_key if item.dimension == ""]
    if totals:
        return totals
    return same_key


def extract_metric_value(
    matched: Sequence[MetricSeries], *, metric_key: str | None
) -> tuple[float | None, int]:
    """Возвращает целевое значение метрики и число наблюдений по выбранным рядам."""

    samples = sum(item.count for item in matched)
    if metric_key == "failure_reason":
        # Для кластера отказов метрика — количество отказов (0 после фикса = улучшение).
        return float(samples), samples
    if not matched:
        return None, 0
    first = matched[0]
    if first.p90 is not None:
        return first.p90, samples
    if first.p50 is not None:
        return first.p50, samples
    if first.mean is not None:
        return first.mean, samples
    return None, samples


def build_metric_snapshot(
    findings: Sequence[CooFinding],
    series: Sequence[MetricSeries] = (),
    *,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Компактный снимок целевой метрики до/после внедрения для замкнутой проверки эффекта."""

    primary = next((item for item in findings if item.metric_key is not None), None)
    metric_key = primary.metric_key if primary is not None else None
    dimension = primary.dimension if primary is not None else None
    observed = primary.observed_value if primary is not None else None
    matched = select_matching_series(series, metric_key=metric_key, dimension=dimension)
    extracted, sample_count = extract_metric_value(matched, metric_key=metric_key)
    p50 = matched[0].p50 if matched else None
    p90 = matched[0].p90 if matched else None
    mean = matched[0].mean if matched else None
    if observed is None:
        observed = extracted
    return {
        "captured_at": (captured_at or datetime.now(UTC)).isoformat(),
        "metric_key": metric_key,
        "dimension": dimension,
        "observed_value": observed,
        "p50": p50,
        "p90": p90,
        "mean": mean,
        "samples": sample_count,
    }


async def build_evidence(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    findings: Sequence[CooFinding],
    analysis: CooAnalysis | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    series: list[MetricSeries] = []
    if analysis is not None:
        series = await read_series(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=analysis.window_start,
            window_end=analysis.window_end,
            now=now,
        )
    return compose_evidence(findings, analysis, series)


def _parse_finding_ids(finding_ids: Sequence[str | uuid.UUID]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    for raw in finding_ids:
        if isinstance(raw, uuid.UUID):
            parsed.append(raw)
            continue
        try:
            parsed.append(uuid.UUID(str(raw)))
        except (TypeError, ValueError) as exc:
            raise CooValidationError(
                "Некорректный идентификатор находки",
                coo_code=ERROR_INVALID_FINDINGS,
            ) from exc
    unique: list[uuid.UUID] = []
    for item in parsed:
        if item not in unique:
            unique.append(item)
    return unique


def _compute_dedup_key(
    *,
    dedup_key: str | None,
    category: str | None,
    findings: Sequence[CooFinding],
) -> str | None:
    if dedup_key is not None and dedup_key.strip():
        return dedup_key.strip()[:255]
    if not findings:
        return None
    primary = findings[0]
    parts = [
        category or "general",
        primary.kind,
        primary.metric_key or "none",
        primary.dimension or primary.subject_id,
    ]
    return ":".join(parts)[:255]


async def load_findings(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    finding_ids: Sequence[uuid.UUID],
    expected_analysis_id: uuid.UUID | None = None,
) -> list[CooFinding]:
    """Находки предложения: только своего проекта и своего анализа (`analysis_id`, D12)."""

    if not finding_ids:
        raise CooValidationError(
            "Предложение улучшения создаётся по находкам анализа",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    stmt = select(CooFinding).where(CooFinding.id.in_(finding_ids))
    rows = list((await session.execute(stmt)).scalars().all())
    if len(rows) != len(finding_ids):
        raise CooValidationError(
            "Находка не найдена",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    for row in rows:
        if row.project_id != project_id or row.workspace_id != workspace_id:
            raise CooValidationError(
                "Находка принадлежит другому проекту",
                coo_code=ERROR_INVALID_FINDINGS,
            )
    analysis_ids = {row.analysis_id for row in rows}
    if len(analysis_ids) > 1:
        raise CooValidationError(
            "Находки относятся к разным анализам",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    if expected_analysis_id is not None and findings_analysis(rows) != expected_analysis_id:
        raise CooValidationError(
            "Находки не принадлежат указанному анализу",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    return sorted(rows, key=lambda row: str(row.id))


def findings_analysis(rows: Sequence[CooFinding]) -> uuid.UUID:
    return rows[0].analysis_id


async def create_improvement(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    title: str,
    summary: str,
    problem: str,
    finding_ids: Sequence[str | uuid.UUID],
    analysis_id: uuid.UUID | None = None,
    category: str | None = None,
    proposed_change: str | None = None,
    dedup_key: str | None = None,
    task_id: uuid.UUID | None = None,
    created_by_session_id: uuid.UUID | None = None,
    created_by_user_id: uuid.UUID | None = None,
    evidence: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Improvement:
    """Создаёт предложение улучшения с проверкой `analysis_id`, cooldown и отставания проекции."""

    moment = now or datetime.now(UTC)
    clean_title = title.strip()
    clean_summary = summary.strip()
    clean_problem = problem.strip()
    clean_proposed_change = (proposed_change or "").strip() or None
    if not clean_title or not clean_summary or not clean_problem:
        raise CooValidationError(
            "Название, сводка и описание проблемы обязательны",
            coo_code=ERROR_INVALID_ARGUMENTS,
        )
    if category is not None and category not in IMP_CATEGORIES:
        raise CooValidationError(
            f"Категория должна быть одной из: {', '.join(IMP_CATEGORIES)}",
            coo_code=ERROR_INVALID_ARGUMENTS,
        )
    ids = _parse_finding_ids(finding_ids)
    limit = get_settings().coo_max_findings_per_imp
    if len(ids) > limit:
        raise CooValidationError(
            f"Число находок превышает предел {limit} на одно предложение",
            coo_code=ERROR_TOO_MANY_FINDINGS,
        )

    expected_analysis_id = analysis_id
    if expected_analysis_id is None and created_by_session_id is not None:
        session_analysis = (
            await session.execute(
                select(CooAnalysis.id)
                .where(CooAnalysis.session_id == created_by_session_id)
                .order_by(CooAnalysis.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if session_analysis is not None:
            expected_analysis_id = session_analysis

    findings = await load_findings(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        finding_ids=ids,
        expected_analysis_id=expected_analysis_id,
    )
    analysis = await session.get(CooAnalysis, findings[0].analysis_id)
    if analysis is None:
        raise CooValidationError(
            "Анализ находки не найден",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    # Блок генерации IMP при отстающей проекции (tentative находки).
    if analysis.consistency == CONSISTENCY_EVENTUAL and any(item.tentative for item in findings):
        raise CooConflictError(
            "Генерация предложений заблокирована из-за отставания проекции метрик",
            coo_code=ERROR_PROJECTION_LAGGED,
        )

    resolved_dedup_key = _compute_dedup_key(
        dedup_key=dedup_key, category=category, findings=findings
    )
    if resolved_dedup_key is not None:
        active_cooldown = (
            await session.execute(
                select(Improvement.id)
                .where(
                    Improvement.project_id == project_id,
                    Improvement.dedup_key == resolved_dedup_key,
                    Improvement.cooldown_until.is_not(None),
                    Improvement.cooldown_until > moment,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if active_cooldown is not None:
            raise CooConflictError(
                "Аналогичное предложение было недавно отклонено и находится в периоде cooldown",
                coo_code=ERROR_IMP_COOLDOWN_ACTIVE,
            )

    series = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=analysis.window_start,
        window_end=analysis.window_end,
        now=moment,
    )
    if evidence is None:
        resolved_evidence = compose_evidence(findings, analysis, series)
    else:
        resolved_evidence = validate_evidence(evidence)
    snapshot_before = build_metric_snapshot(findings, series, captured_at=moment)

    improvement = Improvement(
        workspace_id=workspace_id,
        project_id=project_id,
        title=clean_title,
        summary=clean_summary,
        problem=clean_problem,
        category=category,
        proposed_change=clean_proposed_change,
        dedup_key=resolved_dedup_key,
        metric_snapshot_before=snapshot_before,
        status=IMP_PROPOSED,
        severity=max_severity(findings),
        finding_ids=[str(item) for item in ids],
        evidence=resolved_evidence,
        task_id=task_id,
        created_by_session_id=created_by_session_id,
        created_by_user_id=created_by_user_id,
    )
    try:
        async with session.begin_nested():
            session.add(improvement)
            await session.flush()
    except IntegrityError as exc:
        raise CooConflictError(
            "По этой теме уже есть открытое предложение улучшения",
            coo_code=ERROR_IMP_ALREADY_OPEN,
        ) from exc
    await publish(
        session,
        event_type=IMP_CREATED,
        payload={
            "entity_id": str(improvement.id),
            "workspace_id": str(workspace_id),
            "project_id": str(project_id),
            "analysis_id": str(analysis.id),
            "status": improvement.status,
            "severity": improvement.severity,
            "findings_count": len(findings),
            "consistency": analysis.consistency,
            "base_seq": analysis.base_seq,
            "title_length": len(clean_title),
        },
        idempotency_key=f"imp:{improvement.id}:created",
        workspace_id=workspace_id,
    )
    await _notify_proposed(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        imp_id=improvement.id,
    )
    record_coo_improvement(status=improvement.status)
    return improvement


async def _notify_proposed(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    imp_id: uuid.UUID,
) -> None:
    if get_recipient_resolver() is None:
        log.warning(
            "coo.notification_resolver_missing",
            kind=NOTIFICATION_IMP_PROPOSED,
            imp_id=str(imp_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        kind=NOTIFICATION_IMP_PROPOSED,
        imp_id=imp_id,
    )
