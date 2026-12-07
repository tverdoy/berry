"""Контракты слоя COO: наборы статусов, видов и кодов, нейтральность модуля."""

from __future__ import annotations

import ast
from pathlib import Path

from app.coo import contracts

CONTRACTS_PATH = Path(contracts.__file__)
FORBIDDEN_IMPORTS = ("app.agent", "app.tools", "app.identity", "app.office", "app.workflow")


def _imported_modules() -> set[str]:
    tree = ast.parse(CONTRACTS_PATH.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_contracts_do_not_import_other_layers() -> None:
    """Контракты COO нейтральны: иначе появляется цикл office -> coo -> office (D1)."""

    for module in _imported_modules():
        assert not module.startswith(FORBIDDEN_IMPORTS), module


def test_imp_statuses_and_open_subset() -> None:
    assert contracts.IMP_STATUSES == ("proposed", "accepted", "rejected", "converted")
    assert contracts.IMP_OPEN_STATUSES == ("proposed", "accepted")
    assert contracts.DECISIONS == ("accepted", "rejected")
    assert set(contracts.IMP_OPEN_STATUSES) <= set(contracts.IMP_STATUSES)
    assert set(contracts.DECISIONS) <= set(contracts.IMP_STATUSES)


def test_finding_kinds_and_statuses() -> None:
    assert contracts.FINDING_KINDS == (
        "stuck",
        "cycle_time_outlier",
        "rework_spike",
        "human_wait_overrun",
        "cost_overrun",
        "failure_cluster",
        "imp_triage_stalled",
    )
    assert contracts.FINDING_STATUSES == ("open", "converted", "dismissed")


def test_metric_keys_and_wait_kinds() -> None:
    assert contracts.METRIC_KEYS == (
        "cycle_time",
        "step_cycle_time",
        "rework_rate",
        "human_wait",
        "task_cost",
        "failure_reason",
    )
    # Вызов тулза не учитывается во времени ожидания человека (A8).
    assert contracts.WAIT_KINDS == ("question", "task_acceptance", "plan_change")


def test_error_codes_are_unique_and_complete() -> None:
    assert len(contracts.COO_ERROR_CODES) == len(set(contracts.COO_ERROR_CODES))
    for code in (
        "invalid_findings",
        "too_many_findings",
        "imp_not_accepted",
        "imp_already_converted",
        "imp_already_decided",
    ):
        assert code in contracts.COO_ERROR_CODES, code


def test_analysis_consistency_and_severity_sets() -> None:
    assert contracts.ANALYSIS_STATUSES == ("running", "succeeded", "failed")
    assert contracts.TRIGGERS == ("periodic", "manual")
    assert contracts.CONSISTENCIES == ("current", "eventual")
    assert contracts.REASON_PROJECTION_LAGGED == "projection_lagged"
    assert contracts.SEVERITIES == ("info", "warning", "critical")
    assert len(contracts.SUBJECT_TYPES) == len(set(contracts.SUBJECT_TYPES))
