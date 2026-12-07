"""Эндпоинты, упомянутые в docs/OPERATIONS.md, существуют в приложении."""

from __future__ import annotations

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from app.main import app

OPERATIONS_DOC = Path(__file__).resolve().parents[3] / "docs" / "OPERATIONS.md"
ALERTS_FILE = Path(__file__).resolve().parents[3] / "deploy" / "prometheus" / "alerts.yml"
ENDPOINT_PATTERN = re.compile(r"`(/(?:api|health|metrics)[^`\s?]*)")


def _known_paths() -> set[str]:
    """Пути приложения: схема OpenAPI плюс маршруты верхнего уровня (например, /metrics)."""

    paths = {getattr(route, "path", "") for route in app.routes}
    paths.update(app.openapi().get("paths", {}))
    return paths


def test_documented_endpoints_exist() -> None:
    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    documented = set(ENDPOINT_PATTERN.findall(text))
    assert documented

    routes = _known_paths()
    for path in documented:
        normalized = re.sub(r"<([^>]+)>", r"{\1}", path)
        assert normalized in routes, path


# Разделы Phase 8: метрики, алерты, нагрузочные критерии и инциденты.
PHASE8_SECTIONS = (
    "## Алерты Prometheus",
    "## Нагрузочные критерии",
    "## Типовые инциденты Phase 8",
)

# Метрики Phase 8, которые обязан видеть оператор.
PHASE8_METRICS = (
    "worker_active_turns",
    "worker_waiting_turns",
    "worker_waiting_pool_saturated_total",
    "worker_turn_wait_seconds",
    "worker_job_pickup_delay_seconds",
    "sandbox_daemon_reachable",
    "db_migrations_pending",
    "backup_last_success_timestamp_seconds",
    "backup_last_duration_seconds",
    "restore_check_failures_total",
    "restore_check_last_success_timestamp_seconds",
)


def test_phase8_sections_are_documented() -> None:
    """Разделы эксплуатации Phase 8 описаны в OPERATIONS.md."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    for section in PHASE8_SECTIONS:
        assert section in text, section


def test_phase8_metrics_are_documented() -> None:
    """Метрики Phase 8 перечислены в OPERATIONS.md."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    for metric in PHASE8_METRICS:
        assert metric in text, metric


# Разделы бэкапа, восстановления и обслуживания: процедура описана целиком.
BACKUP_SECTIONS = (
    "## Обслуживание установки: только CLI и контейнеры",
    "### Что попадает в бэкап",
    "### Отдельное хранение мастер-ключа",
    "### Порядок восстановления",
    "### Регламент регулярной проверки восстановления",
)


def test_backup_and_restore_procedure_is_documented() -> None:
    """Процедура бэкапа, восстановления и регламент проверки описаны."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    for section in BACKUP_SECTIONS:
        assert section in text, section
    assert "scripts/backup_restore.py backup" in text
    assert "scripts/backup_restore.py restore" in text


def test_maintenance_operations_have_no_network_interface() -> None:
    """Обслуживание выполняется оператором через CLI и контейнеры (4.2)."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")

    assert "в API нет ни одного маршрута бэкапа" in text
    assert "не заводит новых прав, ролей и областей токенов" in text


def test_alert_rules_are_documented() -> None:
    """Каждое правило алерта описано в OPERATIONS.md."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    document = yaml.safe_load(ALERTS_FILE.read_text(encoding="utf-8"))
    rules = [rule for group in document.get("groups", []) for rule in group.get("rules", [])]
    assert rules
    for rule in rules:
        assert str(rule["alert"]) in text, rule["alert"]
