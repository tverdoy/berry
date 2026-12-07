"""Исполнитель шага: сессия роли, ход шага, контекст из БД и завершение по итогу хода (D3, D4).

Проверяется, что шаг получает сессию роли и ход, история сессии шага содержит только
контекст шага, системный промпт собирает задачу, handoff, артефакты и ответы, ход шага
идёт по назначению роли, а итог хода закрывает шаг и задачу.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.agent.adapters import Done, ModelRequest, TextBlock, TextDelta
from app.agent.assignments import replace_chain
from app.agent.errors import ModelNotConfiguredError
from app.agent.messages import add_message
from app.agent.models import (
    MESSAGE_ROLE_USER,
    SESSION_KIND_ROLE,
    TURN_QUEUED,
    TURN_SUCCEEDED,
    AgentTurn,
)
from app.agent.providers import create_model, create_provider
from app.agent.runtime import execute_turn
from app.agent.sessions import create_session
from app.agent.turns import cancel_turn, complete_turn, fail_turn, mark_running
from app.core.config import Settings
from app.identity.models import User
from app.office.approvals import DECISION_APPROVE, create_approval, decide_approval
from app.office.artifacts import create_artifact
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ARTIFACT_SPEC,
    ERROR_NO_HANDOFF,
    NOTIFICATION_TASK_BLOCKED,
    QUESTION_ANSWERED,
    STEP_CANCELLED,
    STEP_FAILED,
    STEP_QUEUED,
    STEP_SUCCEEDED,
    TASK_BLOCKED,
    TASK_DONE,
)
from app.office.handoff import HANDOFF_SUMMARY_KEY, create_handoff
from app.office.models import Notification, Question, Task, TaskStep
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.roles import ROLE_ANALYST, ROLE_TEAM_LEAD, ROLE_TESTER, get_role
from app.office.runner import finish_step_turn, start_step, turn_system_prompt
from app.office.steps import create_step
from app.office.tasks import change_task_status, create_task
from app.tools.contracts import ExecResult, SandboxProcess, SandboxSpec
from app.tools.wiring import turn_wiring
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import (
    TEST_API_KEY,
    ModelSpec,
    RecordingFactory,
    ScriptedAdapter,
    read_journal,
    read_messages,
    seed_model_chain,
)

WORKSPACE_URL = "https://models.example.com/v1"
ROLE_URL = "https://role.example.com/v1"
TASK_TITLE = "Собрать отчёт"
DESCRIPTION = "За вчера"
HANDOFF_SUMMARY = "Передаю аналитику"
ARTIFACT_TITLE = "Спецификация"
ARTIFACT_CONTENT = "Тело спецификации"
QUESTION_TEXT = "Какой период?"
ANSWER_TEXT = "За вчера"
MAIN_MESSAGE = "Переписка ассистента"


class FakeDriver:
    """Драйвер песочницы подменён: ход роли офиса песочницу не создаёт (D5)."""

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


class _FixedResolver:
    """Резолвер получателей под тест: один участник с любым правом (D10)."""

    def __init__(self, user_id: uuid.UUID) -> None:
        self._user_id = user_id

    async def resolve(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        project_id: uuid.UUID,
        action: str,
    ) -> Sequence[uuid.UUID]:
        return (self._user_id,)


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


async def _fresh(
    db_session: AsyncSession, model: Any, item_id: uuid.UUID, *, expire: bool = True
) -> Any:
    """Запись заново: ход исполняется в своих транзакциях и меняет состояние.

    `expire=False` — не сбрасывать кэш сессии: вторая запись подряд не должна гасить
    первую, уже прочитанную.
    """

    if expire:
        db_session.expire_all()
    return await db_session.get(model, item_id, populate_existing=True)


async def _task(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> Task:
    return await create_task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description=DESCRIPTION,
    )


async def _succeed(db_session: AsyncSession, turn: AgentTurn) -> None:
    """Ход шага завершается успехом: сначала running, затем succeeded."""

    await mark_running(db_session, turn=turn)
    await complete_turn(db_session, turn=turn)


async def test_start_step_creates_role_session_and_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг получает сессию роли, ход и задачу в очереди (D3, D4)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )

    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    await db_session.commit()

    assert step.session_id == run.agent_session.id
    assert step.turn_id == run.turn.id
    assert step.status == STEP_QUEUED
    assert run.agent_session.kind == SESSION_KIND_ROLE
    assert run.agent_session.role_key == ROLE_TEAM_LEAD
    assert run.agent_session.task_id == task.id
    assert run.agent_session.step_id == step.id
    assert run.turn.status == TURN_QUEUED
    assert run.turn.job_id is not None
    messages = await read_messages(db_session, session_id=run.agent_session.id)
    assert len(messages) == 1
    assert "Шаг 1" in messages[0].content
    assert TASK_TITLE not in messages[0].content


async def test_start_step_is_idempotent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный запуск шага с ходом не создаёт вторую сессию и второй ход (D3)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )

    first = await start_step(db_session, workspace_id=workspace_id, step=step)
    second = await start_step(db_session, workspace_id=workspace_id, step=step)
    await db_session.commit()

    assert second.agent_session.id == first.agent_session.id
    assert second.turn.id == first.turn.id
    messages = await read_messages(db_session, session_id=first.agent_session.id)
    assert len(messages) == 1


async def test_step_session_history_has_only_step_context(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """История сессии шага содержит только контекст шага, без переписки других ролей (D4)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    main_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    main_session_id = main_session.id
    await add_message(
        db_session, agent_session=main_session, role=MESSAGE_ROLE_USER, content=MAIN_MESSAGE
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )

    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    step_session_id = run.agent_session.id
    await db_session.commit()

    messages = await read_messages(db_session, session_id=step_session_id)
    assert len(messages) == 1
    assert MAIN_MESSAGE not in messages[0].content
    assert len(await read_messages(db_session, session_id=main_session_id)) == 1


