"""Проверка демона песочницы при старте воркера и периодически (D7).

Проверка не поднимает исключение при недоступном демоне: результат попадает в лог и в
метрики `sandbox_daemon_reachable` и `sandbox_daemon_info{mode}`, а тулзы песочницы
отвечают кодом `sandbox_unavailable`.
"""

from __future__ import annotations

import uuid

import pytest
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_session
from app.core.config import Settings
from app.observability.metrics import render_metrics
from app.tools.sandbox.daemon import DaemonStatus
from app.tools.sandbox.driver import DockerSandboxDriver, check_sandbox_daemon
from app.worker.__main__ import startup
from app.worker.queue import PERIODIC_JOBS, get_handler
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _settings(mode: str = "rootless") -> Settings:
    return Settings(
        sandbox_docker_mode=mode,
        sandbox_uid=1000,
        sandbox_gid=1000,
    )


async def test_worker_startup_checks_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Воркер проверяет демон песочницы при старте (D7)."""

    calls: list[Settings] = []

    async def fake_check(settings: Settings) -> DaemonStatus:
        calls.append(settings)
        return DaemonStatus(reachable=True, rootless=True)

    monkeypatch.setattr("app.worker.__main__.check_sandbox_daemon", fake_check)

    await startup(_settings())

    assert len(calls) == 1
    assert calls[0].sandbox_docker_mode == "rootless"


async def test_periodic_check_updates_daemon_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Периодическая проверка обновляет метрики доступности и режима (D7)."""

    async def fake_status(self: DockerSandboxDriver) -> DaemonStatus:
        return DaemonStatus(reachable=True, rootless=True, version="27.1.0")

    monkeypatch.setattr(DockerSandboxDriver, "daemon_status", fake_status)

    await check_sandbox_daemon(_settings())

    text = render_metrics()[0].decode("utf-8")
    assert "sandbox_daemon_reachable 1.0" in text
    assert 'sandbox_daemon_info{mode="rootless"} 1.0' in text


async def test_periodic_check_reports_unreachable_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный демон отражается в метрике и не поднимает исключение (D7)."""

    async def fake_status(self: DockerSandboxDriver) -> DaemonStatus:
        return DaemonStatus(reachable=False, error="демон Docker недоступен")

    monkeypatch.setattr(DockerSandboxDriver, "daemon_status", fake_status)

    status = await check_sandbox_daemon(_settings("remote"))

    assert status.reachable is False
    text = render_metrics()[0].decode("utf-8")
    assert "sandbox_daemon_reachable 0.0" in text
    assert 'sandbox_daemon_info{mode="remote"} 1.0' in text


async def test_existing_sandbox_runs_keep_unknown_docker_mode(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Записи, созданные до Phase 8, получают режим unknown (D3)."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()

    default = (
        await db_session.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'sandbox_runs' AND column_name = 'docker_mode'"
            )
        )
    ).scalar_one()
    assert default is not None
    assert "unknown" in default

    # Запись без поля docker_mode — как строка, созданная до миграции.
    await db_session.execute(
        text(
            "INSERT INTO sandbox_runs (id, session_id, turn_id, status, image, workspace_path) "
            "VALUES (:id, :session_id, :turn_id, 'creating', 'alpine:3.20', '/tmp/w')"
        ),
        {
            "id": uuid.uuid4(),
            "session_id": agent_session.id,
            "turn_id": turn.id,
        },
    )
    mode = (
        await db_session.execute(
            text("SELECT docker_mode FROM sandbox_runs WHERE turn_id = :turn_id"),
            {"turn_id": turn.id},
        )
    ).scalar_one()

    assert mode == "unknown"


def test_periodic_daemon_check_job_is_registered() -> None:
    """Проверка демона повторяется периодической задачей (D7)."""

    assert "sandbox.daemon_check" in PERIODIC_JOBS
    assert get_handler("sandbox.daemon_check") is not None
