"""Ход шага без задачи в очереди: создаётся в `queued` и исполняется исполнителем (D8)."""

from __future__ import annotations

import uuid

from app.agent.adapters import Done, TextDelta, Usage
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER,
    TURN_QUEUED,
    TURN_SUCCEEDED,
)
from app.agent.runtime import execute_turn
from app.agent.sessions import create_session
from app.agent.turns import create_step_turn
from app.worker.models import Job
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    ModelSpec,
    RecordingFactory,
    ScriptedAdapter,
    read_messages,
    read_turn,
    seed_model_chain,
)

BASE_URL = "https://step.example.com/v1"
STEP_CONTENT = "Задание попытки ноды"


async def test_step_turn_has_no_queue_job_and_runs_by_passed_executor(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход шага создаётся в `queued` без задачи очереди и исполняется переданным исполнителем."""

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url=BASE_URL)],
    )
    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    session_id = agent_session.id
    jobs_before = (await db_session.execute(select(func.count()).select_from(Job))).scalar_one()

    turn = await create_step_turn(db_session, agent_session=agent_session, content=STEP_CONTENT)
    await db_session.commit()

    assert turn.status == TURN_QUEUED
    assert turn.job_id is None
    jobs_after = (await db_session.execute(select(func.count()).select_from(Job))).scalar_one()
    assert jobs_after == jobs_before

    adapter = ScriptedAdapter([TextDelta("Готово"), Usage(10, 5, 0), Done("stop")])
    result = await execute_turn(turn_id=turn.id, factory=RecordingFactory({BASE_URL: adapter}))

    assert result == TURN_SUCCEEDED
    stored = await read_turn(db_session, turn.id)
    assert stored.status == TURN_SUCCEEDED
    messages = await read_messages(db_session, session_id)
    assert [(message.role, message.content) for message in messages] == [
        (MESSAGE_ROLE_USER, STEP_CONTENT),
        (MESSAGE_ROLE_ASSISTANT, "Готово"),
    ]
