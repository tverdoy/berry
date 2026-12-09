"""Интеграционные тесты Agent Runtime v2 (Tasks 6.2–6.6).

Покрывает:
- многократную mid-turn компактизацию с rolling summary и SQL `WHERE seq > boundary`;
- батчинг дельт, отсутствие сдвига `saved_length` и точную пошаговую `Decimal`-стоимость;
- параллельное исполнение смежных `read_only=True` + `allowed` тулзов;
- мгновенную отмену через `LISTEN turn_cancel` и восстановление после `SIGKILL` (expired lease);
- самовосстановление на невалидном JSON аргументов (`invalid_json_arguments`);
- двухфазный durable suspend/resume многотулзового батча с `refs/berry/wip/<turn_id>`,
  двойной приостановкой, отклонением, перезапуском воркера и очисткой WIP (и fallback без git);
- изоляцию саб-агента по `child_turn_id`, наследование роли/цепочки, агрегацию расхода в
  родителе и отказ `subagent_approval_not_supported` на `approval_required` тулзе.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.agent.adapters import Done, TextDelta, ToolCall, Usage
from app.agent.assignments import replace_chain
from app.agent.errors import TurnActiveError
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    STREAM_TURN_COMPLETED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import execute_turn, recover_expired_turns
from app.agent.sessions import create_session
from app.agent.turns import RESUME_TURN_JOB, request_cancel, send_message
from app.core.config import Settings
from app.core.db import session_scope
from app.office.approvals import DECISION_APPROVE, DECISION_DENY, decide_approval
from app.office.models import Approval
from app.office.roles import ROLE_DEVELOPER
from app.tools.contracts import (
    APPROVAL_CANCELLED,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_QUEUED,
    TOOL_CALL_SUCCEEDED,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolResult,
    ToolRunContext,
    ToolSpec,
    TurnToolScope,
)
from app.tools.executor import (
    ERROR_INVALID_JSON_ARGUMENTS,
    ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
    TurnToolExecutor,
)
from app.tools.models import AgentToolCall, ProjectToolPolicy
from app.tools.registry import build_registry
from app.tools.sandbox.git import HostGitService, wip_ref_name, wip_tarball_path
from app.tools.wiring import turn_wiring
from app.worker.models import Job
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import (
    ModelSpec,
    Pause,
    RecordingFactory,
    ScriptedAdapter,
    prepare_turn,
    read_messages,
    read_stream_events,
    read_turn,
)
from tests.integration.test_tools_wiring import (
    FakeDriver,
    _add_repository,
    _make_remote,
    _owner_id,
    _prepare_role_turn,
)

FIRST_URL = "https://first.example.com/v1"
SECOND_URL = "https://second.example.com/v1"


class _SlowReadTool:
    """Read-only тулз с паузой для доказательства параллельного исполнения в `TaskGroup`."""

    def __init__(self, name: str, delay: float, events: list[tuple[str, str, float]]) -> None:
        self.name = name
        self._delay = delay
        self._events = events
        self.spec = ToolSpec(
            name=name,
            description="Медленное чтение",
            parameters={"type": "object", "properties": {"id": {"type": "string"}}},
            default_mode=TOOL_MODE_ALLOWED,
            read_only=True,
        )

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        _ = ctx
        label = str(arguments.get("id") or self.name)
        self._events.append((label, "start", time.monotonic()))
        await asyncio.sleep(self._delay)
        self._events.append((label, "end", time.monotonic()))
        return ToolResult(content=f"ok:{label}")


async def test_mid_turn_compaction_triggers_between_tool_iterations(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Компактизация срабатывает МЕЖДУ итерациями цикла тулзов, а не только перед 1-м шагом."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=FIRST_URL, context_window=350, max_output_tokens=64, supports_tools=True
            )
        ],
        content="Начинай",
    )

    class _VerboseTool:
        name = "verbose_read"
        spec = ToolSpec(
            name="verbose_read",
            description="Большой вывод",
            parameters={"type": "object"},
            default_mode=TOOL_MODE_ALLOWED,
            read_only=True,
        )

        async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
            _ = arguments, ctx
            return ToolResult(content="данные " * 80)

    tool = _VerboseTool()
    registry = await build_registry(
        db_session,
        project_id=project_id,
        builtins={tool.name: tool},
        specs=(tool.spec,),
    )
    await db_session.commit()

    def _exec_factory(scope: TurnToolScope) -> TurnToolExecutor:
        return TurnToolExecutor(scope=scope)

    # 3 итерации с тулзами накапливают > 350 токенов -> сработает mid-turn компактизация.
    adapter = ScriptedAdapter(
        [
            TextDelta("Шаг 1"),
            ToolCall(id="c1", name="verbose_read", arguments={}),
            Usage(60, 10, 0),
            Done("tool_calls"),
        ],
        [
            TextDelta("Шаг 2"),
            ToolCall(id="c2", name="verbose_read", arguments={}),
            Usage(150, 10, 0),
            Done("tool_calls"),
        ],
        [
            TextDelta("Шаг 3"),
            ToolCall(id="c3", name="verbose_read", arguments={}),
            Usage(300, 10, 0),
            Done("tool_calls"),
        ],
        # Вызов LLM-компактизации (Слой 2) перед 4-м шагом!
        [TextDelta("Сводка шагов 1-2"), Usage(100, 20, 0), Done("stop")],
        [TextDelta("Финал после сжатия"), Usage(80, 15, 0), Done("stop")],
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=registry,
        executor_factory=_exec_factory,
    )

    assert result == TURN_SUCCEEDED
    messages = await read_messages(db_session, setup.session_id)
    summaries = [m for m in messages if m.role == MESSAGE_ROLE_SUMMARY]
    assert len(summaries) >= 1
    assert summaries[-1].content == "Сводка шагов 1-2"


async def test_parallel_read_only_tools_and_whitespace_saved_length_and_step_decimal_cost(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Параллельные read-only тулзы, фикс `saved_length` и пошаговый Decimal-расход."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=FIRST_URL,
                model_id="expensive",
                input_price=Decimal("10"),
                output_price=Decimal("30"),
                supports_tools=True,
            ),
            ModelSpec(
                base_url=SECOND_URL,
                model_id="cheap",
                input_price=Decimal("1"),
                output_price=Decimal("2"),
                supports_tools=True,
            ),
        ],
    )
    trace: list[tuple[str, str, float]] = []
    read_a = _SlowReadTool("read_a", delay=0.2, events=trace)
    read_b = _SlowReadTool("read_b", delay=0.2, events=trace)
    registry = await build_registry(
        db_session,
        project_id=project_id,
        builtins={read_a.name: read_a, read_b.name: read_b},
        specs=(read_a.spec, read_b.spec),
    )
    await db_session.commit()

    # Шаг 1 отвечает expensive (с пробельным текстом -> раньше ломал saved_length!),
    # шаг 2: expensive недоступна -> fallback на cheap!
    from app.agent.errors import ProviderError, ProviderErrorCode

    from tests.agent_helpers import Fail

    first_adapter = ScriptedAdapter(
        [
            TextDelta("   "),
            ToolCall(id="p1", name="read_a", arguments={"id": "A"}),
            ToolCall(id="p2", name="read_b", arguments={"id": "B"}),
            Usage(1000, 100, 0),
            Done("tool_calls"),
        ],
        [Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))],
    )
    second_adapter = ScriptedAdapter([TextDelta("Точный ответ"), Usage(2000, 500, 0), Done("stop")])

    t0 = time.monotonic()
    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: first_adapter, SECOND_URL: second_adapter}),
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )
    elapsed = time.monotonic() - t0

    assert result == TURN_SUCCEEDED
    # Обе задачи по 0.2с стартовали до завершения первой (реальное перекрытие в TaskGroup).
    starts = {name: ts for name, kind, ts in trace if kind == "start"}
    ends = {name: ts for name, kind, ts in trace if kind == "end"}
    assert starts["B"] < ends["A"]
    assert starts["A"] < ends["B"]
    assert elapsed < 1.5

    # Пробельный шаг 1 не повредил финальный текст шага 2 (`saved_length` без сдвига!).
    messages = await read_messages(db_session, setup.session_id)
    assistant_msgs = [m for m in messages if m.role == MESSAGE_ROLE_ASSISTANT]
    assert assistant_msgs[-1].content == "Точный ответ"

    # Пошаговая точная стоимость:
    # expensive: (1000*10 + 100*30)/1e6 = 0.013000 USD
    # cheap:     (2000*1 + 500*2)/1e6   = 0.003000 USD
    # итого: 0.016000 USD (если бы пересчитывали по последней модели, было бы 0.004200!).
    events = await read_stream_events(db_session, setup.session_id)
    completed = next(e for e in events if e.type == STREAM_TURN_COMPLETED)
    assert completed.data["cost"] == "0.016000"
    assert completed.data["currency"] == "USD"


async def test_malformed_json_tool_arguments_self_recovers(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Битый JSON аргументов -> `invalid_json_arguments`, модель сама исправляет вызов."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    tool = _SlowReadTool("read_a", delay=0.0, events=[])
    registry = await build_registry(
        db_session, project_id=project_id, builtins={tool.name: tool}, specs=(tool.spec,)
    )
    await db_session.commit()

    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="bad_1",
                name="read_a",
                arguments={},
                raw_arguments='{"id": "broken',
                arguments_error="Unterminated string",
            ),
            Done("tool_calls"),
        ],
        [
            ToolCall(id="good_2", name="read_a", arguments={"id": "fixed"}),
            Done("tool_calls"),
        ],
        [TextDelta("Исправлено"), Done("stop")],
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    db_session.expire_all()
    calls = list(
        (
            await db_session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.turn_id == setup.turn_id)
                .order_by(AgentToolCall.seq)
            )
        )
        .scalars()
        .all()
    )
    assert [(c.provider_call_id, c.status, c.error_code) for c in calls] == [
        ("bad_1", TOOL_CALL_FAILED, ERROR_INVALID_JSON_ARGUMENTS),
        ("good_2", TOOL_CALL_SUCCEEDED, None),
    ]


async def test_instant_cancel_via_pg_notify_and_sigkill_expired_lease_recovery(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена через `LISTEN turn_cancel` прерывает 5-секундный поток мгновенно, а истёкший lease
    не-воркфлоу сессии корректно восстанавливается `recover_expired_turns()`."""

    # 1. Мгновенная отмена через `LISTEN turn_cancel`.
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([TextDelta("начало"), Pause(5.0), TextDelta("хвост"), Done("stop")])
    started = time.monotonic()
    task = asyncio.create_task(
        execute_turn(
            turn_id=setup.turn_id,
            job_id=setup.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
        )
    )
    await asyncio.sleep(0.25)
    async with session_scope() as session:
        turn = await session.get(AgentTurn, setup.turn_id)
        assert turn is not None
        await request_cancel(session, turn=turn)
    result = await task
    elapsed = time.monotonic() - started

    assert result == TURN_CANCELLED
    assert elapsed < 2.0

    # 2. SIGKILL не-воркфлоу сессии: истёкший lease разблокируется `recover_expired_turns()`.
    session2 = await create_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        created_by=None,
        title="SIGKILL test",
    )
    session2_id = session2.id
    sent2 = await send_message(db_session, agent_session=session2, content="Зависший ход")
    turn2 = sent2.turn
    turn2_id = turn2.id
    turn2.status = TURN_RUNNING
    turn2.lease_owner = "dead-worker-999"
    turn2.lease_expires_at = datetime.now(UTC) - timedelta(seconds=120)
    await db_session.commit()

    recovered = await recover_expired_turns(db_session)
    await db_session.commit()

    assert recovered >= 1
    refreshed = await read_turn(db_session, turn2_id)
    assert refreshed.status == TURN_FAILED
    assert refreshed.error_code == "worker_interrupted"
    # Сессия разблокирована и принимает новое сообщение!
    agent_session2 = await db_session.get(AgentSession, session2_id)
    assert agent_session2 is not None
    sent = await send_message(db_session, agent_session=agent_session2, content="Новое сообщение")
    assert sent.turn.status == "queued"


