"""Уборка песочниц: осиротевшие контейнеры и рабочие копии (D17).

Периодическая задача `sandbox.cleanup` убирает песочницы завершённых или потерянных ходов:
контейнер с меткой `berry.sandbox=true` удаляется, рабочая копия — тоже, а запись
переходит в `stopped` с кодом `orphaned`. Ветка песочницы остаётся в зеркале: коммиты
не теряются.
"""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.models import TURN_CANCELLED, TURN_FAILED, TURN_SUCCEEDED, AgentTurn
from app.core.config import get_settings
from app.core.logging import get_logger
from app.events.publisher import publish
from app.tools.contracts import SANDBOX_CREATING, SANDBOX_RUNNING, SANDBOX_STOPPED, SANDBOX_STOPPING
from app.tools.events import SANDBOX_RUN_STOPPED
from app.tools.models import SandboxRun

log = get_logger(__name__)

# Причина остановки осиротевшей песочницы.
REASON_ORPHANED = "orphaned"
# Статусы хода, после которых песочница больше не нужна.
FINISHED_TURN_STATUSES = (TURN_SUCCEEDED, TURN_FAILED, TURN_CANCELLED)
# Статусы песочницы, которые ещё можно убрать.
LIVE_SANDBOX_STATUSES = (SANDBOX_CREATING, SANDBOX_RUNNING, SANDBOX_STOPPING)


class CleanupDriver(Protocol):
    """Драйвер песочницы для уборки: остановка контейнера и список контейнеров."""

    async def stop(self, container_name: str) -> None: ...

    async def list_sandbox_containers(self) -> list[str]: ...


@dataclass(frozen=True, slots=True)
class CleanupResult:
    """Итог уборки: остановленные песочницы, контейнеры, сети, тома и рабочие копии."""

    runs_stopped: int = 0
    containers_removed: int = 0
    networks_removed: int = 0
    volumes_removed: int = 0
    workspaces_removed: int = 0


