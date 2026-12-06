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
from sqlalchemy.ext.asyncio import AsyncSession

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
    """Итог уборки: остановленные песочницы, удалённые контейнеры и рабочие копии."""

    runs_stopped: int = 0
    containers_removed: int = 0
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
