"""Наблюдаемость воркера v2: метрики ожидания и проверка отставания миграций (D8)."""

from __future__ import annotations

from app.observability.metrics import record_migrations_pending, record_turn_wait
from app.worker.handlers import migration_check_handler
from app.worker.models import Job
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncSession

WAIT_KINDS = {"approval", "question", "acceptance"}


def test_wait_metric_contains_only_kind_label() -> None:
    """Метрика времени ожидания содержит только вид ожидания: иных меток нет."""

    for kind in WAIT_KINDS:
        record_turn_wait(kind=kind, seconds=0.25)

    families = [
        family for family in REGISTRY.collect() if family.name == "worker_turn_wait_seconds"
    ]
    assert families
    for family in families:
        for sample in family.samples:
            assert set(sample.labels) <= {"kind", "le"}
            sample_kind = sample.labels.get("kind")
            if sample_kind is not None:
                assert sample_kind in WAIT_KINDS


async def test_migration_check_reports_pending_migrations(
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Проверка отставания миграций: у актуальной базы неприменённых ревизий нет."""

    record_migrations_pending(5)
    await migration_check_handler(db_session, Job(type="worker.migration_check", payload={}))
    assert REGISTRY.get_sample_value("db_migrations_pending") == 0.0
