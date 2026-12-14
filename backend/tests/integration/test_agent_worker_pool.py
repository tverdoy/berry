"""Пул ходов воркера: ограниченная конкурентность, очередь default без задержек, восстановление."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.adapters import BaseAdapter, Done, TextDelta
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    STREAM_DELTA,
    STREAM_TURN_STARTED,
    TURN_FAILED,
    TURN_QUEUED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    AgentTurn,
)
from app.agent.stream import append_event
from app.agent.turns import mark_running
from app.core.config import get_settings
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.models import STATUS_DEAD_LETTER, STATUS_DONE, Job
from app.worker.queue import (
    AGENT_QUEUE,
    agent_loop,
    claim,
    enqueue,
    process_next,
    register_handler,
)
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import (
    ModelSpec,
    ScriptedAdapter,
    prepare_turn,
    prepare_turns,
    read_messages,
    read_turn,
)

POOL_URL = "https://pool.example.com/v1"
PROBE_JOB = "test.pool_probe"


async def _probe_handler(_: AsyncSession, __: Job) -> None:
    """Задача-зонд очереди default: тип уникален, чтобы не менять счётчики метрик других тестов."""


register_handler(PROBE_JOB, _probe_handler)


class GatedFactory:
    """Фабрика адаптеров: каждый вызов ждёт общего разрешения и считает пересечение вызовов."""

    def __init__(self, expected: int) -> None:
        self.gate = asyncio.Event()
        self.expected = expected
        self.started = 0
        self.active = 0
        self.max_active = 0
        self.all_started = asyncio.Event()

    def __call__(
        self,
        provider_type: str,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float,
        **_kwargs: object,
    ) -> BaseAdapter:
        return ScriptedAdapter([TextDelta("ответ"), Done("stop")], on_event=self._on_event)

    async def _on_event(self, index: int) -> None:
        if index == 0:
            self.started += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.started >= self.expected:
                self.all_started.set()
            await self.gate.wait()
        elif index == 1:
            self.active -= 1


async def _wait_turns(db_session: AsyncSession, turn_ids: Sequence[uuid.UUID], status: str) -> None:
    """Ждёт, пока все ходы перейдут в состояние `status`."""

    states: list[str] = []
    for _ in range(200):
        states = [(await read_turn(db_session, turn_id)).status for turn_id in turn_ids]
        if all(state == status for state in states):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"Ходы не перешли в состояние {status}: {states}")


async def test_agent_pool_respects_concurrency_limit(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пул на один ход: второй ход ждёт слот и не запускается параллельно."""

    monkeypatch.setattr(get_settings(), "agent_max_concurrent_turns", 1)
    setups = await prepare_turns(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=POOL_URL)],
        count=2,
    )
    factory = GatedFactory(expected=1)
    monkeypatch.setattr("app.agent.loop.create_adapter", factory)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(agent_loop("agent-worker", stop))
    try:
        await asyncio.wait_for(factory.all_started.wait(), timeout=10)
        await asyncio.sleep(0.5)
        assert factory.started == 1
        assert factory.max_active == 1
        assert (await read_turn(db_session, setups[1].turn_id)).status == TURN_QUEUED

        factory.gate.set()
        await _wait_turns(db_session, [item.turn_id for item in setups], TURN_SUCCEEDED)
    finally:
        factory.gate.set()
        stop.set()
        await asyncio.wait_for(loop_task, timeout=30)

    assert factory.max_active == 1


async def test_agent_pool_runs_turns_concurrently(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пул на два хода: оба хода стартуют, пока ни один не завершился."""

    monkeypatch.setattr(get_settings(), "agent_max_concurrent_turns", 2)
    setups = await prepare_turns(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=POOL_URL)],
        count=2,
    )
    factory = GatedFactory(expected=2)
    monkeypatch.setattr("app.agent.loop.create_adapter", factory)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(agent_loop("agent-worker", stop))
    try:
        await asyncio.wait_for(factory.all_started.wait(), timeout=10)
        assert factory.max_active == 2

        factory.gate.set()
        await _wait_turns(db_session, [item.turn_id for item in setups], TURN_SUCCEEDED)
    finally:
        factory.gate.set()
        stop.set()
        await asyncio.wait_for(loop_task, timeout=30)

    assert factory.max_active == 2


async def test_default_queue_is_not_delayed_by_long_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Долгий вызов модели не задерживает очередь default: у неё свой цикл."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=POOL_URL)],
    )
    factory = GatedFactory(expected=1)
    monkeypatch.setattr("app.agent.loop.create_adapter", factory)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(agent_loop("agent-worker", stop))
    try:
        await asyncio.wait_for(factory.all_started.wait(), timeout=10)

        job = await enqueue(db_session, type=PROBE_JOB)
        job_id = job.id
        await db_session.commit()
        assert await process_next("default-worker") is True
        db_session.expire_all()
        row = await db_session.get(Job, job_id)
        assert row is not None
        assert row.status == STATUS_DONE
        # Ход всё ещё выполняется: очередь default его не ждала.
        assert (await read_turn(db_session, setup.turn_id)).status == TURN_RUNNING

        factory.gate.set()
        await _wait_turns(db_session, [setup.turn_id], TURN_SUCCEEDED)
    finally:
        factory.gate.set()
        stop.set()
        await asyncio.wait_for(loop_task, timeout=30)


async def test_default_loop_does_not_take_agent_jobs(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Последовательный цикл очереди default не забирает ходы агента."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=POOL_URL)],
    )

    assert await process_next("default-worker") is False
    assert (await read_turn(db_session, setup.turn_id)).status == TURN_QUEUED


async def test_agent_job_with_expired_lease_is_reclaimed(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Упавший воркер: задача очереди agent переходит к другому исполнителю, ход — в failed."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=POOL_URL)],
    )

    # Воркер берёт задачу и падает посреди хода: lease остаётся просроченным.
    async with session_factory() as crashed:
        claimed = await claim(crashed, worker_id="crashed-worker", queues=(AGENT_QUEUE,))
        assert claimed is not None
        assert claimed.id == setup.job_id
        await crashed.commit()

    turn = await db_session.get(AgentTurn, setup.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await append_event(
        db_session,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        type=STREAM_TURN_STARTED,
        data={"turn_id": str(setup.turn_id)},
    )
    await append_event(
        db_session,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        type=STREAM_DELTA,
        data={"text": "начало"},
    )
    await db_session.commit()

    await db_session.execute(
        update(Job)
        .where(Job.id == setup.job_id)
        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()

    # Задача agent.run_turn ставится с max_attempts=1 (D3, D11): после протухания lease
    # воркер переводит её в dead_letter и через хук финализирует ход с сохранением текста.
    assert await process_next("healthy-worker", queues=(AGENT_QUEUE,)) is False

    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_FAILED
    assert turn.error_code == "worker_interrupted"
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].role == MESSAGE_ROLE_ASSISTANT
    assert messages[-1].content == "начало"

    db_session.expire_all()
    job = await db_session.get(Job, setup.job_id)
    assert job is not None
    assert job.status == STATUS_DEAD_LETTER
    assert job.attempts == 1
