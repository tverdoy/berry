"""Тулзы офиса: создание задачи, комментарий и handoff через настоящий исполнитель (D7).

Вызовы идут через `TurnToolExecutor`, поэтому проверяется и результат для модели, и запись
вызова: доменный код ошибки офиса сохраняется в `agent_tool_calls.error_code`.
"""

from __future__ import annotations

import json
import uuid

import pytest
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_role_session
from app.core.config import get_settings
from app.office.contracts import (
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_TASK_BUSY,
    STEP_QUEUED,
    STEP_SUCCEEDED,
    TASK_BLOCKED,
    TASK_IN_PROGRESS,
    TASK_NEW,
)
from app.office.models import Task, TaskComment, TaskStep
from app.office.roles import ROLE_ANALYST, ROLE_CEO, ROLE_TEAM_LEAD
from app.office.steps import create_step
from app.office.tasks import create_task
from app.office.tools.open_surface import OpenSurfaceTool
from app.office.tools.tasks import HandoffTool, TaskCommentTool, TaskCreateTool
from app.tools.contracts import (
    TOOL_CALL_FAILED,
    TOOL_CALL_SUCCEEDED,
    TOOL_MODE_ALLOWED,
    ToolBinding,
    ToolCallRequest,
    ToolOutcome,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.models import AgentToolCall
from app.tools.registry import TurnToolRegistry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, TurnSetup, prepare_turn, seed_model_chain

BASE_URL = "https://models.example.com/v1"
TITLE = "Задача офиса"
COMMENT = "Комментарий роли"
SUMMARY = "Передача аналитику"


def _registry() -> TurnToolRegistry:
    """Реестр хода из тулзов офиса: все разрешены, песочница не нужна."""

    tools = (TaskCreateTool(), TaskCommentTool(), HandoffTool(), OpenSurfaceTool())
    return TurnToolRegistry(
        {tool.name: ToolBinding(spec=tool.spec, builtin=tool) for tool in tools},
        {tool.name: TOOL_MODE_ALLOWED for tool in tools},
    )


async def _call(
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    name: str,
    arguments: dict[str, object],
) -> ToolOutcome:
    """Вызов тулза через настоящий исполнитель хода."""

    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=session_id,
            turn_id=turn_id,
            registry=_registry(),
        )
    )
    try:
        return await executor.execute(
            ToolCallRequest(
                name=name,
                arguments=arguments,
                iteration=1,
                position=1,
                call_id=f"call_{uuid.uuid4().hex}",
            )
        )
    finally:
        await executor.aclose()


async def _last_record(db_session: AsyncSession, *, turn_id: uuid.UUID) -> AgentToolCall:
    """Последняя запись вызова хода."""

    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall).where(AgentToolCall.turn_id == turn_id).order_by(AgentToolCall.seq)
    )
    records = list(result.scalars().all())
    assert records
    return records[-1]


async def _task(db_session: AsyncSession, *, task_id: str) -> Task:
    """Задача по идентификатору из результата вызова."""

    db_session.expire_all()
    task = await db_session.get(Task, uuid.UUID(task_id))
    assert task is not None
    return task


async def _steps(db_session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskStep]:
    """Шаги задачи по порядку номеров."""

    db_session.expire_all()
    result = await db_session.execute(
        select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.seq)
    )
    return list(result.scalars().all())


async def _main_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> TurnSetup:
    """Основная сессия проекта: без роли, ход в очереди."""

    return await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=BASE_URL)],
        content="Создай задачу",
    )


async def _step_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    role_key: str = ROLE_TEAM_LEAD,
) -> tuple[Task, TaskStep, TurnSetup]:
    """Задача, шаг роли и ход в сессии роли."""

    # Цепочка моделей нужна handoff: следующий шаг сразу получает сессию роли и ход (D4).
    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=BASE_URL)]
    )
    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=role_key)
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=role_key,
        task_id=task.id,
        step_id=step.id,
    )
    # Ход создаётся напрямую: тулзам офиса модель не нужна, а цепочка моделей проекта
    # в этом тесте не назначается.
    turn = AgentTurn(session_id=role_session.id, status=TURN_QUEUED, attempts=[])
    db_session.add(turn)
    await db_session.commit()
    setup = TurnSetup(
        session_id=role_session.id,
        turn_id=turn.id,
        job_id=uuid.uuid4(),
        model_ids=[],
    )
    return task, step, setup


