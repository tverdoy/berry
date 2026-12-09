"""Правила алертов Prometheus: метрики, пороги и покрытие признаков (D19).

Правило, ссылающееся на метрику, которую приложение не экспортирует, молчит вечно:
тест сверки правил с реестром метрик падает с названием правила и метрики.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# Реестр метрик приложения: без импорта модуля collectors не зарегистрированы.
import app.observability.metrics  # noqa: F401 - регистрация метрик приложения
import pytest
import yaml  # type: ignore[import-untyped]
from prometheus_client import REGISTRY

PROMETHEUS_DIR = Path(__file__).resolve().parents[3] / "deploy" / "prometheus"
ALERTS_FILE = PROMETHEUS_DIR / "alerts.yml"
PROMETHEUS_FILE = PROMETHEUS_DIR / "prometheus.yml"

# Признаки, которые обязаны закрываться правилом с порогом и описанием:
# название правила -> метрика, на которой оно построено.
REQUIRED_ALERTS: dict[str, str] = {
    "TargetDown": "up",
    "SandboxDaemonUnavailable": "sandbox_daemon_reachable",
    "WorkerWaitingPoolSaturated": "worker_waiting_pool_saturated_total",
    "WorkerJobPickupDelayed": "worker_job_pickup_delay_seconds_bucket",
    "WorkerDeadLetterJobs": "worker_dead_letter_jobs_total",
    "LongRunningWriteTransaction": "pg_long_running_write_tx_seconds",
    "ApiErrorRatioHigh": "http_errors_total",
    "DatabaseMigrationsBehind": "db_migrations_pending",
    "BackupStale": "backup_last_success_timestamp_seconds",
    "RestoreCheckFailed": "restore_check_failures_total",
    "RestoreCheckStale": "restore_check_last_success_timestamp_seconds",
}

# Встроенные метрики Prometheus (генерируются самим сервером при scraping).
_PROMETHEUS_BUILTIN_METRICS = frozenset({"up"})

# Служебные слова PromQL: функции и ключевые слова не являются метриками.
_PROMQL_FUNCTIONS = frozenset(
    {
        "abs",
        "avg",
        "avg_over_time",
        "ceil",
        "clamp_max",
        "clamp_min",
        "count_over_time",
        "days_in_month",
        "delta",
        "histogram_quantile",
        "hour",
        "increase",
        "irate",
        "label_join",
        "label_replace",
        "last_over_time",
        "ln",
        "log10",
        "log2",
        "max",
        "max_over_time",
        "min",
        "min_over_time",
        "minute",
        "month",
        "present_over_time",
        "quantile_over_time",
        "rate",
        "round",
        "scalar",
        "sgn",
        "sort",
        "sort_desc",
        "sqrt",
        "stddev",
        "stdvar",
        "sum",
        "time",
        "timestamp",
        "vector",
        "year",
    }
)
_PROMQL_KEYWORDS = frozenset(
    {
        "and",
        "bool",
        "by",
        "group_left",
        "group_right",
        "ignoring",
        "le",
        "offset",
        "on",
        "or",
        "quantile",
        "unless",
        "without",
    }
)
# Токен метрики: суффиксы длительности ("15m", "1h") метриками не являются.
_TOKEN = re.compile(r"(?<![a-zA-Z0-9_:])([a-zA-Z_:][a-zA-Z0-9_:]*)")


def _exported_series() -> set[str]:
    """Имена серий, которые приложение отдаёт в /metrics.

    У счётчика имя серии — базовое имя с суффиксом `_total`, у гистограммы —
    `_bucket`, `_sum` и `_count`. Метки серии (значения) на имена не влияют.
    """

    names: set[str] = set(_PROMETHEUS_BUILTIN_METRICS)
    for family in REGISTRY.collect():
        if family.type == "counter":
            names.add(f"{family.name}_total")
        elif family.type == "histogram":
            names.update(
                {
                    f"{family.name}_bucket",
                    f"{family.name}_sum",
                    f"{family.name}_count",
                }
            )
        elif family.type == "summary":
            names.update({f"{family.name}_sum", f"{family.name}_count"})
        else:
            names.add(family.name)
        names.update(sample.name for sample in family.samples)
    return names


def _metric_names(expr: str) -> set[str]:
    """Имена метрик в выражении правила: функции, ключевые слова, by(...) и селекторы отброшены."""

    stripped = re.sub(r"\{[^}]*\}", "", expr)
    stripped = re.sub(r"\b(?:by|without)\s*\([^)]*\)", "", stripped)
    names: set[str] = set()
    for match in _TOKEN.finditer(stripped):
        token = match.group(0)
        if stripped[match.end() :].startswith("("):
            continue
        if token in _PROMQL_FUNCTIONS or token in _PROMQL_KEYWORDS:
            continue
        names.add(token)
    return names


def _rules() -> list[dict[str, Any]]:
    """Правила из файла алертов."""

    document = yaml.safe_load(ALERTS_FILE.read_text(encoding="utf-8"))
    rules: list[dict[str, Any]] = []
    for group in document.get("groups", []):
        rules.extend(group.get("rules", []))
    return rules


def _unknown_metrics(rules: list[dict[str, Any]], exported: set[str]) -> list[tuple[str, str]]:
    """Правила с метриками, которых приложение не экспортирует."""

    unknown: list[tuple[str, str]] = []
    for rule in rules:
        for metric in sorted(_metric_names(str(rule.get("expr", "")))):
            if metric not in exported:
                unknown.append((str(rule.get("alert", "?")), metric))
    return unknown


def test_alert_rules_are_readable() -> None:
    """Файл правил существует, разбирается и содержит правила."""

    assert ALERTS_FILE.exists()
    rules = _rules()
    assert rules


def test_every_rule_uses_exported_metric() -> None:
    """Каждое правило ссылается на метрику, которую приложение экспортирует."""

    unknown = _unknown_metrics(_rules(), _exported_series())
    assert not unknown, f"правила ссылаются на неизвестные метрики: {unknown}"


def test_unknown_metric_is_detected() -> None:
    """Ссылка правила на неизвестную метрику обнаруживается сверкой."""

    unknown = _unknown_metrics(
        [{"alert": "SyntheticUnknown", "expr": "nonexistent_metric_total > 0"}],
        _exported_series(),
    )
    assert unknown == [("SyntheticUnknown", "nonexistent_metric_total")]


def test_every_rule_has_threshold_and_description() -> None:
    """У каждого правила есть порог (for) и описание (summary, description)."""

    for rule in _rules():
        name = rule.get("alert")
        assert name, rule
        assert rule.get("for"), f"у правила {name} нет порога"
        annotations = rule.get("annotations") or {}
        assert annotations.get("summary"), f"у правила {name} нет краткого описания"
        assert annotations.get("description"), f"у правила {name} нет подробного описания"
        assert rule.get("labels", {}).get("severity"), f"у правила {name} нет важности"


def test_all_signals_are_covered() -> None:
    """Для каждого признака найдено правило с нужной метрикой."""

    rules = _rules()
    by_name = {str(rule.get("alert")): rule for rule in rules}
    for alert, metric in REQUIRED_ALERTS.items():
        assert alert in by_name, f"нет правила {alert}"
        assert metric in _metric_names(str(by_name[alert].get("expr", ""))), alert


def test_prometheus_scrapes_api_and_worker() -> None:
    """Конфигурация scraping собирает метрики API и воркера и подключает правила."""

    document = yaml.safe_load(PROMETHEUS_FILE.read_text(encoding="utf-8"))
    rule_files = document.get("rule_files") or []
    assert any("alerts.yml" in str(item) for item in rule_files)

    jobs = document.get("scrape_configs") or []
    targets: set[str] = set()
    for job in jobs:
        assert job.get("metrics_path") == "/metrics"
        for config in job.get("static_configs") or []:
            targets.update(config.get("targets") or [])
    assert any("api" in target for target in targets)
    assert any("worker" in target for target in targets)


@pytest.mark.parametrize("path", [ALERTS_FILE, PROMETHEUS_FILE])
def test_prometheus_files_are_valid_yaml(path: Path) -> None:
    """Файлы Prometheus разбираются как YAML."""

    assert yaml.safe_load(path.read_text(encoding="utf-8"))
