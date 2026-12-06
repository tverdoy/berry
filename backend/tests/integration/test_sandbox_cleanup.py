"""Уборка песочниц: осиротевшая запись, контейнер и рабочая копия (D17)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.agent.models import TURN_QUEUED, TURN_SUCCEEDED, AgentTurn
from app.agent.sessions import create_session
from app.events.models import Event
from app.tools.events import SANDBOX_RUN_STOPPED
from app.tools.models import SandboxRun
from app.tools.sandbox.cleanup import cleanup_orphaned_sandboxes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class FakeDriver:
    """Драйвер песочницы подменён: контейнеры только фиксируются."""

    def __init__(self, containers: list[str] | None = None) -> None:
        self.containers = list(containers or [])
        self.stopped: list[str] = []

    async def stop(self, container_name: str) -> None:
        self.stopped.append(container_name)
        if container_name in self.containers:
            self.containers.remove(container_name)

    async def list_sandbox_containers(self) -> list[str]:
        return list(self.containers)


class LateDriver(FakeDriver):
    """Драйвер, который перед списком контейнеров создаёт живую песочницу."""

    def __init__(self, containers: list[str], on_list: Callable[[], Awaitable[None]]) -> None:
        super().__init__(containers)
        self._on_list = on_list

    async def list_sandbox_containers(self) -> list[str]:
        await self._on_list()
        return list(self.containers)


async def _session_and_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    turn_status: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Сессия агента и ход с заданным статусом."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=turn_status)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return agent_session.id, turn.id


async def test_finished_turn_sandbox_is_cleaned(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница завершённого хода убирается: запись stopped с кодом orphaned."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_SUCCEEDED,
    )
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    container_name = "berry-sandbox-abc"
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name=container_name,
        workspace_path=str(workspace),
        started_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id
    driver = FakeDriver([container_name])

    result = await cleanup_orphaned_sandboxes(db_session, driver=driver)
    await db_session.commit()

    assert result.runs_stopped == 1
    assert result.containers_removed == 1
    assert result.workspaces_removed == 1
    assert driver.stopped == [container_name]
    assert not workspace.exists()
    db_session.expire_all()
    stored = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == run_id))
    ).scalar_one()
    assert stored.status == "stopped"
    assert stored.reason == "orphaned"
    events = list(
        (await db_session.execute(select(Event).where(Event.type == SANDBOX_RUN_STOPPED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["reason"] == "orphaned"


async def test_old_sandbox_of_active_turn_is_cleaned(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница старше порога осиротевания убирается и при активном ходе."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_QUEUED,
    )
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-old",
        workspace_path=str(workspace),
        created_at=datetime.now(UTC) - timedelta(hours=8),
        started_at=datetime.now(UTC) - timedelta(hours=8),
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id
    driver = FakeDriver(["berry-sandbox-old"])

    result = await cleanup_orphaned_sandboxes(
        db_session, driver=driver, orphan_hours=6, now=datetime.now(UTC)
    )
    await db_session.commit()

    assert result.runs_stopped == 1
    assert driver.stopped == ["berry-sandbox-old"]
    db_session.expire_all()
    stored = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == run_id))
    ).scalar_one()
    assert stored.status == "stopped"
    assert stored.reason == "orphaned"


async def test_live_sandbox_is_kept(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница активного хода остаётся на месте."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_QUEUED,
    )
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-live",
        workspace_path=str(workspace),
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id
    driver = FakeDriver(["berry-sandbox-live"])

    result = await cleanup_orphaned_sandboxes(db_session, driver=driver)
    await db_session.commit()

    assert result.runs_stopped == 0
    assert result.containers_removed == 0
    assert driver.stopped == []
    assert workspace.exists()
    db_session.expire_all()
    stored = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == run_id))
    ).scalar_one()
    assert stored.status == "running"


async def test_orphan_container_without_record_is_removed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Контейнер с меткой песочницы без записи тоже удаляется."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_QUEUED,
    )
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-live",
        workspace_path=str(workspace),
    )
    db_session.add(run)
    await db_session.commit()
    driver = FakeDriver(["berry-sandbox-live", "berry-sandbox-lost"])

    result = await cleanup_orphaned_sandboxes(db_session, driver=driver)
    await db_session.commit()

    assert result.runs_stopped == 0
    assert result.containers_removed == 1
    assert driver.stopped == ["berry-sandbox-lost"]


async def test_cleanup_keeps_container_of_locked_live_run(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Строка живой песочницы заблокирована другой транзакцией: контейнер не трогаем."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_QUEUED,
    )
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-locked",
        workspace_path=str(tmp_path / "locked" / "workspace"),
    )
    db_session.add(run)
    await db_session.commit()
    driver = FakeDriver(["berry-sandbox-locked", "berry-sandbox-lost"])

    async with session_factory() as other:
        # Другой воркер держит строку: выборка со skip_locked её не видит.
        await other.execute(select(SandboxRun.id).where(SandboxRun.id == run.id).with_for_update())
        result = await cleanup_orphaned_sandboxes(db_session, driver=driver)
        await db_session.commit()
        await other.rollback()

    assert result.runs_stopped == 0
    assert result.containers_removed == 1
    assert driver.stopped == ["berry-sandbox-lost"]


async def test_cleanup_keeps_container_of_run_started_after_snapshot(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Ход начался уже после выборки живых записей: его контейнер не трогаем."""

    async def start_new_run() -> None:
        async with session_factory() as other:
            new_session_id, new_turn_id = await _session_and_turn(
                other,
                workspace_id=workspace_id,
                project_id=project_id,
                turn_status=TURN_QUEUED,
            )
            other.add(
                SandboxRun(
                    session_id=new_session_id,
                    turn_id=new_turn_id,
                    status="running",
                    image="alpine:3.20",
                    container_name="berry-sandbox-fresh",
                    workspace_path=str(tmp_path / "fresh" / "workspace"),
                )
            )
            await other.commit()

    # Фикстуры workspace и проекта должны быть видны чужой сессии.
    await db_session.commit()
    driver = LateDriver(["berry-sandbox-fresh", "berry-sandbox-lost"], start_new_run)

    result = await cleanup_orphaned_sandboxes(db_session, driver=driver)
    await db_session.commit()

    assert result.runs_stopped == 0
    assert result.containers_removed == 1
    assert driver.stopped == ["berry-sandbox-lost"]


async def test_cleanup_without_driver_only_updates_records(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Без драйвера уборка переводит записи, но не трогает контейнеры."""

    session_id, turn_id = await _session_and_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        turn_status=TURN_SUCCEEDED,
    )
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    run = SandboxRun(
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-abc",
        workspace_path=str(workspace),
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id

    result = await cleanup_orphaned_sandboxes(db_session)
    await db_session.commit()

    assert result.runs_stopped == 1
    assert result.containers_removed == 0
    db_session.expire_all()
    stored = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == run_id))
    ).scalar_one()
    assert stored.status == "stopped"


def test_cleanup_result_defaults_are_zero() -> None:
    """Итог уборки без действий содержит нули."""

    from app.tools.sandbox.cleanup import CleanupResult

    result = CleanupResult()

    assert result.runs_stopped == 0
    assert result.containers_removed == 0
    assert result.workspaces_removed == 0
