"""Профиль proxy: ограниченный прокси сокета и отказ при его недоступности (D4).

Прокси ограничивает набор методов API демона, но не привилегии контейнера, поэтому
режим допустим только в разработке. Недоступность прокси приводит к коду
`sandbox_unavailable` — это установленный контракт песочницы.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from app.core.config import Settings
from app.tools.contracts import SandboxSpec, ToolRunContext
from app.tools.sandbox.daemon import SandboxDaemon
from app.tools.sandbox.driver import (
    CommandResult,
    DockerSandboxDriver,
    SandboxUnavailableError,
    SpawnedProcess,
)
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PROXY_HOST = "tcp://127.0.0.1:2375"


class ProxyRunner:
    """Прокси сокета: ответ демона подменён ответом прокси."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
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
        return self.result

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


async def test_proxy_unavailable_is_reported(tmp_path: Path) -> None:
    """Недоступный прокси: песочница отвечает кодом sandbox_unavailable (D4)."""

    runner = ProxyRunner(
        CommandResult(
            returncode=1,
            stderr=b"Cannot connect to the Docker daemon at tcp://127.0.0.1:2375",
        )
    )
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="proxy", host=PROXY_HOST),
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"
    env = runner.envs[0]
    assert env is not None
    assert env["DOCKER_HOST"] == PROXY_HOST


async def test_proxy_refuses_privileged_container(tmp_path: Path) -> None:
    """Прокси отклоняет привилегированный контейнер: песочница не создаётся (D4)."""

    runner = ProxyRunner(
        CommandResult(
            returncode=125,
            stderr=b"proxy: creating privileged containers is not allowed",
        )
    )
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="proxy", host=PROXY_HOST),
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"
    assert "--privileged" not in runner.calls[0]


async def test_proxy_mode_is_allowed_outside_production() -> None:
    """Режим прокси допустим в разработке и запрещён в production (D4)."""

    from app.core.config import ConfigurationError, validate_settings

    validate_settings(Settings(environment="development", sandbox_docker_mode="proxy"))

    with pytest.raises(ConfigurationError, match="proxy не допускается в production"):
        validate_settings(
            Settings(
                environment="production",
                session_cookie_secure=True,
                database_url="postgresql+asyncpg://berry:strong@db:5432/berry",
                master_key=bytes(range(32)).hex(),
                sandbox_uid=1000,
                sandbox_gid=1000,
                sandbox_docker_mode="proxy",
            )
        )


async def test_proxy_failure_marks_sandbox_as_failed(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Отказ прокси оформляется состоянием failed и кодом sandbox_unavailable (D4)."""

    from app.agent.models import TURN_QUEUED, AgentTurn
    from app.agent.sessions import create_session
    from app.tools.models import SandboxRun
    from sqlalchemy import select

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()

    driver = DockerSandboxDriver(
        runner=ProxyRunner(
            CommandResult(returncode=1, stderr=b"Cannot connect to the Docker daemon")
        ),
        daemon=SandboxDaemon(mode="proxy", host=PROXY_HOST),
    )
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        settings=Settings(
            sandbox_root=str(tmp_path / "sandbox"),
            sandbox_image="alpine:3.20",
            sandbox_docker_mode="proxy",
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
    assert run.docker_mode == "proxy"
