"""Предложения улучшения (IMP): создание, доказательства и проверка находок (D7, D13).

Предложение порождается только по находкам своего проекта и своего анализа. Доказательства
собирает система: из находок берутся наблюдаемое значение, базовое значение и порог, из
анализа — окно, `base_seq` и `consistency`, из проекции метрик — агрегаты за окно. Модель
приносит только формулировку: название, сводку и описание проблемы.

В доказательствах нет приватных текстов: допустимы только идентификаторы, числа, пороги,
окно, `base_seq` и `consistency`, поэтому запись с текстовым полем отклоняется до
сохранения (D7). Тексты предложения живут в состоянии и в журнал не попадают (D16).

Слой не смотрит в `app.identity`: права проверяет только policy-слой (D1).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    ERROR_IMP_ALREADY_OPEN,
    ERROR_INVALID_EVIDENCE,
    ERROR_INVALID_FINDINGS,
    ERROR_TOO_MANY_FINDINGS,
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

# Код ошибки аргументов вызова: модель получает его в результате тулза (D13).
ERROR_INVALID_ARGUMENTS = "invalid_arguments"

# Порядок серьёзности: серьёзность предложения берётся из находок (D7).
SEVERITY_ORDER: dict[str, int] = {
    SEVERITY_INFO: 0,
    SEVERITY_WARNING: 1,
    SEVERITY_CRITICAL: 2,
}

# Допустимые ключи доказательств: идентификаторы, числа, пороги, окно, `base_seq` и
# `consistency` (D7). Текстовых полей (сводка, текст задачи, вопрос, payload handoff)
# в списке нет, поэтому запись с ними отклоняется.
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

# Форма доказательств: у каждого раздела свой набор полей, поэтому число нельзя
# положить не туда, а текстовое поле не пройдёт проверку (D7).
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
    """Ошибка слоя COO с доменным кодом (D13).

    Слой тулзов отдаёт модели `coo_code`: по коду (`invalid_findings`,
    `too_many_findings`) модель понимает причину, не разбирая текст сообщения.
    """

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


class CooConflictError(ConflictError, CooError):
    """Конфликт состояния предложения улучшения: 409 и доменный код COO."""

    def __init__(
        self,
        message: str,
        *,
        coo_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.coo_code = coo_code


def coo_code_of(error: BaseException) -> str | None:
    """Доменный код ошибки COO; None, если ошибка не из слоя COO."""

    if isinstance(error, CooError):
        return error.coo_code or None
    return None


def _evidence_error(message: str) -> CooValidationError:
    """Ошибка доказательств: код `invalid_evidence` получает модель (D7)."""

    return CooValidationError(message, coo_code=ERROR_INVALID_EVIDENCE)


def _check_evidence(value: Any) -> None:
    """Проверяет ключи доказательств: допустимы только поля из белого списка (D7)."""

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
    """Копия доказательств из значений JSON: без объектов и без ссылок на состояние."""

    if isinstance(value, Mapping):
        return {str(key): _plain_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_evidence(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise _evidence_error("В доказательствах допустимы только строки, числа и списки")


def _check_section(value: Any, allowed: frozenset[str], section: str) -> None:
    """Проверяет раздел доказательств: допустимы только поля своего набора."""

    if not isinstance(value, dict) or not set(value) <= allowed:
        raise _evidence_error(
            f'Поля раздела "{section}" доказательств недопустимы: '
            f"ожидаются поля из {sorted(allowed)}"
        )


def _check_evidence_structure(evidence: Mapping[str, Any]) -> None:
    """Проверяет форму доказательств: числа на своих местах, текстовых полей нет."""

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
    """Проверяет доказательства и возвращает их копию (D7).

    Текстовые поля отклоняются: допустимы только идентификаторы, числа, пороги, окно,
    `base_seq` и `consistency`.
    """

    _check_evidence(evidence)
    plain = _plain_evidence(evidence)
    result = {str(key): item for key, item in plain.items()}
    _check_evidence_structure(result)
    return result


def max_severity(findings: Sequence[CooFinding]) -> str:
    """Наивысшая серьёзность среди находок: серьёзность предложения из системы."""

    if not findings:
        return SEVERITY_INFO
    return max(
        (item.severity for item in findings),
        key=lambda severity: SEVERITY_ORDER.get(severity, 0),
    )


def _finding_evidence(finding: CooFinding) -> dict[str, Any]:
    """Числа и ссылки одной находки: без текстов (D7)."""

    return {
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


def _metric_evidence(series: MetricSeries) -> dict[str, Any]:
    """Агрегат метрики за окно: только числа и коды (D7)."""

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
    """Доказательства предложения: числа и ссылки из системы (D7, D13)."""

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


async def build_evidence(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    findings: Sequence[CooFinding],
    analysis: CooAnalysis | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Доказательства предложения из находок и агрегатов метрик окна (D7, D13)."""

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
    """Идентификаторы находок из аргументов вызова: мусор — `invalid_findings`."""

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


