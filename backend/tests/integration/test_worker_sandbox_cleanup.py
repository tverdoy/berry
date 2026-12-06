"""Периодическая уборка песочниц в воркере: регистрация задачи и прогон (D17).

Проверяются: задача sandbox.cleanup зарегистрирована и выполняется раз в час,
обработчик переводит осиротевшую запись в stopped с кодом orphaned и публикует
событие остановки.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.agent.models import TURN_FAILED, TURN_RUNNING, TURN_SUCCEEDED, AgentTurn
from app.agent.sessions import create_session
from app.events.models import Event
from app.tools.contracts import (
    APPROVAL_PENDING,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
    TOOL_KIND_BUILTIN,
)
from app.tools.events import SANDBOX_RUN_STOPPED
from app.tools.models import AgentToolCall, SandboxRun, ToolApproval
from app.worker.handlers import sandbox_cleanup_handler
from app.worker.models import Job
from app.worker.queue import PERIODIC_JOBS, get_handler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class FakeDockerDriver:
    """Драйвер Docker подменён: контейнеры только фиксируются."""

    def __init__(self, **_kwargs: object) -> None:
        self.stopped: list[str] = []
        self.containers: list[str] = ["berry-sandbox-orphan"]

    async def stop(self, container_name: str) -> None:
        self.stopped.append(container_name)
        if container_name in self.containers:
            self.containers.remove(container_name)

    async def list_sandbox_containers(self) -> list[str]:
        return list(self.containers)


def test_sandbox_cleanup_is_registered_periodic_job() -> None:
    """Задача уборки зарегистрирована и ставится раз в час (D17)."""

    assert PERIODIC_JOBS["sandbox.cleanup"] == 3600
    assert get_handler("sandbox.cleanup") is sandbox_cleanup_handler


async def test_sandbox_cleanup_job_stops_orphaned_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обработчик убирает песочницу завершённого хода и публикует событие."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_SUCCEEDED)
    db_session.add(turn)
    await db_session.flush()
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    run = SandboxRun(
        session_id=agent_session.id,
        turn_id=turn.id,
        status="running",
        image="alpine:3.20",
        container_name="berry-sandbox-orphan",
        workspace_path=str(workspace),
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id

    monkeypatch.setattr("app.worker.handlers.DockerSandboxDriver", FakeDockerDriver)
    job = Job(type="sandbox.cleanup", payload={}, queue="default", max_attempts=1)

    await sandbox_cleanup_handler(db_session, job)

    db_session.expire_all()
    stored = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == run_id))
    ).scalar_one()
    assert stored.status == "stopped"
    assert stored.reason == "orphaned"
    assert not workspace.exists()
    events = list(
        (await db_session.execute(select(Event).where(Event.type == SANDBOX_RUN_STOPPED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["reason"] == "orphaned"


async def test_sandbox_cleanup_cancels_open_calls_and_approvals(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Открытые вызовы и ожидающие запросы хода с потерянным исполнителем отменяются (D17)."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_FAILED)
    db_session.add(turn)
    await db_session.flush()
    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="shell_exec",
        kind=TOOL_KIND_BUILTIN,
        arguments={"command": "ls"},
        status=TOOL_CALL_RUNNING,
    )
    db_session.add(call)
    await db_session.flush()
    approval = ToolApproval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "ls"},
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(approval)
    workspace = tmp_path / "runs" / str(uuid.uuid4()) / "workspace"
    workspace.mkdir(parents=True)
    db_session.add(
        SandboxRun(
            session_id=agent_session.id,
            turn_id=turn.id,
            status="running",
            image="alpine:3.20",
            container_name="berry-sandbox-lost",
            workspace_path=str(workspace),
        )
    )
    await db_session.commit()
    call_id = call.id
    approval_id = approval.id

    monkeypatch.setattr("app.worker.handlers.DockerSandboxDriver", FakeDockerDriver)
    job = Job(type="sandbox.cleanup", payload={}, queue="default", max_attempts=1)

    await sandbox_cleanup_handler(db_session, job)

    db_session.expire_all()
    stored_call = (
        await db_session.execute(select(AgentToolCall).where(AgentToolCall.id == call_id))
    ).scalar_one()
    stored_approval = (
        await db_session.execute(select(ToolApproval).where(ToolApproval.id == approval_id))
    ).scalar_one()
    assert stored_call.status == "cancelled"
    assert stored_approval.status == "cancelled"


async def test_cleanup_cancels_open_calls_and_approvals_without_sandbox(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ход, потерянный до создания песочницы, тоже закрывается: запись песочницы не нужна (D17)."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_FAILED)
    db_session.add(turn)
    await db_session.flush()
    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="shell_exec",
        kind=TOOL_KIND_BUILTIN,
        arguments={"command": "ls"},
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = ToolApproval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "ls"},
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(approval)
    await db_session.commit()
    call_id = call.id
    approval_id = approval.id

    monkeypatch.setattr("app.worker.handlers.DockerSandboxDriver", FakeDockerDriver)
    job = Job(type="sandbox.cleanup", payload={}, queue="default", max_attempts=1)

    await sandbox_cleanup_handler(db_session, job)

    db_session.expire_all()
    stored_call = (
        await db_session.execute(select(AgentToolCall).where(AgentToolCall.id == call_id))
    ).scalar_one()
    stored_approval = (
        await db_session.execute(select(ToolApproval).where(ToolApproval.id == approval_id))
    ).scalar_one()
    assert stored_call.status == "cancelled"
    assert stored_approval.status == "cancelled"


async def test_cleanup_keeps_open_calls_of_running_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ход, который ещё исполняется, уборка не трогает: его вызовы и запросы остаются открытыми."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    call = AgentToolCall(
        session_id=agent_session.id,
        turn_id=turn.id,
        seq=1,
        iteration=1,
        position=1,
        name="shell_exec",
        kind=TOOL_KIND_BUILTIN,
        arguments={"command": "ls"},
        status=TOOL_CALL_PENDING_APPROVAL,
    )
    db_session.add(call)
    await db_session.flush()
    approval = ToolApproval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=call.id,
        tool_name="shell_exec",
        arguments={"command": "ls"},
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(approval)
    await db_session.commit()
    call_id = call.id
    approval_id = approval.id

    monkeypatch.setattr("app.worker.handlers.DockerSandboxDriver", FakeDockerDriver)
    job = Job(type="sandbox.cleanup", payload={}, queue="default", max_attempts=1)

    await sandbox_cleanup_handler(db_session, job)

    db_session.expire_all()
    stored_call = (
        await db_session.execute(select(AgentToolCall).where(AgentToolCall.id == call_id))
    ).scalar_one()
    stored_approval = (
        await db_session.execute(select(ToolApproval).where(ToolApproval.id == approval_id))
    ).scalar_one()
    assert stored_call.status == TOOL_CALL_PENDING_APPROVAL
    assert stored_approval.status == APPROVAL_PENDING