async def test_durable_suspend_double_pause_deny_wip_restore_and_cleanup(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Батч `[write_file, shell_exec(approval), shell_exec(approval), read_file]`
    с двойной приостановкой, отклонением, рестартом воркера и очисткой `refs/berry/wip/*`."""

    await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    role_session, turn = await _prepare_role_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key=ROLE_DEVELOPER
    )
    role_session_id = role_session.id
    turn_id = turn.id
    owner_id = await _owner_id(db_session, workspace_id)

    root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote))
    db_session.add(
        ProjectToolPolicy(
            project_id=project_id,
            tool_name="shell_exec",
            mode=TOOL_MODE_APPROVAL_REQUIRED,
        )
    )
    await db_session.commit()

    driver = FakeDriver()
    settings = Settings(
        sandbox_root=str(root),
        sandbox_image="alpine:3.20",
        git_allow_local_repos=True,
    )
    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="call_write",
                name="fs_write",
                arguments={"path": "wip_note.txt", "content": "незакоммиченный WIP текст"},
            ),
            ToolCall(id="call_sh1", name="shell_exec", arguments={"command": "echo first"}),
            ToolCall(id="call_sh2", name="shell_exec", arguments={"command": "echo second"}),
            ToolCall(id="call_read", name="fs_read", arguments={"path": "wip_note.txt"}),
            Usage(20, 10, 0),
            Done("tool_calls"),
        ],
        [TextDelta("Батч завершён с учётом WIP и отказа"), Usage(30, 15, 0), Done("stop")],
    )

    # --- Фаза 1: доходит до call_sh1 -> WIP-снимок + остановка контейнера -> waiting_human ---
    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=settings,
    ) as wiring1:
        assert wiring1 is not None
        res1 = await execute_turn(
            turn_id=turn_id,
            job_id=turn.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring1.registry,
            executor_factory=wiring1.executor_factory,
        )

    assert res1 == TURN_WAITING_HUMAN
    assert driver.containers == []  # Контейнер полностью остановлен до видимости approval!
    t1 = await read_turn(db_session, turn_id)
    assert t1.status == TURN_WAITING_HUMAN
    assert t1.current_iteration == 1
    assert t1.wip_ref == wip_ref_name(turn_id)

    # Новое сообщение в сессию во время waiting_human отклоняется (TurnActiveError / 409).
    sess_obj = await db_session.get(AgentSession, role_session_id)
    assert sess_obj is not None
    with pytest.raises(TurnActiveError):
        await send_message(db_session, agent_session=sess_obj, content="Вклиниться")

    # Проверяем состояние батча: [succeeded, pending_approval, queued, queued].
    db_session.expire_all()
    calls1 = list(
        (
            await db_session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.turn_id == turn_id)
                .order_by(AgentToolCall.position)
            )
        )
        .scalars()
        .all()
    )
    assert [(c.provider_call_id, c.status) for c in calls1] == [
        ("call_write", TOOL_CALL_SUCCEEDED),
        ("call_sh1", TOOL_CALL_PENDING_APPROVAL),
        ("call_sh2", TOOL_CALL_QUEUED),
        ("call_read", TOOL_CALL_QUEUED),
    ]

    # Одобряем call_sh1 -> в той же транзакции ставится задача `agent.resume_turn`!
    approval1 = await db_session.get(Approval, calls1[1].approval_id)
    assert approval1 is not None
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval1,
        decision=DECISION_APPROVE,
        decided_by=owner_id,
    )
    await db_session.commit()
    resume_jobs = list(
        (await db_session.execute(select(Job).where(Job.type == RESUME_TURN_JOB))).scalars().all()
    )
    assert len(resume_jobs) == 1

    # --- Фаза 2 (рестарт воркера): call_sh1 исполняется, call_sh2 снова suspend ---
    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=settings,
    ) as wiring2:
        assert wiring2 is not None
        res2 = await execute_turn(
            turn_id=turn_id,
            job_id=resume_jobs[0].id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring2.registry,
            executor_factory=wiring2.executor_factory,
        )

    assert res2 == TURN_WAITING_HUMAN
    assert driver.commands == ["echo first"]  # call_write НЕ повторялся, call_sh2 НЕ запускался!
    assert driver.containers == []

    db_session.expire_all()
    calls2 = list(
        (
            await db_session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.turn_id == turn_id)
                .order_by(AgentToolCall.position)
            )
        )
        .scalars()
        .all()
    )
    assert [(c.provider_call_id, c.status) for c in calls2] == [
        ("call_write", TOOL_CALL_SUCCEEDED),
        ("call_sh1", TOOL_CALL_SUCCEEDED),
        ("call_sh2", TOOL_CALL_PENDING_APPROVAL),
        ("call_read", TOOL_CALL_QUEUED),
    ]

    # Отклоняем call_sh2 с комментарием!
    approval2 = await db_session.get(Approval, calls2[2].approval_id)
    assert approval2 is not None
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval2,
        decision=DECISION_DENY,
        decided_by=owner_id,
        comment="Запрещаю echo second",
    )
    await db_session.commit()

    # --- Фаза 3 (третий воркер): call_sh2 -> denied, call_read читает ВОССТАНОВЛЕННЫЙ WIP файл! ---
    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=settings,
    ) as wiring3:
        assert wiring3 is not None
        res3 = await execute_turn(
            turn_id=turn_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring3.registry,
            executor_factory=wiring3.executor_factory,
        )

    assert res3 == TURN_SUCCEEDED
    assert driver.commands == ["echo first"]  # echo second так и не запускалась!
    db_session.expire_all()
    calls3 = list(
        (
            await db_session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.turn_id == turn_id)
                .order_by(AgentToolCall.position)
            )
        )
        .scalars()
        .all()
    )
    assert [(c.provider_call_id, c.status) for c in calls3] == [
        ("call_write", TOOL_CALL_SUCCEEDED),
        ("call_sh1", TOOL_CALL_SUCCEEDED),
        ("call_sh2", TOOL_CALL_DENIED),
        ("call_read", TOOL_CALL_SUCCEEDED),
    ]
    assert "Запрещаю echo second" in (calls3[2].result or "")
    # call_read в новом контейнере прочитал незакоммиченный файл из WIP-снимка!
    assert "незакоммиченный WIP текст" in (calls3[3].result or "")

    # WIP-ссылка очищена в БД и удалена из bare-зеркала!
    t_final = await read_turn(db_session, turn_id)
    assert t_final.wip_ref is None
    mirror = root / "mirrors" / f"{project_id}.git"
    check_ref = await git.run_git(
        ["--git-dir", str(mirror), "rev-parse", "--verify", wip_ref_name(turn_id)], cwd=mirror
    )
    assert check_ref.returncode != 0


async def test_waiting_human_direct_cancel_and_no_repo_tarball_wip_fallback(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback WIP без репозитория (tarball) + прямая отмена хода в `waiting_human`."""

    await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    _, turn = await _prepare_role_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key=ROLE_DEVELOPER
    )
    turn_id = turn.id
    # Проекту НЕ настроен ProjectRepository -> используется tarball WIP fallback!
    db_session.add(
        ProjectToolPolicy(
            project_id=project_id,
            tool_name="shell_exec",
            mode=TOOL_MODE_APPROVAL_REQUIRED,
        )
    )
    await db_session.commit()

    root = tmp_path / "sandbox_norepo"
    settings = Settings(sandbox_root=str(root), sandbox_image="alpine:3.20")
    monkeypatch.setattr("app.agent.turns.get_settings", lambda: settings)
    driver = FakeDriver()
    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="w1", name="fs_write", arguments={"path": "draft.txt", "content": "черновик"}
            ),
            ToolCall(id="s1", name="shell_exec", arguments={"command": "echo x"}),
            ToolCall(id="r1", name="fs_read", arguments={"path": "draft.txt"}),
            Done("tool_calls"),
        ]
    )

    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=driver,
        settings=settings,
    ) as wiring:
        assert wiring is not None
        res = await execute_turn(
            turn_id=turn_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
        )

    assert res == TURN_WAITING_HUMAN
    t = await read_turn(db_session, turn_id)
    assert t.wip_ref == f"tarball:{turn_id.hex}"
    assert wip_tarball_path(root, turn_id).is_file()

    # Прямая отмена в waiting_human: отменяет approval, queued calls, удаляет tarball!
    turn_row = await db_session.get(AgentTurn, turn_id)
    assert turn_row is not None
    await request_cancel(db_session, turn=turn_row)
    await db_session.commit()

    t_after = await read_turn(db_session, turn_id)
    assert t_after.status == TURN_CANCELLED
    assert t_after.wip_ref is None
    assert not wip_tarball_path(root, turn_id).exists()
    approvals = list(
        (await db_session.execute(select(Approval).where(Approval.turn_id == turn_id)))
        .scalars()
        .all()
    )
    assert [a.status for a in approvals] == [APPROVAL_CANCELLED]
    calls = list(
        (
            await db_session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.turn_id == turn_id)
                .order_by(AgentToolCall.position)
            )
        )
        .scalars()
        .all()
    )
    assert [c.status for c in calls] == [
        TOOL_CALL_SUCCEEDED,
        TOOL_CALL_CANCELLED,
        TOOL_CALL_CANCELLED,
    ]