async def test_step_prompt_carries_handoff_artifacts_and_answers(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Системный промпт хода: задача, входной handoff, артефакты и ответы на вопросы (D4)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_ANALYST,
        from_role=ROLE_TEAM_LEAD,
        input_payload={"goal": "Собрать данные", HANDOFF_SUMMARY_KEY: HANDOFF_SUMMARY},
    )
    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=ARTIFACT_TITLE,
        content=ARTIFACT_CONTENT,
    )
    moment = datetime.now(UTC)
    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            step_id=step.id,
            session_id=run.agent_session.id,
            turn_id=run.turn.id,
            question=QUESTION_TEXT,
            status=QUESTION_ANSWERED,
            answer=ANSWER_TEXT,
            asked_at=moment,
            expires_at=moment + timedelta(hours=1),
            answered_at=moment,
        )
    )
    await db_session.commit()

    prompt = await turn_system_prompt(db_session, agent_session=run.agent_session)

    assert prompt is not None
    assert TASK_TITLE in prompt
    assert DESCRIPTION in prompt
    assert HANDOFF_SUMMARY in prompt
    assert "Собрать данные" in prompt
    assert ARTIFACT_TITLE in prompt
    assert ARTIFACT_CONTENT in prompt
    assert QUESTION_TEXT in prompt
    assert ANSWER_TEXT in prompt