async def test_assistant_creates_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ассистент создаёт задачу проекта: статус `new`, шагов нет (D7)."""

    setup = await _main_turn(db_session, workspace_id=workspace_id, project_id=project_id)

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="task_create",
        arguments={"title": TITLE, "description": "Описание"},
    )

    assert outcome.status == TOOL_CALL_SUCCEEDED
    task_id = json.loads(outcome.content)["task_id"]
    task = await _task(db_session, task_id=task_id)
    assert task.title == TITLE
    assert task.status == TASK_NEW
    assert task.created_by is None
    assert await _steps(db_session, task_id=task.id) == []
    record = await _last_record(db_session, turn_id=setup.turn_id)
    assert record.name == "task_create"
    assert record.status == TOOL_CALL_SUCCEEDED


async def test_handoff_from_main_session_creates_first_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff из основной сессии: отправитель `ceo`, создаётся первый шаг (D7)."""

    setup = await _main_turn(db_session, workspace_id=workspace_id, project_id=project_id)
    created = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="task_create",
        arguments={"title": TITLE},
    )
    task_id = json.loads(created.content)["task_id"]

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments={
            "to_role": ROLE_TEAM_LEAD,
            "summary": SUMMARY,
            "task_id": task_id,
            "payload": {"goal": "Цель задачи"},
        },
    )

    assert outcome.status == TOOL_CALL_SUCCEEDED
    result = json.loads(outcome.content)
    assert result["from_role"] == ROLE_CEO
    assert result["to_role"] == ROLE_TEAM_LEAD
    assert result["seq"] == 1
    task = await _task(db_session, task_id=task_id)
    assert task.status == TASK_IN_PROGRESS
    assert task.current_role == ROLE_TEAM_LEAD
    steps = await _steps(db_session, task_id=task.id)
    assert len(steps) == 1
    assert steps[0].from_role == ROLE_CEO
    assert steps[0].status == STEP_QUEUED


async def test_handoff_from_main_session_with_active_step_is_busy(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """У задачи уже есть активный шаг: handoff из основной сессии даёт `task_busy`."""

    setup = await _main_turn(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = str(task.id)
    await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD)
    await db_session.commit()

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments={
            "to_role": ROLE_TEAM_LEAD,
            "task_id": task_id,
            "payload": {"goal": "Цель задачи"},
        },
    )

    assert outcome.status == TOOL_CALL_FAILED
    assert outcome.error_code == ERROR_TASK_BUSY
    record = await _last_record(db_session, turn_id=setup.turn_id)
    assert record.status == TOOL_CALL_FAILED
    assert record.error_code == ERROR_TASK_BUSY


async def test_second_handoff_in_step_keeps_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный handoff из закрытого шага: `handoff_already_done` в записи вызова."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = task.id
    _, _step, setup = await _step_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task
    )
    arguments: dict[str, object] = {
        "to_role": ROLE_ANALYST,
        "summary": SUMMARY,
        "payload": {"goal": "Цель части задачи"},
    }

    first = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments=arguments,
    )
    second = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments=arguments,
    )

    assert first.status == TOOL_CALL_SUCCEEDED
    assert second.status == TOOL_CALL_FAILED
    assert second.error_code == ERROR_HANDOFF_ALREADY_DONE
    record = await _last_record(db_session, turn_id=setup.turn_id)
    assert record.status == TOOL_CALL_FAILED
    assert record.error_code == ERROR_HANDOFF_ALREADY_DONE
    steps = await _steps(db_session, task_id=task_id)
    assert len(steps) == 2
    assert steps[0].status == STEP_SUCCEEDED
    assert steps[1].role_key == ROLE_ANALYST


async def test_invalid_handoff_payload_keeps_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Payload не проходит контракт получателя: `invalid_handoff_payload`, шаг не создан."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = task.id
    _, _, setup = await _step_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task
    )

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments={"to_role": ROLE_ANALYST, "payload": {"goal": 1}},
    )

    assert outcome.status == TOOL_CALL_FAILED
    assert outcome.error_code == ERROR_INVALID_HANDOFF_PAYLOAD
    record = await _last_record(db_session, turn_id=setup.turn_id)
    assert record.error_code == ERROR_INVALID_HANDOFF_PAYLOAD
    assert len(await _steps(db_session, task_id=task_id)) == 1


async def test_comment_in_step_is_saved(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Комментарий роли в шаге: задача берётся из шага, автор — агент."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = task.id
    _, _, setup = await _step_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task
    )

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="task_comment",
        arguments={"content": COMMENT},
    )

    assert outcome.status == TOOL_CALL_SUCCEEDED
    db_session.expire_all()
    comments = list(
        (await db_session.execute(select(TaskComment).where(TaskComment.task_id == task_id)))
        .scalars()
        .all()
    )
    assert [comment.content for comment in comments] == [COMMENT]
    assert comments[0].author_id is None


async def test_step_limit_blocks_task_and_keeps_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит шагов: `step_limit_reached`, задача остаётся заблокированной (D3)."""

    monkeypatch.setattr(get_settings(), "office_max_steps_per_task", 1)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = task.id
    _, _, setup = await _step_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task
    )

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        name="handoff",
        arguments={"to_role": ROLE_ANALYST, "payload": {"goal": "Цель части задачи"}},
    )

    assert outcome.status == TOOL_CALL_FAILED
    assert outcome.error_code == ERROR_STEP_LIMIT_REACHED
    record = await _last_record(db_session, turn_id=setup.turn_id)
    assert record.error_code == ERROR_STEP_LIMIT_REACHED
    blocked = await _task(db_session, task_id=str(task_id))
    assert blocked.status == TASK_BLOCKED
    assert len(await _steps(db_session, task_id=task_id)) == 1