async def cleanup_orphaned_sandboxes(
    session: AsyncSession,
    *,
    driver: CleanupDriver | None = None,
    now: datetime | None = None,
    orphan_hours: int | None = None,
) -> CleanupResult:
    """Убирает осиротевшие песочницы и возвращает итог уборки.

    Осиротевшей считается песочница, чей ход завершён или чья запись старше порога
    `BERRY_SANDBOX_ORPHAN_HOURS`. Транзакция не закрывается: состояние записи и
    событие `sandbox.run_stopped` публикуются в одной транзакции вызывающего (воркер
    коммитит задачу сам).
    """

    moment = now or datetime.now(UTC)
    hours = orphan_hours if orphan_hours is not None else get_settings().sandbox_orphan_hours
    cutoff = moment - timedelta(hours=hours)
    runs = list(
        (
            await session.execute(
                select(SandboxRun)
                .where(SandboxRun.status.in_(LIVE_SANDBOX_STATUSES))
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    finished_turns = await _finished_turn_ids(session, [run.turn_id for run in runs])
    live_containers = {run.container_name for run in runs if run.container_name}
    stopped = 0
    containers = 0
    workspaces = 0
    for run in runs:
        if run.turn_id not in finished_turns and run.created_at >= cutoff:
            continue
        if driver is not None and run.container_name:
            await _stop_container(driver, run.container_name)
            containers += 1
        if _remove_workspace(run.workspace_path):
            workspaces += 1
        run.status = SANDBOX_STOPPED
        run.reason = REASON_ORPHANED
        run.finished_at = moment
        run.workspace_cleaned_at = moment
        stopped += 1
        await publish(
            session,
            event_type=SANDBOX_RUN_STOPPED,
            payload={
                "entity_id": str(run.id),
                "session_id": str(run.session_id),
                "turn_id": str(run.turn_id),
                "status": SANDBOX_STOPPED,
                "duration_ms": _duration_ms(run.started_at, moment),
                "reason": REASON_ORPHANED,
            },
            idempotency_key=f"sandbox_run:{run.id}:stopped",
            workspace_id=await _workspace_id(session, run.session_id),
        )
    if driver is not None:
        containers += await _sweep_containers(session, driver, live_containers)
    log.info(
        "sandbox.cleanup_finished",
        runs_stopped=stopped,
        containers_removed=containers,
        workspaces_removed=workspaces,
    )
    return CleanupResult(
        runs_stopped=stopped,
        containers_removed=containers,
        workspaces_removed=workspaces,
    )


@dataclass(frozen=True, slots=True)
class _OrphanCandidate:
    run_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    container_name: str | None
    workspace_path: str | None
    started_at: datetime | None


async def cleanup_orphaned_sandboxes_detached(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    driver: CleanupDriver | None = None,
    now: datetime | None = None,
    orphan_hours: int | None = None,
) -> CleanupResult:
    """Уборка осиротевших песочниц без удержания транзакции БД на время Docker/FS I/O (D11).

    Фаза 1: короткий SELECT кандидатов -> закрытие транзакции.
    Фаза 2: остановка контейнеров Docker, удаление каталогов и скан демона вне транзакции БД.
    Фаза 3: короткий UPDATE + публикация событий `sandbox.run_stopped`.
    """

    moment = now or datetime.now(UTC)
    hours = orphan_hours if orphan_hours is not None else get_settings().sandbox_orphan_hours
    cutoff = moment - timedelta(hours=hours)

    # Фаза 1: короткое чтение кандидатов без удержания соединения на время Docker I/O.
    async with session_factory() as read_session:
        runs = list(
            (
                await read_session.execute(
                    select(SandboxRun).where(SandboxRun.status.in_(LIVE_SANDBOX_STATUSES))
                )
            )
            .scalars()
            .all()
        )
        finished_turns = await _finished_turn_ids(read_session, [run.turn_id for run in runs])
        live_containers = {run.container_name for run in runs if run.container_name}
        candidates = [
            _OrphanCandidate(
                run_id=run.id,
                session_id=run.session_id,
                turn_id=run.turn_id,
                container_name=run.container_name,
                workspace_path=run.workspace_path,
                started_at=run.started_at,
            )
            for run in runs
            if run.turn_id in finished_turns or run.created_at < cutoff
        ]

    # Фаза 2: весь Docker и файловый I/O полностью вне транзакции БД.
    containers_removed = 0
    workspaces_removed = 0
    for item in candidates:
        if driver is not None and item.container_name:
            await _stop_container(driver, item.container_name)
            containers_removed += 1
        if _remove_workspace(item.workspace_path):
            workspaces_removed += 1

    # Фаза 3: короткая фиксация статуса остановленных записей и публикация событий.
    runs_stopped = 0
    if candidates:
        async with session_factory() as write_session:
            for item in candidates:
                run = (
                    await write_session.execute(
                        select(SandboxRun)
                        .where(
                            SandboxRun.id == item.run_id,
                            SandboxRun.status.in_(LIVE_SANDBOX_STATUSES),
                        )
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if run is None:
                    continue
                run.status = SANDBOX_STOPPED
                run.reason = REASON_ORPHANED
                run.finished_at = moment
                run.workspace_cleaned_at = moment
                runs_stopped += 1
                await publish(
                    write_session,
                    event_type=SANDBOX_RUN_STOPPED,
                    payload={
                        "entity_id": str(run.id),
                        "session_id": str(run.session_id),
                        "turn_id": str(run.turn_id),
                        "status": SANDBOX_STOPPED,
                        "duration_ms": _duration_ms(run.started_at, moment),
                        "reason": REASON_ORPHANED,
                    },
                    idempotency_key=f"sandbox_run:{run.id}:stopped",
                    workspace_id=await _workspace_id(write_session, run.session_id),
                )
            await write_session.commit()

    # Унифицированная уборка управляемых ресурсов Docker строго в порядке:
    # containers -> networks -> ephemeral volumes (вне транзакции БД, D4).
    networks_removed = 0
    volumes_removed = 0
    if driver is not None:
        live_run_hexes: set[str] = set()
        async with session_factory() as active_session:
            active_rows = (
                await active_session.execute(
                    select(SandboxRun.id, SandboxRun.container_name).where(
                        SandboxRun.status.in_(LIVE_SANDBOX_STATUSES)
                    )
                )
            ).all()
            live_run_hexes = {row[0].hex for row in active_rows}
            live_containers = {row[1] for row in active_rows if row[1]}

        # 1. Контейнеры (`berry.managed=true` и `berry.sandbox=true`).
        try:
            daemon_containers = await driver.list_sandbox_containers()
        except Exception as exc:
            log.warning("sandbox.cleanup_list_failed", error=str(exc))
            daemon_containers = []
        unknown = [
            name
            for name in daemon_containers
            if name not in live_containers and not any(h in name for h in live_run_hexes)
        ]
        if unknown:
            async with session_factory() as check_session:
                still_live = {name for name in unknown if await _has_live_run(check_session, name)}
            for name in unknown:
                if name in still_live:
                    continue
                await _stop_container(driver, name)
                containers_removed += 1

        # 2. Управляемые `--internal` сети (после остановки контейнеров).
        if hasattr(driver, "list_managed_networks") and hasattr(driver, "remove_network"):
            try:
                daemon_networks = await driver.list_managed_networks()
            except Exception as exc:
                log.warning("sandbox.cleanup_networks_list_failed", error=str(exc))
                daemon_networks = []
            for net_name in daemon_networks:
                if any(h in net_name for h in live_run_hexes):
                    continue
                try:
                    await driver.remove_network(net_name)
                    networks_removed += 1
                except Exception as exc:
                    log.warning("sandbox.cleanup_network_failed", network=net_name, error=str(exc))

        # 3. Управляемые эфемерные рабочие тома (никогда не трогаем agent_binary и cache).
        if hasattr(driver, "list_managed_ephemeral_volumes") and hasattr(driver, "remove_volume"):
            try:
                daemon_volumes = await driver.list_managed_ephemeral_volumes()
            except Exception as exc:
                log.warning("sandbox.cleanup_volumes_list_failed", error=str(exc))
                daemon_volumes = []
            for vol_name in daemon_volumes:
                if any(h in vol_name for h in live_run_hexes):
                    continue
                try:
                    await driver.remove_volume(vol_name)
                    volumes_removed += 1
                except Exception as exc:
                    log.warning("sandbox.cleanup_volume_failed", volume=vol_name, error=str(exc))

    log.info(
        "sandbox.cleanup_finished",
        runs_stopped=runs_stopped,
        containers_removed=containers_removed,
        networks_removed=networks_removed,
        volumes_removed=volumes_removed,
        workspaces_removed=workspaces_removed,
    )
    return CleanupResult(
        runs_stopped=runs_stopped,
        containers_removed=containers_removed,
        networks_removed=networks_removed,
        volumes_removed=volumes_removed,
        workspaces_removed=workspaces_removed,
    )


async def _finished_turn_ids(session: AsyncSession, turn_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Ходы, которые завершились: их песочницы больше не нужны."""

    if not turn_ids:
        return set()
    rows = (
        await session.execute(
            select(AgentTurn.id).where(
                AgentTurn.id.in_(turn_ids),
                AgentTurn.status.in_(FINISHED_TURN_STATUSES),
            )
        )
    ).scalars()
    return set(rows)


async def _stop_container(driver: CleanupDriver, container_name: str) -> None:
    """Останавливает контейнер песочницы: ошибка демона не роняет уборку."""

    try:
        await driver.stop(container_name)
    except Exception as exc:  # уборка не должна падать из-за одного контейнера
        log.warning("sandbox.cleanup_stop_failed", container=container_name, error=str(exc))


async def _sweep_containers(
    session: AsyncSession, driver: CleanupDriver, live_containers: set[str]
) -> int:
    """Удаляет контейнеры с меткой песочницы, у которых нет живой записи.

    Перед остановкой контейнера запись проверяется ещё раз: снимок живых записей мог не
    включать строку, заблокированную другой транзакцией (выборка идёт со `skip_locked`),
    или ход, начатый уже после выборки. Остановка такого контейнера убила бы песочницу
    идущего хода.
    """

    try:
        containers = await driver.list_sandbox_containers()
    except Exception as exc:  # демон может быть недоступен
        log.warning("sandbox.cleanup_list_failed", error=str(exc))
        return 0
    removed = 0
    for name in containers:
        if name in live_containers:
            continue
        if await _has_live_run(session, name):
            continue
        await _stop_container(driver, name)
        removed += 1
    return removed


async def _has_live_run(session: AsyncSession, container_name: str) -> bool:
    """Есть ли живая запись песочницы с этим контейнером."""

    run_id = await session.scalar(
        select(SandboxRun.id)
        .where(
            SandboxRun.container_name == container_name,
            SandboxRun.status.in_(LIVE_SANDBOX_STATUSES),
        )
        .limit(1)
    )
    return run_id is not None


def _remove_workspace(workspace_path: str | None) -> bool:
    """Удаляет рабочую копию осиротевшей песочницы."""

    if not workspace_path:
        return False
    path = Path(workspace_path)
    if not path.exists():
        return False
    shutil.rmtree(path, ignore_errors=True)
    parent = path.parent
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
    return not path.exists()


async def _workspace_id(session: AsyncSession, session_id: uuid.UUID) -> uuid.UUID | None:
    """Workspace сессии агента: событие песочницы требует workspace (D10)."""

    from app.agent.models import AgentSession

    workspace_id = await session.scalar(
        select(AgentSession.workspace_id).where(AgentSession.id == session_id)
    )
    return workspace_id


def _duration_ms(started_at: datetime | None, finished_at: datetime | None) -> int | None:
    """Длительность песочницы в миллисекундах."""

    if started_at is None or finished_at is None:
        return None
    return int((finished_at - started_at).total_seconds() * 1000)
