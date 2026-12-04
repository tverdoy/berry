"""Нагрузочная проверка публикации и чтения event log.

Запуск (из backend/):

    uv run python scripts/load_event_log.py

Скрипт публикует события в реальную БД (BERRY_DATABASE_URL), измеряет пропускную
способность и латентность публикации и чтения, сравнивает их с порогами из
docs/OPERATIONS.md и печатает отчёт. Свои события скрипт удаляет в конце.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime

from app.core.config import get_settings
from app.core.context import Actor, context_scope
from app.core.db import dispose_engine, get_session_factory, session_scope
from app.core.logging import configure_logging
from app.events.models import Event
from app.events.publisher import publish
from app.events.reader import EventScope, read_range
from app.identity import events as identity_events
from sqlalchemy import delete, text
from sqlalchemy.engine import CursorResult

# Пороги из docs/OPERATIONS.md.
MIN_PUBLISH_THROUGHPUT = 200.0  # событий в секунду
MAX_PUBLISH_P95_SECONDS = 0.05
MAX_READ_P95_SECONDS = 0.10

KEY_PREFIX = "loadtest:"


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * fraction))
    return ordered[index]


async def _publish_batch(workspace_id: uuid.UUID, count: int) -> list[float]:
    factory = get_session_factory()
    latencies: list[float] = []
    for index in range(count):
        started = time.perf_counter()
        async with factory() as session:
            with context_scope(
                correlation_id=str(uuid.uuid4()),
                workspace_id=str(workspace_id),
                actor=Actor(type="system", id="loadtest"),
            ):
                await publish(
                    session,
                    event_type=identity_events.PROJECT_CREATED,
                    payload={
                        "entity_id": str(uuid.uuid4()),
                        "name": f"load-{index}",
                        "visibility": "workspace",
                    },
                    idempotency_key=f"{KEY_PREFIX}{uuid.uuid4()}",
                    workspace_id=workspace_id,
                )
            await session.commit()
        latencies.append(time.perf_counter() - started)
    return latencies


async def _cleanup() -> int:
    async with session_scope() as session:
        await session.execute(text("SET LOCAL berry.retention = 'on'"))
        result = await session.execute(
            delete(Event).where(Event.idempotency_key.like(f"{KEY_PREFIX}%"))
        )
        return result.rowcount if isinstance(result, CursorResult) else 0


async def main() -> int:
    parser = argparse.ArgumentParser(description="Нагрузочная проверка event log")
    parser.add_argument("--publishers", type=int, default=8)
    parser.add_argument("--events-per-publisher", type=int, default=100)
    parser.add_argument("--read-iterations", type=int, default=20)
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    workspace_id = uuid.uuid4()
    total = args.publishers * args.events_per_publisher

    started = time.perf_counter()
    batches = await asyncio.gather(
        *[_publish_batch(workspace_id, args.events_per_publisher) for _ in range(args.publishers)]
    )
    publish_elapsed = time.perf_counter() - started
    publish_latencies = [value for batch in batches for value in batch]
    throughput = total / publish_elapsed if publish_elapsed else 0.0

    factory = get_session_factory()
    read_latencies: list[float] = []
    scope = EventScope(workspace_ids=frozenset({workspace_id}))
    for _ in range(args.read_iterations):
        read_started = time.perf_counter()
        async with factory() as session:
            events = await read_range(session, scope=scope, limit=1000)
        read_latencies.append(time.perf_counter() - read_started)
        if len(events) != total:
            print(f"предупреждение: прочитано {len(events)} из {total} событий")

    deleted = await _cleanup()
    await dispose_engine()

    report = {
        "database": settings.database_url.rsplit("@", 1)[-1],
        "published": total,
        "publish_throughput_per_second": round(throughput, 1),
        "publish_p95_seconds": round(_percentile(publish_latencies, 0.95), 4),
        "publish_mean_seconds": round(statistics.fmean(publish_latencies), 4),
        "read_p95_seconds": round(_percentile(read_latencies, 0.95), 4),
        "read_mean_seconds": round(statistics.fmean(read_latencies), 4),
        "cleaned_up": deleted,
        "finished_at": datetime.now(UTC).isoformat(),
    }
    print(report)

    failures: list[str] = []
    if report["publish_throughput_per_second"] < MIN_PUBLISH_THROUGHPUT:
        measured = report["publish_throughput_per_second"]
        failures.append(f"пропускная способность {measured} < {MIN_PUBLISH_THROUGHPUT}")
    if report["publish_p95_seconds"] > MAX_PUBLISH_P95_SECONDS:
        failures.append(
            f"p95 публикации {report['publish_p95_seconds']} > {MAX_PUBLISH_P95_SECONDS}"
        )
    if report["read_p95_seconds"] > MAX_READ_P95_SECONDS:
        failures.append(f"p95 чтения {report['read_p95_seconds']} > {MAX_READ_P95_SECONDS}")

    if failures:
        print("ПОРОГИ НЕ ВЫПОЛНЕНЫ:")
        for failure in failures:
            print(f" - {failure}")
        return 1
    print("Все пороги выполнены")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
