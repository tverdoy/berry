"""Доказательства предложения улучшения: состав, проверка и запрет текстов (D7, D13).

Числа и ссылки в доказательствах формирует система, поэтому состав доказательств
проверяется без базы: находки и агрегаты превращаются в доказательства, а текстовые
поля отклоняются.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.coo.contracts import (
    ERROR_INVALID_EVIDENCE,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
)
from app.coo.improvements import (
    ALLOWED_EVIDENCE_KEYS,
    CooValidationError,
    compose_evidence,
    max_severity,
    validate_evidence,
)
from app.coo.metrics import MetricSeries
from app.coo.models import CooAnalysis, CooFinding


def _finding(**overrides: Any) -> CooFinding:
    """Находка под тест: числа и ссылки, без текстов."""

    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "analysis_id": uuid.uuid4(),
        "kind": "stuck",
        "severity": SEVERITY_WARNING,
        "status": "open",
        "subject_type": "task",
        "subject_id": "task-42",
        "task_id": uuid.uuid4(),
        "run_id": None,
        "metric_key": "cycle_time",
        "observed_value": 120.0,
        "baseline_value": 60.0,
        "threshold": 90.0,
        "evidence": {},
        "tentative": False,
    }
    values.update(overrides)
    return CooFinding(**values)


def _analysis(**overrides: Any) -> CooAnalysis:
    """Анализ под тест: окно, позиция проекции и признак согласованности."""

    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "window_start": datetime(2026, 12, 1, tzinfo=UTC),
        "window_end": datetime(2026, 12, 2, tzinfo=UTC),
        "status": "succeeded",
        "findings_count": 1,
        "consistency": "current",
        "base_seq": 4242,
        "trigger": "periodic",
        "started_at": datetime(2026, 12, 2, tzinfo=UTC),
        "finished_at": datetime(2026, 12, 2, 0, 5, tzinfo=UTC),
    }
    values.update(overrides)
    return CooAnalysis(**values)


def _series() -> MetricSeries:
    """Агрегат метрики за окно под тест."""

    return MetricSeries(
        metric_key="cycle_time",
        dimension="code_review",
        count=10,
        sum_value=120.0,
        mean=12.0,
        p50=9.0,
        p90=30.0,
        histogram=None,
    )


def _keys(value: Any) -> set[str]:
    """Все ключи доказательств, включая вложенные."""

    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys |= _keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= _keys(item)
    return keys


def test_evidence_contains_only_allowed_keys() -> None:
    """В доказательствах только идентификаторы, числа, пороги, окно и согласованность."""

    evidence = compose_evidence([_finding()], _analysis(), [_series()])

    assert _keys(evidence) <= ALLOWED_EVIDENCE_KEYS


def test_evidence_contains_finding_numbers() -> None:
    """Наблюдаемое значение, базовое и порог берутся из находки."""

    finding = _finding(observed_value=120.0, baseline_value=60.0, threshold=90.0)

    evidence = compose_evidence([finding], _analysis())

    item = evidence["findings"][0]
    assert item["finding_id"] == str(finding.id)
    assert item["observed_value"] == 120.0
    assert item["baseline_value"] == 60.0
    assert item["threshold"] == 90.0
    assert item["kind"] == "stuck"
    assert item["subject_type"] == "task"
    assert item["subject_id"] == "task-42"


def test_evidence_contains_window_base_seq_and_consistency() -> None:
    """Окно, позиция проекции и согласованность берутся из анализа."""

    analysis = _analysis(base_seq=777, consistency="eventual")

    evidence = compose_evidence([_finding()], analysis)

    assert evidence["analysis_id"] == str(analysis.id)
    assert evidence["base_seq"] == 777
    assert evidence["consistency"] == "eventual"
    assert evidence["window"] == {
        "start": analysis.window_start.isoformat(),
        "end": analysis.window_end.isoformat(),
    }


def test_evidence_severity_is_highest_of_findings() -> None:
    """Серьёзность предложения — наивысшая среди находок."""

    findings = [
        _finding(severity=SEVERITY_INFO),
        _finding(severity=SEVERITY_CRITICAL),
        _finding(severity=SEVERITY_WARNING),
    ]

    evidence = compose_evidence(findings, _analysis())

    assert evidence["severity"] == SEVERITY_CRITICAL
    assert evidence["findings_count"] == 3


def test_evidence_contains_metric_aggregates() -> None:
    """Агрегаты метрик окна попадают в доказательства числами."""

    evidence = compose_evidence([_finding()], _analysis(), [_series()])

    assert evidence["metrics"] == [
        {
            "metric_key": "cycle_time",
            "dimension": "code_review",
            "count": 10,
            "sum_value": 120.0,
            "mean": 12.0,
            "p50": 9.0,
            "p90": 30.0,
        }
    ]


def test_evidence_has_no_text_fields() -> None:
    """Текстовых полей в доказательствах нет: только поля белого списка."""

    evidence = compose_evidence([_finding()], _analysis(), [_series()])

    keys = _keys(evidence)
    assert not keys & {"title", "summary", "problem", "text", "question", "answer", "payload"}
    assert "summary" not in str(evidence)


def test_validate_evidence_rejects_text_field() -> None:
    """Доказательства с текстовым полем отклоняются (D7)."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"summary": "Текст задачи"})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_rejects_nested_text_field() -> None:
    """Текст внутри вложенного поля доказательств тоже отклоняется (D7)."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"findings": [{"note": "комментарий"}]})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_rejects_unknown_field() -> None:
    """Поле вне белого списка отклоняется: доказательства задаёт система (D7)."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"unknown_number": 999.0})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_rejects_number_outside_section() -> None:
    """Число нельзя положить не в свой раздел: форма доказательств задана системой."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"observed_value": 999.0})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_rejects_foreign_number_in_finding() -> None:
    """В находке допустимы только её поля: лишнее число не сохраняется."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"findings": [{"finding_id": "f-1", "count": 999}]})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_rejects_non_json_value() -> None:
    """В доказательствах только значения JSON: объект состояния не принимается."""

    with pytest.raises(CooValidationError) as excinfo:
        validate_evidence({"count": object()})

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE


def test_validate_evidence_accepts_system_evidence() -> None:
    """Доказательства системы проходят ту же проверку, что и явные."""

    evidence = compose_evidence([_finding()], _analysis(), [_series()])

    assert validate_evidence(evidence) == evidence


def test_max_severity_of_empty_findings_is_info() -> None:
    """Без находок серьёзность предложения — низшая."""

    assert max_severity([]) == SEVERITY_INFO