async def test_subagent_v2_role_inheritance_cost_rollup_and_approval_rejection(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Саб-агент v2: наследует цепочку роли, суммирует стоимость в родителе и отклоняет
    `approval_required` тулз с кодом `subagent_approval_not_supported`."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=FIRST_URL,
                model_id="project-model",
                input_price=Decimal("2"),
                output_price=Decimal("4"),
                supports_tools=True,
            ),
            ModelSpec(
                base_url=SECOND_URL,
                model_id="dev-role-model",
                input_price=Decimal("5"),
                output_price=Decimal("10"),
                supports_tools=True,
            ),
        ],
    )
    # Назначаем роли developer отдельную модель (SECOND_URL)!
    await replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_DEVELOPER,
        model_ids=[setup.model_ids[1]],
    )
    role_session, turn = await _prepare_role_turn(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key=ROLE_DEVELOPER
    )
    role_session_id = role_session.id
    turn_id = turn.id
    # Переводим shell_exec в approval_required: саб-агент обязан отклонить с кодом!
    db_session.add(
        ProjectToolPolicy(
            project_id=project_id,
            tool_name="shell_exec",
            mode=TOOL_MODE_APPROVAL_REQUIRED,
        )
    )
    await db_session.commit()

    # Все вызовы родителя И саб-агента должны пойти на SECOND_URL (dev-role-model), а не FIRST_URL!
    role_adapter = ScriptedAdapter(
        # Родитель шаг 1: спавнит саб-агента
        [
            ToolCall(
                id="parent_spawn",
                name="subagent_spawn",
                arguments={"task": "Попробуй shell и дай сводку"},
            ),
            Usage(1000, 100, 0),
            Done("tool_calls"),
        ],
        # Саб-агент шаг 1: пытается вызвать approval_required shell_exec!
        [
            ToolCall(id="child_sh", name="shell_exec", arguments={"command": "rm -rf /tmp/x"}),
            Usage(500, 50, 0),
            Done("tool_calls"),
        ],
        # Саб-агент шаг 2: видит subagent_approval_not_supported и возвращает отчёт
        [TextDelta("Нужно одобрение родителя"), Usage(500, 50, 0), Done("stop")],
        # Родитель шаг 2: финал
        [TextDelta("Понял, сделаю сам"), Usage(1000, 100, 0), Done("stop")],
    )
    project_adapter = ScriptedAdapter([TextDelta("НЕ ДОЛЖЕН ВЫЗЫВАТЬСЯ"), Done("stop")])

    settings = Settings(sandbox_root=str(tmp_path / "sb"), sandbox_image="alpine:3.20")
    async with turn_wiring(
        turn_id=turn_id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=settings,
    ) as wiring:
        assert wiring is not None
        res = await execute_turn(
            turn_id=turn_id,
            factory=RecordingFactory({FIRST_URL: project_adapter, SECOND_URL: role_adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
        )

    assert res == TURN_SUCCEEDED
    # Модель проекта не вызывалась: саб-агент унаследовал цепочку роли developer!
    assert project_adapter.requests == []
    assert len(role_adapter.requests) == 4

    # Саб-агент НЕ получил shell_exec в definitions, а его прямой вызов получил отказ с кодом!
    child_session = (
        await db_session.execute(
            select(AgentSession).where(AgentSession.parent_session_id == role_session_id)
        )
    ).scalar_one()
    assert child_session.role_key == ROLE_DEVELOPER
    child_calls = list(
        (
            await db_session.execute(
                select(AgentToolCall).where(AgentToolCall.session_id == child_session.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(child_calls) == 1
    assert child_calls[0].status == TOOL_CALL_FAILED
    assert child_calls[0].error_code == ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED
    # Ни одного Approval саб-агент не создал!
    approvals = list(
        (await db_session.execute(select(Approval).where(Approval.turn_id == turn_id)))
        .scalars()
        .all()
    )
    assert approvals == []

    # В STREAM_TURN_COMPLETED родителя агрегирован расход родителя + саб-агента:
    # (1000+500+500+1000)=3000 in * $5/M = 0.015000;
    # (100+50+50+100)=300 out * $10/M = 0.003000 -> 0.018000!
    events = await read_stream_events(db_session, role_session_id)
    completed = next(e for e in events if e.type == STREAM_TURN_COMPLETED)
    assert completed.data["input_tokens"] == 3000
    assert completed.data["output_tokens"] == 300
    assert completed.data["cost"] == "0.018000"
