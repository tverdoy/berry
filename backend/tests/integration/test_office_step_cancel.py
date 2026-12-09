"""Отмена шага задачи: запрос отмены хода, ожидающие вопросы и подтверждения (D3, D5).

Проверяется связка отмены задачи с ходом шага: ход получает запрос отмены, ожидающие
вопросы и подтверждения переходят в `cancelled`, шаг — в `cancelled`, а песочница хода
останавливается, когда отменённый ход завершает воркер (D3, D5).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.agent.assignments import replace_chain
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_CANCELLED,
    TURN_QUEUED,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.agent.providers import create_model, create_provider
from app.agent.runtime import execute_turn
from app.agent.sessions import create_role_session
from app.agent.turns import create_step_turn, mark_running
from app.core.config import Settings
from app.office.contracts import (
    APPROVAL_CANCELLED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    QUESTION_CANCELLED,
    QUESTION_PENDING,
    STEP_CANCELLED,
    STEP_SOURCE_HUMAN,
    TASK_CANCELLED,
)
from app.office.events import (
    TASK_CANCELLED as EVENT_TASK_CANCELLED,
)
from app.office.events import (
    TASK_STEP_FINISHED as EVENT_TASK_STEP_FINISHED,
)
from app.office.models import Approval, Question, Task, TaskStep
from app.office.roles import ROLE_TEAM_LEAD
from app.office.steps import create_step
from app.office.tasks import cancel_task, create_task
from app.tools.contracts import (
    SANDBOX_STOPPED,
    ExecResult,
    SandboxProcess,
    SandboxSpec,
    ToolRunContext,
)
from app.tools.events import SANDBOX_RUN_STOPPED
from app.tools.models import SandboxRun
from app.tools.wiring import REASON_TURN_FINISHED, turn_wiring
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import TEST_API_KEY, Fail, RecordingFactory, ScriptedAdapter
from tests.helpers import read_events

TITLE = "Собрать отчёт по продажам"
ROLE_URL = "https://role.example.com/v1"
QUESTION_TEXT = "Нужен выбор?"


class FakeDriver:
    """Драйвер песочницы подменён: контейнер не создаётся, остановка фиксируется."""

    def __init__(self) -> None:
        self.started: list[SandboxSpec] = []
        self.stopped: list[str] = []
        self.containers: list[str] = []

    async def start(self, spec: SandboxSpec) -> str:
        self.started.append(spec)
        name = f"berry-sandbox-{spec.run_id}"
        self.containers.append(name)
        return name

    async def exec(
        self,
        container_name: str,
        command: str,
        *,
        timeout_seconds: float,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        return ExecResult(exit_code=0, stdout="", duration_ms=1)

    async def spawn(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        return SandboxProcess(
            container_name=container_name,
            command=command,
            started_at=datetime.now(UTC),
            pid=1,
        )

    async def stop(self, container_name: str) -> None:
        self.stopped.append(container_name)
        if container_name in self.containers:
            self.containers.remove(container_name)

    async def is_running(self, container_name: str) -> bool:
        return container_name in self.containers


async def _session_and_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn]:
    """Сессия и ход: вопросы и подтверждения ссылаются на них (D5, D6)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия шага",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    return agent_session, turn


