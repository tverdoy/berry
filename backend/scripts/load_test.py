"""Нагрузочный тест журнала событий и офиса (D15).

Запуск (из backend/):

    uv run python scripts/load_test.py --profile journal
    uv run python scripts/load_test.py --profile office
    uv run python scripts/load_test.py --profile both

Профили:

* journal — профиль проверки журнала (бывший load_event_log.py): издатели
  публикуют события, читатели читают их диапазоном. Пороги прежние: не менее
  200 событий в секунду, p95 публикации не более 50 мс, p95 чтения не более
  100 мс.
* office — профиль офиса: параллельные задачи проходят шаг роли с фиктивным
  провайдером, включая ожидание ответа человека и запрос приёмки; измеряются
  задержка взятия задачи из очереди и доля ошибок.

Общие пороги: задержка взятия задачи не более 2 с (порог применяется к p95),
доля ошибок не более 1 %, разгон 2 минуты и прогон 10 минут. Недостижение
любого порога даёт ненулевой код возврата и печать расхождения.

Тексты задач, вопросов и ответов в отчёт не попадают: печатаются только
счётчики, измеренные величины и названия профилей.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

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

PROFILE_JOURNAL = "journal"
PROFILE_OFFICE = "office"

# Пороги профиля журнала: прежние значения load_event_log.py.
MIN_PUBLISH_THROUGHPUT = 200.0
MAX_PUBLISH_P95_SECONDS = 0.05
MAX_READ_P95_SECONDS = 0.10

# Пороги профиля офиса и общие пороги прогона.
MAX_QUEUE_PICKUP_SECONDS = 2.0
MAX_ERROR_RATE = 0.01
WARMUP_SECONDS = 120
DURATION_SECONDS = 600

# Значения по умолчанию для размеров прогона.
DEFAULT_PUBLISHERS = 8
DEFAULT_READERS = 2
DEFAULT_OFFICE_SLOTS = 4

KEY_PREFIX = "loadtest:"

# Пауза между чтениями журнала: чтения не должны вытеснять публикации.
READ_PAUSE_SECONDS = 0.05

# Сценарии офисного шага: вопрос человеку и запрос приёмки.
OFFICE_ASK_HUMAN = "ask_human"
OFFICE_REQUEST_ACCEPTANCE = "request_acceptance"
OFFICE_SCENARIOS: tuple[tuple[str, str], ...] = (
    (OFFICE_ASK_HUMAN, "[office:ask_human]"),
    (OFFICE_REQUEST_ACCEPTANCE, "[office:request_acceptance]"),
)
# Сценарии офисного шага: роль, вид сценария и метка фиктивного провайдера.
OFFICE_CASES: tuple[tuple[str, str, str], ...] = (
    ("analyst", OFFICE_ASK_HUMAN, "[office:ask_human]"),
    ("tester", OFFICE_REQUEST_ACCEPTANCE, "[office:request_acceptance]"),
)

# Ответ человека на вопрос офиса: текст ответа в отчёт не попадает.
ANSWER_TEXT = "Срок согласован"

# Модель фиктивного провайдера в нагрузочном прогоне офиса.
FAKE_MODEL_ID = "fake-gpt"

# Итоговые статусы хода: после них ход больше не меняется.
TURN_FINAL_STATUSES = ("succeeded", "failed", "cancelled")

# Сколько ждём завершения хода перед тем, как считать его ошибкой.
TURN_WAIT_SECONDS = 60.0
TURN_POLL_SECONDS = 0.05

# Пауза после ошибки слота: слот не должен повторять отказ без пауз.
ERROR_PAUSE_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class JournalReport:
    """Измеренные величины профиля журнала."""

    published: int
    warmup_published: int
    publish_throughput_per_second: float
    publish_p95_seconds: float
    publish_mean_seconds: float
    read_p95_seconds: float
    read_mean_seconds: float
    read_samples: int
    events_in_workspace: int
    cleaned_up: int


@dataclass(frozen=True, slots=True)
class OfficeReport:
    """Измеренные величины профиля офиса."""

    tasks: int
    errors: int
    error_rate: float
    queue_pickup_p95_seconds: float
    queue_pickup_max_seconds: float
    task_p95_seconds: float
    questions_answered: int
    approvals_decided: int
    last_error: str = ""


@dataclass(slots=True)
class _OfficeStats:
    """Счётчики профиля офиса во время прогона."""

    tasks: int = 0
    errors: int = 0
    questions_answered: int = 0
    approvals_decided: int = 0
    durations: list[float] = field(default_factory=list)
    last_error: str = ""


def _percentile(values: list[float], fraction: float) -> float:
    """Значение процентиля списка измерений."""

    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * fraction))
    return ordered[index]


def evaluate_journal(report: JournalReport) -> list[str]:
    """Расхождения профиля журнала с порогами."""

    failures: list[str] = []
    if report.publish_throughput_per_second < MIN_PUBLISH_THROUGHPUT:
        failures.append(
            f"пропускная способность {report.publish_throughput_per_second} "
            f"< {MIN_PUBLISH_THROUGHPUT}"
        )
    if report.publish_p95_seconds > MAX_PUBLISH_P95_SECONDS:
        failures.append(f"p95 публикации {report.publish_p95_seconds} > {MAX_PUBLISH_P95_SECONDS}")
    if report.read_p95_seconds > MAX_READ_P95_SECONDS:
        failures.append(f"p95 чтения {report.read_p95_seconds} > {MAX_READ_P95_SECONDS}")
    return failures


def evaluate_office(report: OfficeReport) -> list[str]:
    """Расхождения профиля офиса с порогами."""

    failures: list[str] = []
    if report.queue_pickup_p95_seconds > MAX_QUEUE_PICKUP_SECONDS:
        failures.append(
            f"p95 задержки взятия задачи {report.queue_pickup_p95_seconds} "
            f"> {MAX_QUEUE_PICKUP_SECONDS}"
        )
    if report.error_rate > MAX_ERROR_RATE:
        failures.append(f"доля ошибок {report.error_rate} > {MAX_ERROR_RATE}")
    return failures


async def _publish_events(
    workspace_id: uuid.UUID,
    deadline: float,
    latencies: list[float],
) -> int:
    """Публикует события до истечения срока и возвращает их число."""

    factory = get_session_factory()
    published = 0
    while time.monotonic() < deadline:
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
                        "name": f"load-{published}",
                        "visibility": "workspace",
                    },
                    idempotency_key=f"{KEY_PREFIX}{uuid.uuid4()}",
                    workspace_id=workspace_id,
                )
            await session.commit()
        latencies.append(time.perf_counter() - started)
        published += 1
    return published


async def _read_events(
    workspace_id: uuid.UUID,
    deadline: float,
    latencies: list[float],
) -> int:
    """Читает диапазон событий до истечения срока и возвращает число чтений."""

    factory = get_session_factory()
    scope = EventScope(workspace_ids=frozenset({workspace_id}))
    reads = 0
    while time.monotonic() < deadline:
        started = time.perf_counter()
        async with factory() as session:
            await read_range(session, scope=scope, limit=1000)
        latencies.append(time.perf_counter() - started)
        reads += 1
        await asyncio.sleep(READ_PAUSE_SECONDS)
    return reads


async def _count_events(workspace_id: uuid.UUID) -> int:
    """Число событий workspace: сверка с числом опубликованных."""

    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            text("SELECT count(*) FROM events WHERE workspace_id = :workspace_id"),
            {"workspace_id": workspace_id},
        )
    return int(result.scalar_one())


async def _cleanup() -> int:
    """Удаляет события прогона: свои записи скрипт чистит в конце."""

    async with session_scope() as session:
        await session.execute(text("SET LOCAL berry.retention = 'on'"))
        result = await session.execute(
            delete(Event).where(Event.idempotency_key.like(f"{KEY_PREFIX}%"))
        )
        return result.rowcount if isinstance(result, CursorResult) else 0


async def run_journal_profile(
    *,
    publishers: int,
    readers: int,
    warmup_seconds: float,
    duration_seconds: float,
) -> JournalReport:
    """Профиль проверки журнала: публикация и чтение диапазоном."""

    workspace_id = uuid.uuid4()

    warmup_deadline = time.monotonic() + warmup_seconds
    warmup_counts = await asyncio.gather(
        *[_publish_events(workspace_id, warmup_deadline, []) for _ in range(publishers)]
    )
    warmup_published = sum(warmup_counts)

    publish_latencies: list[float] = []
    read_latencies: list[float] = []
    deadline = time.monotonic() + duration_seconds
    started = time.perf_counter()
    results = await asyncio.gather(
        *[_publish_events(workspace_id, deadline, publish_latencies) for _ in range(publishers)],
        *[_read_events(workspace_id, deadline, read_latencies) for _ in range(readers)],
    )
    elapsed = time.perf_counter() - started
    published = sum(results[:publishers])
    throughput = published / elapsed if elapsed else 0.0

    events_in_workspace = await _count_events(workspace_id)
    deleted = await _cleanup()

    return JournalReport(
        published=published,
        warmup_published=warmup_published,
        publish_throughput_per_second=round(throughput, 1),
        publish_p95_seconds=round(_percentile(publish_latencies, 0.95), 4),
        publish_mean_seconds=round(statistics.fmean(publish_latencies), 4)
        if publish_latencies
        else 0.0,
        read_p95_seconds=round(_percentile(read_latencies, 0.95), 4),
        read_mean_seconds=round(statistics.fmean(read_latencies), 4) if read_latencies else 0.0,
        read_samples=len(read_latencies),
        events_in_workspace=events_in_workspace,
        cleaned_up=deleted,
    )


def _ensure_backend_on_path() -> None:
    """Каталог backend в sys.path: скрипт запускается как python scripts/load_test.py."""

    backend = str(Path(__file__).resolve().parents[1])
    if backend not in sys.path:
        sys.path.insert(0, backend)


def _free_port() -> int:
    """Свободный порт для фиктивного провайдера."""

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _start_fake_provider() -> tuple[object, asyncio.Task[None], str]:
    """Поднимает фиктивный провайдер на свободном порту."""

    import uvicorn

    from scripts.fake_provider import create_app

    port = _free_port()
    config = uvicorn.Config(
        create_app(),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    return server, task, f"http://127.0.0.1:{port}/v1"


async def _wait_turn_finished(harness: object, turn_id: uuid.UUID) -> None:
    """Ждёт итогового статуса хода."""

    deadline = time.monotonic() + TURN_WAIT_SECONDS
    while time.monotonic() < deadline:
        turn = await harness.turn(turn_id)  # type: ignore[attr-defined]
        if turn.status in TURN_FINAL_STATUSES:
            return
        await asyncio.sleep(TURN_POLL_SECONDS)
    raise TimeoutError("Ход не завершился за отведённое время")


async def _office_worker(stop: asyncio.Event, latencies: list[float]) -> None:
    """Воркер профиля офиса: берёт задачи из очереди и исполняет их."""

    from app.worker import handlers  # noqa: F401 - регистрация обработчиков задач
    from app.worker.queue import claim, run_claimed_job

    worker_id = f"loadtest-{uuid.uuid4().hex[:8]}"
    while not stop.is_set():
        job_id: uuid.UUID | None = None
        created_at: datetime | None = None
        async with session_scope() as session:
            job = await claim(session, worker_id=worker_id, queues=("agent",))
            if job is not None:
                job_id = job.id
                created_at = job.created_at
        if job_id is None or created_at is None:
            await asyncio.sleep(0.02)
            continue
        latencies.append((datetime.now(UTC) - created_at).total_seconds())
        await run_claimed_job(job_id, worker_id)


async def _assign_fake_model(harness: object, base_url: str, api_key: str) -> None:
    """Назначает фиктивную модель один раз на весь прогон.

    Назначение выполняется до старта слотов: параллельная замена цепочки моделей
    из нескольких слотов приводит к конфликту строк назначения.
    """

    from app.agent.assignments import replace_chain
    from app.agent.providers import create_model, create_provider

    workspace_id = harness.workspace_id  # type: ignore[attr-defined]
    async with session_scope() as session:
        provider = await create_provider(
            session,
            workspace_id=workspace_id,
            name="Loadtest provider",
            provider_type="openai_compatible",
            base_url=base_url,
            api_key=api_key,
        )
        model = await create_model(
            session,
            provider=provider,
            model_id=FAKE_MODEL_ID,
            display_name=FAKE_MODEL_ID,
            context_window=100_000,
            max_output_tokens=4096,
            supports_tools=True,
        )
        await replace_chain(
            session,
            workspace_id=workspace_id,
            project_id=None,
            model_ids=[model.id],
        )


async def _prepare_office_turn(harness: object, *, role: str, content: str) -> uuid.UUID:
    """Создаёт задачу, ролевую сессию и ход с меткой сценария фиктивного провайдера."""

    from app.agent.messages import add_message
    from app.agent.models import (
        MESSAGE_ROLE_USER,
        SESSION_KIND_ROLE,
        TURN_QUEUED,
        AgentSession,
        AgentTurn,
    )
    from app.office.tasks import create_task

    workspace_id = harness.workspace_id  # type: ignore[attr-defined]
    project_id = harness.project_id  # type: ignore[attr-defined]
    async with session_scope() as session:
        task = await create_task(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            title="Задача нагрузки офиса",
            description="Задача профиля нагрузки офиса.",
        )
        agent_session = AgentSession(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            title=f"Роль {role}",
            kind=SESSION_KIND_ROLE,
            role_key=role,
        )
        session.add(agent_session)
        await session.flush()
        turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
        session.add(turn)
        await session.flush()
        await add_message(
            session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content=content,
            turn_id=turn.id,
        )
        return turn.id


async def _office_slot(
    harness: object,
    index: int,
    deadline: float,
    stats: _OfficeStats,
    collect: bool,
) -> None:
    """Слот профиля офиса: задача, шаг роли, ожидание человека и приёмки."""

    role, scenario, content = OFFICE_CASES[index % len(OFFICE_CASES)]
    while time.monotonic() < deadline:
        started = time.monotonic()
        try:
            turn_id = await _prepare_office_turn(harness, role=role, content=content)
            if scenario == OFFICE_ASK_HUMAN:
                await harness.answer_pending(turn_id, ANSWER_TEXT)  # type: ignore[attr-defined]
                stats.questions_answered += 1
            else:
                await harness.decide_pending(turn_id, "approve")  # type: ignore[attr-defined]
                stats.approvals_decided += 1
            await _wait_turn_finished(harness, turn_id)
        except Exception as exc:
            stats.errors += 1
            stats.last_error = type(exc).__name__
            await asyncio.sleep(ERROR_PAUSE_SECONDS)
        else:
            stats.tasks += 1
        if collect:
            stats.durations.append(time.monotonic() - started)


async def run_office_profile(
    *,
    slots: int,
    warmup_seconds: float,
    duration_seconds: float,
) -> OfficeReport:
    """Профиль офиса: параллельные задачи с фиктивным провайдером."""

    _ensure_backend_on_path()
    from evals.harness import Harness, ProviderProfile

    from scripts.fake_provider import DEFAULT_API_KEY

    server, server_task, base_url = await _start_fake_provider()
    harness = Harness(
        profile=ProviderProfile(base_url=base_url, api_key=DEFAULT_API_KEY, fake=True)
    )
    stats = _OfficeStats()
    pickup_latencies: list[float] = []
    try:
        await harness.setup()
        await _assign_fake_model(harness, base_url, DEFAULT_API_KEY)
        # Субъект действия обязателен для публикации событий офиса.
        with context_scope(
            correlation_id=str(uuid.uuid4()),
            workspace_id=str(harness.workspace_id) if harness.workspace_id else None,
            actor=Actor(type="system", id="loadtest"),
        ):
            stop = asyncio.Event()
            workers = [
                asyncio.create_task(_office_worker(stop, pickup_latencies))
                for _ in range(max(slots, 1))
            ]
            warmup_deadline = time.monotonic() + warmup_seconds
            await asyncio.gather(
                *[
                    _office_slot(harness, index, warmup_deadline, stats, collect=False)
                    for index in range(slots)
                ]
            )
            deadline = time.monotonic() + duration_seconds
            await asyncio.gather(
                *[
                    _office_slot(harness, index, deadline, stats, collect=True)
                    for index in range(slots)
                ]
            )
            stop.set()
            await asyncio.gather(*workers)
    finally:
        await harness.cleanup()
        server.should_exit = True  # type: ignore[attr-defined]
        await server_task

    total = stats.tasks + stats.errors
    return OfficeReport(
        tasks=stats.tasks,
        errors=stats.errors,
        error_rate=round(stats.errors / total, 4) if total else 0.0,
        queue_pickup_p95_seconds=round(_percentile(pickup_latencies, 0.95), 4),
        queue_pickup_max_seconds=round(max(pickup_latencies), 4) if pickup_latencies else 0.0,
        task_p95_seconds=round(_percentile(stats.durations, 0.95), 4),
        questions_answered=stats.questions_answered,
        approvals_decided=stats.approvals_decided,
        last_error=stats.last_error,
    )


def _journal_report_dict(report: JournalReport) -> dict[str, object]:
    """Отчёт профиля журнала: только числа, без содержимого событий."""

    return {
        "profile": PROFILE_JOURNAL,
        "published": report.published,
        "warmup_published": report.warmup_published,
        "publish_throughput_per_second": report.publish_throughput_per_second,
        "publish_p95_seconds": report.publish_p95_seconds,
        "publish_mean_seconds": report.publish_mean_seconds,
        "read_p95_seconds": report.read_p95_seconds,
        "read_mean_seconds": report.read_mean_seconds,
        "read_samples": report.read_samples,
        "events_in_workspace": report.events_in_workspace,
        "cleaned_up": report.cleaned_up,
    }


def _office_report_dict(report: OfficeReport) -> dict[str, object]:
    """Отчёт профиля офиса: только числа, без текстов задач и вопросов."""

    return {
        "profile": PROFILE_OFFICE,
        "tasks": report.tasks,
        "errors": report.errors,
        "error_rate": report.error_rate,
        "queue_pickup_p95_seconds": report.queue_pickup_p95_seconds,
        "queue_pickup_max_seconds": report.queue_pickup_max_seconds,
        "task_p95_seconds": report.task_p95_seconds,
        "questions_answered": report.questions_answered,
        "approvals_decided": report.approvals_decided,
        "last_error": report.last_error,
    }


def _build_parser() -> argparse.ArgumentParser:
    """Разбор аргументов командной строки."""

    parser = argparse.ArgumentParser(description="Нагрузочный тест журнала и офиса")
    parser.add_argument(
        "--profile",
        choices=(PROFILE_JOURNAL, PROFILE_OFFICE, "both"),
        default=PROFILE_JOURNAL,
        help="профиль прогона",
    )
    parser.add_argument("--publishers", type=int, default=DEFAULT_PUBLISHERS)
    parser.add_argument("--readers", type=int, default=DEFAULT_READERS)
    parser.add_argument("--office-slots", type=int, default=DEFAULT_OFFICE_SLOTS)
    parser.add_argument("--warmup-seconds", type=float, default=WARMUP_SECONDS)
    parser.add_argument("--duration-seconds", type=float, default=DURATION_SECONDS)
    return parser


async def main() -> int:
    """Прогон выбранных профилей и код возврата по порогам."""

    parser = _build_parser()
    args = parser.parse_args()

    if args.profile in (PROFILE_OFFICE, "both"):
        # Профиль офиса работает с фиктивным провайдером на loopback: адрес приватный,
        # поэтому его нужно разрешить до чтения настроек (как в eval-наборе).
        os.environ.setdefault("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS", "true")

    settings = get_settings()
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    if settings.master_key is None:
        print("BERRY_MASTER_KEY не задан: ключи провайдера не шифруются", file=sys.stderr)
        return 2

    failures: list[str] = []
    if args.profile in (PROFILE_JOURNAL, "both"):
        journal = await run_journal_profile(
            publishers=args.publishers,
            readers=args.readers,
            warmup_seconds=args.warmup_seconds,
            duration_seconds=args.duration_seconds,
        )
        print(_journal_report_dict(journal))
        failures.extend(evaluate_journal(journal))
    if args.profile in (PROFILE_OFFICE, "both"):
        office = await run_office_profile(
            slots=args.office_slots,
            warmup_seconds=args.warmup_seconds,
            duration_seconds=args.duration_seconds,
        )
        print(_office_report_dict(office))
        failures.extend(evaluate_office(office))

    await dispose_engine()
    if failures:
        print("ПОРОГИ НЕ ВЫПОЛНЕНЫ:")
        for failure in failures:
            print(f" - {failure}")
        return 1
    print("Все пороги выполнены")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