async def load_findings(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    finding_ids: Sequence[uuid.UUID],
) -> list[CooFinding]:
    """Находки предложения: только своего проекта и своего анализа (D7).

    Находка чужого проекта, чужого workspace или чужого анализа отклоняется: модель
    получает код `invalid_findings`.
    """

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
    if len({row.analysis_id for row in rows}) > 1:
        raise CooValidationError(
            "Находки относятся к разным анализам",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    return sorted(rows, key=lambda row: str(row.id))


async def create_improvement(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    title: str,
    summary: str,
    problem: str,
    finding_ids: Sequence[str | uuid.UUID],
    task_id: uuid.UUID | None = None,
    created_by_session_id: uuid.UUID | None = None,
    created_by_user_id: uuid.UUID | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> Improvement:
    """Создаёт предложение улучшения в статусе `proposed` (D7, D13).

    Доказательства собирает система: из находок и агрегатов окна. Явный набор
    доказательств принимается только от доверенных слоёв и сохраняется лишь после
    проверки: текстовые поля отклоняются (D7).
    """

    clean_title = title.strip()
    clean_summary = summary.strip()
    clean_problem = problem.strip()
    if not clean_title or not clean_summary or not clean_problem:
        raise CooValidationError(
            "Название, сводка и описание проблемы обязательны",
            coo_code=ERROR_INVALID_ARGUMENTS,
        )
    ids = _parse_finding_ids(finding_ids)
    limit = get_settings().coo_max_findings_per_imp
    if len(ids) > limit:
        raise CooValidationError(
            f"Число находок превышает предел {limit} на одно предложение",
            coo_code=ERROR_TOO_MANY_FINDINGS,
        )
    findings = await load_findings(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        finding_ids=ids,
    )
    analysis = await session.get(CooAnalysis, findings[0].analysis_id)
    if analysis is None:
        raise CooValidationError(
            "Анализ находки не найден",
            coo_code=ERROR_INVALID_FINDINGS,
        )
    if evidence is None:
        resolved_evidence = await build_evidence(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            findings=findings,
            analysis=analysis,
        )
    else:
        resolved_evidence = validate_evidence(evidence)
    improvement = Improvement(
        workspace_id=workspace_id,
        project_id=project_id,
        title=clean_title,
        summary=clean_summary,
        problem=clean_problem,
        status=IMP_PROPOSED,
        severity=max_severity(findings),
        finding_ids=[str(item) for item in ids],
        evidence=resolved_evidence,
        task_id=task_id,
        created_by_session_id=created_by_session_id,
        created_by_user_id=created_by_user_id,
    )
    try:
        # Savepoint: дубль открытого предложения по теме откатывает только эту вставку.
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
    """Уведомление о предложении: участники проекта с правом `imp.triage` (D17).

    Получателей выбирает резолвер офисного слоя по праву на решение. Резолвер
    регистрируется в точке композиции: без него уведомление не создаётся, а
    предложение остаётся на рассмотрении.
    """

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
