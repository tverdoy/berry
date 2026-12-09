"""Push-fanout журнала событий на одном выделенном `LISTEN/NOTIFY` соединении (v2, D10).

Один фоновый читатель на процесс API слушает канал `berry_events` через выделенное
непулированное соединение `asyncpg` и раздаёт события всем SSE-подписчикам в памяти:
- Zero-stall: уже закоммиченные события с `txid >= xmin` доставляются подписчикам
  мгновенно (0 мс задержки при параллельной длинной транзакции) и отслеживаются в
  `delivered_above_xmin: set[tuple[int, int]]`.
- Zero-lost-wakeup: пока в БД есть активные пишущие транзакции (`xmin < xmax`) или
  непустой `delivered_above_xmin`, крутится ограниченный прогрессивный re-check
  (`50ms -> 200ms -> 1s`), плюс 15с страховочный полл.
- Мгновенный отзыв прав: события отзыва сессий/токенов/членства/проектов рассылаются
  как управляющий сигнал всем активным подписчикам независимо от фильтра `types`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
import weakref
from dataclasses import dataclass
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy import select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.events.cursor import ZERO_CURSOR, EventCursor
from app.events.models import Event
from app.events.publisher import EVENT_NOTIFY_CHANNEL

log = get_logger(__name__)

# События, требующие немедленной перепроверки доступа / видимости проектов в живых SSE-потоках.
REVOCATION_AND_SCOPE_EVENTS: frozenset[str] = frozenset(
    {
        "identity.logout",
        "identity.session_revoked",
        "identity.token_revoked",
        "identity.membership_removed",
        "identity.role_changed",
        "project.created",
        "project.updated",
        "project.deleted",
        "project.member_added",
        "project.member_removed",
        "access.user_deactivated",
        "access.password_changed",
        "access.session_revoked",
        "access.member_removed",
    }
)

RECHECK_STEPS_SECONDS: tuple[float, ...] = (0.05, 0.2, 1.0)
FALLBACK_POLL_SECONDS = 15.0
RECONNECT_DELAY_SECONDS = 0.5
FANOUT_BATCH_SIZE = 500
SUBSCRIBER_QUEUE_MAXSIZE = 1024


def _asyncpg_dsn(database_url: str) -> str:
    return database_url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres://", "postgresql://"
    )


@dataclass(frozen=True, slots=True)
class FanoutMessage:
    """Сообщение в очереди SSE-подписчика: событие, сигнал отзыва доступа или сигнал gap."""

    kind: str  # "event" | "revocation" | "gap"
    event: Event | None = None
    reason: str | None = None


@dataclass(slots=True)
class Subscriber:
    """Подписчик in-memory раздачи событий."""

    id: uuid.UUID
    queue: asyncio.Queue[FanoutMessage]
    workspace_ids: frozenset[uuid.UUID] | None = None
    include_global: bool = False


class EventFanout:
    """Единый per-process `LISTEN/NOTIFY` потребитель и in-memory брокер для SSE."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        fallback_poll_seconds: float = FALLBACK_POLL_SECONDS,
    ) -> None:
        self._database_url = database_url
        self._session_factory = session_factory
        self._fallback_poll_seconds = fallback_poll_seconds
        self._subscribers: dict[uuid.UUID, Subscriber] = {}
        self._safe_cursor: EventCursor = ZERO_CURSOR
        self._delivered_above_xmin: set[tuple[int, int]] = set()
        self._wakeup: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._listen_conn: Any | None = None
        self._start_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        _ACTIVE_FANOUTS.add(self)

    @property
    def safe_cursor(self) -> EventCursor:
        return self._safe_cursor

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _resolved_dsn(self) -> str:
        url = self._database_url or get_settings().database_url
        return _asyncpg_dsn(url)

    def _resolved_factory(self) -> async_sessionmaker[AsyncSession]:
        return self._session_factory or get_session_factory()

    async def ensure_started(self) -> None:
        """Запускает фоновый `LISTEN` и pump-цикл (идемпотентно на текущем event loop)."""

        loop = asyncio.get_running_loop()
        if self._task is not None and not self._task.done() and self._loop is loop:
            return
        if self._start_lock is None or self._loop is not loop:
            self._start_lock = asyncio.Lock()
            self._loop = loop
        async with self._start_lock:
            if self._task is not None and not self._task.done():
                return
            self._wakeup = asyncio.Event()
            self._stop = asyncio.Event()
            # Подключаем LISTEN ДО инициализации курсора: любые коммиты во время старта
            # уже разбудят _wakeup и не будут пропущены.
            await self._connect_listener()
            await self._init_cursor()
            self._task = asyncio.create_task(self._run(), name="berry-event-fanout")

    async def _init_cursor(self) -> None:
        factory = self._resolved_factory()
        try:
            async with factory() as session:
                row = (
                    await session.execute(
                        select(Event.txid, Event.seq)
                        .order_by(Event.txid.desc(), Event.seq.desc())
                        .limit(1)
                    )
                ).first()
                xmin_row = (
                    await session.execute(
                        text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text")
                    )
                ).scalar_one()
                xmin = int(xmin_row)
                if row is not None:
                    head_txid, head_seq = int(row[0]), int(row[1])
                    if head_txid < xmin:
                        self._safe_cursor = EventCursor(txid=head_txid, seq=head_seq)
                    else:
                        # При активной длинной транзакции не перепрыгиваем через xmin.
                        safe_row = (
                            await session.execute(
                                select(Event.txid, Event.seq)
                                .where(Event.txid < xmin)
                                .order_by(Event.txid.desc(), Event.seq.desc())
                                .limit(1)
                            )
                        ).first()
                        self._safe_cursor = (
                            EventCursor(txid=int(safe_row[0]), seq=int(safe_row[1]))
                            if safe_row is not None
                            else ZERO_CURSOR
                        )
                else:
                    self._safe_cursor = ZERO_CURSOR
        except Exception:
            log.warning("event_fanout.init_cursor_failed", exc_info=True)
            self._safe_cursor = ZERO_CURSOR

    async def stop(self) -> None:
        """Останавливает фоновый listener и закрывает непулированное `asyncpg` соединение."""

        if self._stop is not None:
            self._stop.set()
        if self._wakeup is not None:
            self._wakeup.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self._close_listener()
        self._subscribers.clear()
        self._delivered_above_xmin.clear()

    def subscribe(
        self,
        *,
        workspace_ids: frozenset[uuid.UUID] | None = None,
        include_global: bool = False,
    ) -> Subscriber:
        """Регистрирует нового SSE-подписчика в памяти (до начального catch-up)."""

        sub = Subscriber(
            id=uuid.uuid4(),
            queue=asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_MAXSIZE),
            workspace_ids=workspace_ids,
            include_global=include_global,
        )
        self._subscribers[sub.id] = sub
        return sub

    def update_subscription(
        self,
        sub: Subscriber,
        *,
        workspace_ids: frozenset[uuid.UUID] | None,
        include_global: bool,
    ) -> None:
        """Обновляет фильтр workspace подписчика после перепроверки прав."""

        sub.workspace_ids = workspace_ids
        sub.include_global = include_global

    def unsubscribe(self, sub: Subscriber) -> None:
        self._subscribers.pop(sub.id, None)

    def notify_local(self) -> None:
        """Будит pump-цикл локально (используется в тестах или после локальной записи)."""

        if self._wakeup is not None:
            self._wakeup.set()

    def _on_pg_notify(
        self, _conn: Any, _pid: int, _channel: str, _payload: str
    ) -> None:
        if self._wakeup is not None:
            self._wakeup.set()

    async def _close_listener(self) -> None:
        conn = self._listen_conn
        self._listen_conn = None
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.remove_listener(EVENT_NOTIFY_CHANNEL, self._on_pg_notify)
            with contextlib.suppress(Exception):
                await conn.close()

    async def _connect_listener(self) -> bool:
        await self._close_listener()
        try:
            conn = await asyncpg.connect(self._resolved_dsn())
            await conn.add_listener(EVENT_NOTIFY_CHANNEL, self._on_pg_notify)
            self._listen_conn = conn
            return True
        except Exception:
            log.warning("event_fanout.listen_connect_failed", exc_info=True)
            return False

    async def _run(self) -> None:
        stop_event = self._stop
        wakeup_event = self._wakeup
        if stop_event is None or wakeup_event is None:
            return
        recheck_idx = 0

        if self._listen_conn is None or self._listen_conn.is_closed():
            await self._connect_listener()

        while not stop_event.is_set():
            if self._listen_conn is None or self._listen_conn.is_closed():
                connected = await self._connect_listener()
                if not connected:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=RECONNECT_DELAY_SECONDS)
                    except TimeoutError:
                        pass
                    continue
                # После переподключения сразу перечитываем журнал, чтобы не потерять события.
                wakeup_event.set()

            wakeup_event.clear()
            try:
                has_inflight, advanced = await self._pump_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("event_fanout.pump_failed", exc_info=True)
                await self._close_listener()
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=RECONNECT_DELAY_SECONDS)
                except TimeoutError:
                    pass
                continue

            if advanced:
                recheck_idx = 0
            if has_inflight or self._delivered_above_xmin:
                timeout = RECHECK_STEPS_SECONDS[min(recheck_idx, len(RECHECK_STEPS_SECONDS) - 1)]
                recheck_idx = min(recheck_idx + 1, len(RECHECK_STEPS_SECONDS) - 1)
            else:
                recheck_idx = 0
                timeout = self._fallback_poll_seconds

            if wakeup_event.is_set():
                continue

            wait_wakeup = asyncio.create_task(wakeup_event.wait())
            wait_stop = asyncio.create_task(stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    (wait_wakeup, wait_stop),
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if wait_wakeup in done:
                    recheck_idx = 0
            except asyncio.CancelledError:
                wait_wakeup.cancel()
                wait_stop.cancel()
                raise

        await self._close_listener()

    async def _pump_once(self) -> tuple[bool, bool]:
        """Считывает новые закоммиченные события и раздаёт их живым подписчикам.

        Возвращает `(has_inflight_tx, advanced)`.
        """

        factory = self._resolved_factory()
        advanced = False
        has_inflight = False

        while True:
            async with factory() as session:
                snap_row = (
                    await session.execute(
                        text(
                            "SELECT pg_snapshot_xmin(pg_current_snapshot())::text, "
                            "pg_snapshot_xmax(pg_current_snapshot())::text"
                        )
                    )
                ).one()
                xmin = int(snap_row[0])
                xmax = int(snap_row[1])
                has_inflight = xmin < xmax

                rows = list(
                    (
                        await session.execute(
                            select(Event)
                            .where(
                                tuple_(Event.txid, Event.seq)
                                > (self._safe_cursor.txid, self._safe_cursor.seq)
                            )
                            .order_by(Event.txid, Event.seq)
                            .limit(FANOUT_BATCH_SIZE)
                        )
                    )
                    .scalars()
                    .all()
                )

            # Освобождаем ранее доставленные события, чей txid теперь строго ниже xmin.
            for txid_val, seq_val in list(self._delivered_above_xmin):
                if txid_val < xmin:
                    candidate = EventCursor(txid=txid_val, seq=seq_val)
                    if candidate > self._safe_cursor:
                        self._safe_cursor = candidate
                        advanced = True
                    self._delivered_above_xmin.discard((txid_val, seq_val))

            for event in rows:
                ev_txid = int(event.txid)
                ev_seq = int(event.seq)
                key = (ev_txid, ev_seq)
                if key in self._delivered_above_xmin:
                    continue
                self._broadcast(event)
                advanced = True
                if ev_txid < xmin:
                    candidate = EventCursor(txid=ev_txid, seq=ev_seq)
                    if candidate > self._safe_cursor:
                        self._safe_cursor = candidate
                else:
                    self._delivered_above_xmin.add(key)

            if len(rows) < FANOUT_BATCH_SIZE:
                break

        return has_inflight, advanced

    def _enqueue(self, sub: Subscriber, message: FanoutMessage) -> None:
        try:
            sub.queue.put_nowait(message)
        except asyncio.QueueFull:
            # Переполненный медленный подписчик получает сигнал gap и освобождает очередь.
            while not sub.queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    sub.queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                sub.queue.put_nowait(FanoutMessage(kind="gap", reason="slow_consumer"))

    def _broadcast(self, event: Event) -> None:
        is_revocation = event.type in REVOCATION_AND_SCOPE_EVENTS
        for sub in list(self._subscribers.values()):
            if is_revocation:
                self._enqueue(sub, FanoutMessage(kind="revocation", event=event))
            if event.workspace_id is None:
                if not sub.include_global:
                    continue
            elif sub.workspace_ids is not None and event.workspace_id not in sub.workspace_ids:
                continue
            self._enqueue(sub, FanoutMessage(kind="event", event=event))


_ACTIVE_FANOUTS: weakref.WeakSet[EventFanout] = weakref.WeakSet()


async def stop_all_fanouts() -> None:
    """Останавливает все активные fanout-брокеры (при остановке пула БД / завершении тестов)."""

    for fanout in list(_ACTIVE_FANOUTS):
        with contextlib.suppress(Exception):
            await fanout.stop()