async def _role_chain(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Модель назначения роли: без неё ход шага не создаётся (D4)."""

    provider = await create_provider(
        db_session,
        workspace_id=workspace_id,
        name="Role",
        provider_type="openai_compatible",
        base_url=ROLE_URL,
        api_key=TEST_API_KEY,
    )
    model = await create_model(
        db_session,
        provider=provider,
        model_id="role-model",
        display_name="role-model",
        context_window=100_000,
        max_output_tokens=4096,
        supports_streaming=True,
        supports_tools=True,
    )
    await replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[model.id],
        role_key=ROLE_TEAM_LEAD,
    )


async def test_cancel_task_requests_turn_cancel_and_cancels_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена задачи: ход получает запрос отмены, шаг, вопрос и подтверждение — `cancelled`."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    agent_session, turn = await _session_and_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    step.session_id = agent_session.id
    step.turn_id = turn.id
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=agent_session.id,
        turn_id=turn.id,
        question=QUESTION_TEXT,
        status=QUESTION_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(question)
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(approval)
    await db_session.flush()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    await db_session.refresh(turn)
    # Идущий ход помечается флагом: его останавливает воркер, увидевший запрос отмены.
    assert turn.cancel_requested is True
    assert turn.status == TURN_RUNNING
    await db_session.refresh(step)
    assert step.status == STEP_CANCELLED
    await db_session.refresh(question)
    assert question.status == QUESTION_CANCELLED
    await db_session.refresh(approval)
    assert approval.status == APPROVAL_CANCELLED
    assert task.status == TASK_CANCELLED

    finished = await read_events(db_session, event_type=EVENT_TASK_STEP_FINISHED)
    assert len(finished) == 1
    assert finished[0].payload["status"] == STEP_CANCELLED
    assert len(await read_events(db_session, event_type=EVENT_TASK_CANCELLED)) == 1


async def test_cancel_task_cancels_step_without_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена шага без хода: шаг — `cancelled`, ход не создаётся (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_TEAM_LEAD,
        source=STEP_SOURCE_HUMAN,
    )
    assert step.turn_id is None

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    await db_session.refresh(step)
    assert step.status == STEP_CANCELLED
    assert task.status == TASK_CANCELLED
    turns = list((await db_session.execute(select(AgentTurn))).scalars().all())
    assert turns == []


async def _start_test_step_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    step: TaskStep,
) -> tuple[AgentSession, AgentTurn]:
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        role_key=step.role_key,
        task_id=task.id,
        step_id=step.id,
        title=f"{step.role_key}: {task.title}",
    )
    turn = await create_step_turn(
        db_session,
        agent_session=role_session,
        content=task.title,
    )
    step.session_id = role_session.id
    step.turn_id = turn.id
    await db_session.flush()
    return role_session, turn


async def test_cancel_task_cancels_queued_turn_before_it_starts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход в очереди отменяется сразу и не запускается (D3)."""

    await _role_chain(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    _agent_session, turn = await _start_test_step_turn(
        db_session, workspace_id=workspace_id, task=task, step=step
    )
    assert turn.status == TURN_QUEUED
    await db_session.commit()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    await db_session.refresh(turn)
    assert turn.status == TURN_CANCELLED
    assert turn.started_at is None
    await db_session.refresh(step)
    assert step.status == STEP_CANCELLED


async def test_cancelled_turn_stops_sandbox(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница хода останавливается, когда отменённый ход завершает воркер (D3, D5)."""

    await _role_chain(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    agent_session, turn = await _start_test_step_turn(
        db_session, workspace_id=workspace_id, task=task, step=step
    )
    turn_id = turn.id
    await db_session.commit()

    driver = FakeDriver()
    settings = Settings(sandbox_root=str(tmp_path / "sandbox"))
    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        settings=settings,
    ) as wiring:
        assert wiring is not None
        sandbox = wiring.services.sandbox
        assert sandbox is not None
        info = await sandbox.ensure(
            ToolRunContext(
                workspace_id=workspace_id,
                project_id=project_id,
                session_id=agent_session.id,
                turn_id=turn.id,
                tool_call_id=uuid.uuid4(),
                services=wiring.services,
            )
        )
        # Ход пошёл: с этого момента шаг ждёт, пока ход исполняется.
        await mark_running(db_session, turn=turn)
        await db_session.commit()

        await cancel_task(db_session, workspace_id=workspace_id, task=task)
        await db_session.commit()

        result = await execute_turn(
            turn_id=turn_id,
            job_id=turn.job_id,
            factory=RecordingFactory(
                {
                    ROLE_URL: ScriptedAdapter(
                        [Fail(AssertionError("отменённый ход не вызывает модель"))]
                    )
                }
            ),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
            system_prompt=wiring.system_prompt,
        )

    assert result == TURN_CANCELLED
    db_session.expire_all()
    runs = list(
        (await db_session.execute(select(SandboxRun).where(SandboxRun.turn_id == turn_id)))
        .scalars()
        .all()
    )
    assert len(runs) == 1
    assert runs[0].status == SANDBOX_STOPPED
    assert runs[0].reason == REASON_TURN_FINISHED
    assert runs[0].finished_at is not None
    assert driver.stopped == [info.container_name]
    assert driver.containers == []
    assert len(await read_events(db_session, event_type=SANDBOX_RUN_STOPPED)) == 1
    await db_session.refresh(step)
    assert step.status == STEP_CANCELLED
