"""Профиль remote: демон на отдельном хосте и проверка рабочей копии (D6).

Демон на отдельном хосте монтирует путь своего хоста: если пути не совпадают, рабочая
копия оказывается пустой. Тогда песочница не считается рабочей, тулз отвечает кодом
`sandbox_unavailable`, а в лог пишется расхождение путей.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_session
from app.core.config import Settings
from app.tools.contracts import SandboxSpec, ToolRunContext
from app.tools.models import SandboxRun
from app.tools.sandbox.daemon import SandboxDaemon
from app.tools.sandbox.driver import (
    CommandResult,
    DockerSandboxDriver,
    SandboxUnavailableError,
    SpawnedProcess,
)
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

REMOTE_HOST = "tcp://sandbox.example:2376"


class RemoteRunner:
    """Демон на отдельном хосте: наличие рабочей копии задаётся тестом."""

    def __init__(self, *, workspace_available: bool) -> None:
        self.workspace_available = workspace_available
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(list(args))
        self.envs.append(dict(env) if env is not None else None)
        if "exec" in args or ("volume" in args and "create" in args):
            return CommandResult(returncode=0 if self.workspace_available else 1)
        return CommandResult(returncode=0)

    async def spawn(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> SpawnedProcess:
        raise AssertionError("долгоживущие процессы в этом тесте не запускаются")


def _spec(root: Path, run_id: uuid.UUID) -> SandboxSpec:
    workspace = root / "runs" / str(run_id) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return SandboxSpec(
        image="alpine:3.20",
        workspace_path=str(workspace),
        memory="256m",
        cpus="1",
        pids_limit=64,
        user="1000:1000",
        timeout_seconds=30.0,
        run_id=run_id,
    )


async def test_remote_mode_requires_workspace_path(tmp_path: Path) -> None:
    """Рабочая копия проверяется на хосте демона: расхождение — отказ (D6)."""

    runner = RemoteRunner(workspace_available=False)
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host=REMOTE_HOST),
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"
    env = runner.envs[0]
    assert env is not None
    assert env["DOCKER_HOST"] == REMOTE_HOST
    assert env["DOCKER_TLS_VERIFY"] == "1"


async def test_remote_mode_with_workspace_starts_container(tmp_path: Path) -> None:
    """Совпадающий путь рабочей копии: песочница создаётся (D6)."""

    runner = RemoteRunner(workspace_available=True)
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host=REMOTE_HOST),
    )

    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert name.startswith("berry-sandbox-")


async def test_remote_sandbox_is_not_working_without_workspace_path(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница в профиле remote без рабочей копии не считается рабочей (D6)."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()

    sandbox_root = tmp_path / "sandbox"
    driver = DockerSandboxDriver(
        runner=RemoteRunner(workspace_available=False),
        daemon=SandboxDaemon(mode="remote", host=REMOTE_HOST),
    )
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        settings=Settings(
            sandbox_root=str(sandbox_root),
            sandbox_image="alpine:3.20",
            sandbox_docker_mode="remote",
        ),
    )
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await manager.ensure(ctx)

    assert error.value.code == "sandbox_unavailable"
    run = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.turn_id == turn.id))
    ).scalar_one()
    assert run.status == "failed"
    assert run.reason == "sandbox_unavailable"
    assert run.docker_mode == "remote"
