"""Сессия роли офиса: создание шага, состав сессий проекта и промпт роли (D4).

Проверяется, что сессия роли хранит роль, задачу и шаг, в список сессий проекта она
не попадает, а ход сессии роли получает системный промпт роли (D1, D4).
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from app.agent.adapters import Done, ModelRequest, TextBlock, TextDelta
from app.agent.models import (
    SESSION_KIND_MAIN,
    SESSION_KIND_ROLE,
    TURN_SUCCEEDED,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import execute_turn
from app.agent.sessions import create_role_session, create_session, list_sessions
from app.agent.turns import send_message
from app.core.config import Settings
from app.office.models import Task, TaskStep
from app.office.roles import ROLE_ANALYST
from app.tools.contracts import ExecResult, SandboxProcess, SandboxSpec
from app.tools.wiring import turn_wiring
from app.worker.handlers import run_turn_handler
from app.worker.models import Job
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import ModelSpec, RecordingFactory, ScriptedAdapter, prepare_turn

FIRST_URL = "https://first.example.com/v1"
TASK_TITLE = "Задача офиса"


class FakeDriver:
    """Драйвер песочницы подменён: контейнер не создаётся, ход без песочницы (D5)."""

    async def start(self, spec: SandboxSpec) -> str:
        raise AssertionError("Песочница хода роли не нужна")

    async def exec(
        self,
        container_name: str,
        command: str,
        *,
        timeout_seconds: float,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        raise AssertionError("Песочница хода роли не нужна")

    async def spawn(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        raise AssertionError("Песочница хода роли не нужна")

    async def stop(self, container_name: str) -> None:
        return None

    async def is_running(self, container_name: str) -> bool:
        return False


def _system_text(request: ModelRequest) -> str:
    """Системные сообщения запроса к модели: текст без служебных блоков."""

    parts: list[str] = []
    for message in request.messages:
        if message.role != "system":
            continue
        for block in message.content:
            if isinstance(block, TextBlock):
                parts.append(block.text)
    return "\n".join(parts)


async def _role_session_with_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[AgentSession, AgentTurn]:
    """Задача, шаг, сессия роли и ход в ней: цепочка моделей уже назначена (D4)."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description="Описание задачи",
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(
        task_id=task.id,
        seq=1,
        role_key=ROLE_ANALYST,
    )
    db_session.add(step)
    await db_session.flush()
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    sent = await send_message(db_session, agent_session=role_session, content="Разбери требования")
    await db_session.commit()
    return role_session, sent.turn


async def test_role_session_stores_role_task_and_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Сессия роли: вид, роль, задача и шаг (D4)."""

    _main_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description="Описание задачи",
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key=ROLE_ANALYST)
    db_session.add(step)
    await db_session.flush()
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    await db_session.commit()

    assert role_session.kind == SESSION_KIND_ROLE
    assert role_session.role_key == ROLE_ANALYST
    assert role_session.task_id == task.id
    assert role_session.step_id == step.id


async def test_role_sessions_are_not_in_project_session_list(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Список сессий проекта содержит только основные сессии (D4)."""

    main_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description="Описание задачи",
    )
    db_session.add(task)
    await db_session.flush()
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_ANALYST,
        task_id=task.id,
    )
    await db_session.commit()

    sessions = await list_sessions(db_session, workspace_id=workspace_id, project_id=project_id)

    assert [item.id for item in sessions] == [main_session.id]
    assert all(item.kind == SESSION_KIND_MAIN for item in sessions)
    assert role_session.id not in {item.id for item in sessions}


async def test_role_prompt_reaches_model_request(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Ход сессии роли получает системный промпт роли и контекст задачи (D4)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    _role_session, turn = await _role_session_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    adapter = ScriptedAdapter([TextDelta("Готово"), Done("stop")])

    async with turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    ) as wiring:
        assert wiring is not None
        assert wiring.system_prompt is not None
        result = await execute_turn(
            turn_id=turn.id,
            job_id=turn.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
            system_prompt=wiring.system_prompt,
        )

    assert result == TURN_SUCCEEDED
    assert adapter.requests
    system_text = _system_text(adapter.requests[0])
    assert "Ты — Планировщик" in system_text
    assert TASK_TITLE in system_text


async def test_worker_handler_passes_role_system_prompt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Воркер передаёт промпт роли в ход: сборка хода решает промпт (D1, D4)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    assert setup.turn_id
    _role_session, turn = await _role_session_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    captured: dict[str, Any] = {}

    async def _fake_execute_turn(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "succeeded"

    monkeypatch.setattr("app.worker.handlers.execute_turn", _fake_execute_turn)
    job = Job(id=turn.job_id, payload={"turn_id": str(turn.id)}, attempts=1)

    await run_turn_handler(db_session, job)

    assert "Ты — Планировщик" in str(captured.get("system_prompt"))