async def test_step_turn_runs_on_role_assignment_and_fails_without_handoff(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Ход шага идёт по назначению роли; без handoff шаг отказывает с `no_handoff` (D3, D8)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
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
    )
    await replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[model.id],
        role_key=ROLE_TEAM_LEAD,
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    task_id, step_id, turn_id = task.id, step.id, run.turn.id
    await db_session.commit()

    adapter = ScriptedAdapter([TextDelta("Готово"), Done("stop")])
    async with turn_wiring(
        turn_id=run.turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    ) as wiring:
        assert wiring is not None
        result = await execute_turn(
            turn_id=run.turn.id,
            job_id=run.turn.job_id,
            factory=RecordingFactory({ROLE_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
            system_prompt=wiring.system_prompt,
        )

    assert result == TURN_SUCCEEDED
    assert adapter.requests
    role = get_role(ROLE_TEAM_LEAD)
    assert role is not None
    system_text = _system_text(adapter.requests[0])
    assert role.name in system_text
    assert TASK_TITLE in system_text

    finished = await finish_step_turn(
        db_session,
        workspace_id=workspace_id,
        step=await _fresh(db_session, TaskStep, step_id),
        turn=await _fresh(db_session, AgentTurn, turn_id, expire=False),
    )

    assert finished.status == STEP_FAILED
    assert finished.error_code == ERROR_NO_HANDOFF
    assert (await _fresh(db_session, Task, task_id)).status == TASK_BLOCKED


async def test_step_with_handoff_succeeds_and_next_step_gets_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг с handoff закрыт успехом, а следующий шаг получает сессию роли и ход (D3, D4)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    run = await start_step(db_session, workspace_id=workspace_id, step=step)

    handoff = await create_handoff(
        db_session,
        workspace_id=workspace_id,
        task=task,
        from_role=ROLE_TEAM_LEAD,
        to_role=ROLE_ANALYST,
        payload={"goal": "Собрать данные"},
        summary=HANDOFF_SUMMARY,
        from_step=step,
    )
    next_run = await start_step(db_session, workspace_id=workspace_id, step=handoff.step)
    await _succeed(db_session, run.turn)

    finished = await finish_step_turn(
        db_session, workspace_id=workspace_id, step=step, turn=run.turn
    )
    await db_session.commit()

    assert finished.status == STEP_SUCCEEDED
    assert finished.error_code is None
    assert handoff.step.status == STEP_QUEUED
    assert handoff.step.session_id == next_run.agent_session.id
    assert handoff.step.turn_id == next_run.turn.id
    finished_events = await read_journal(db_session, event_type="task.step_finished")
    assert len(finished_events) == 1


async def test_step_with_accepted_acceptance_succeeds_and_task_is_done(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Принятая приёмка: шаг `succeeded`, задача остаётся `done` (D3, D6)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TESTER)
    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        session_id=run.agent_session.id,
        turn_id=run.turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        summary="Готово",
    )
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=user.id,
    )
    await change_task_status(db_session, workspace_id=workspace_id, task=task, new_status=TASK_DONE)
    await _succeed(db_session, run.turn)

    finished = await finish_step_turn(
        db_session, workspace_id=workspace_id, step=step, turn=run.turn
    )
    await db_session.commit()

    assert finished.status == STEP_SUCCEEDED
    assert finished.error_code is None
    assert (await _fresh(db_session, Task, task.id)).status == TASK_DONE


async def test_step_without_handoff_blocks_task_and_notifies(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешный ход без handoff и приёмки: шаг `no_handoff`, задача `blocked` с уведомлением."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    user_id = user.id
    previous = get_recipient_resolver()
    set_recipient_resolver(_FixedResolver(user_id))
    try:
        task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
        task_id = task.id
        step = await create_step(
            db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
        )
        run = await start_step(db_session, workspace_id=workspace_id, step=step)
        await _succeed(db_session, run.turn)

        finished = await finish_step_turn(
            db_session, workspace_id=workspace_id, step=step, turn=run.turn
        )
        await db_session.commit()
    finally:
        set_recipient_resolver(previous)

    assert finished.status == STEP_FAILED
    assert finished.error_code == ERROR_NO_HANDOFF
    assert (await _fresh(db_session, Task, task_id)).status == TASK_BLOCKED
    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task_id)))
        .scalars()
        .all()
    )
    assert [item.kind for item in notifications] == [NOTIFICATION_TASK_BLOCKED]
    assert notifications[0].user_id == user_id


async def test_failed_turn_fails_step_with_turn_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отказ хода: шаг `failed` с кодом причины хода, задача `blocked` (D3)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    await mark_running(db_session, turn=run.turn)
    await fail_turn(db_session, turn=run.turn, error_code="provider_timeout")

    finished = await finish_step_turn(
        db_session, workspace_id=workspace_id, step=step, turn=run.turn
    )
    await db_session.commit()

    assert finished.status == STEP_FAILED
    assert finished.error_code == "provider_timeout"
    assert (await _fresh(db_session, Task, task.id)).status == TASK_BLOCKED


async def test_cancelled_turn_cancels_step_and_blocks_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отменённый ход: шаг `cancelled`, задача без активного шага — `blocked` (D3)."""

    await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    run = await start_step(db_session, workspace_id=workspace_id, step=step)
    await mark_running(db_session, turn=run.turn)
    await cancel_turn(db_session, turn=run.turn)

    finished = await finish_step_turn(
        db_session, workspace_id=workspace_id, step=step, turn=run.turn
    )
    await db_session.commit()

    assert finished.status == STEP_CANCELLED
    assert (await _fresh(db_session, Task, task.id)).status == TASK_BLOCKED


async def test_start_step_without_model_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Без назначенной модели шаг не запускается: ход не создаётся (D8)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )

    with pytest.raises(ModelNotConfiguredError):
        await start_step(db_session, workspace_id=workspace_id, step=step)

    assert step.turn_id is None
    await db_session.rollback()
