"""Сборка исполнителя хода: сквозной ход с тулзами, саб-агентом и остановкой песочницы.

Проверяется, что ход получает настоящий реестр и сервисы, песочница одна на ход и
останавливается в любом исходе, а саб-агент работает в песочнице родителя (D1, D3, D5, D9).
Отдельно проверяется сборка хода сессии роли: реестр сужается до набора роли, а тулз
вне набора получает `tool_not_found` (D2, D4).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.agent.adapters import Done, TextDelta, ToolCall, Usage
from app.agent.models import (
    TURN_FAILED,
    TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import execute_turn
from app.agent.sessions import create_role_session
from app.agent.turns import request_cancel, send_message
from app.core.config import Settings
from app.core.db import session_scope
from app.identity.models import Workspace
from app.office.approvals import DECISION_APPROVE, decide_approval
from app.office.contracts import STEP_RUNNING
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.office.models import Approval, Task, TaskStep
from app.office.prompts import TASK_HEADING
from app.office.roles import ROLE_CEO, ROLE_COORDINATOR, ROLE_DEVELOPER, ROLE_TESTER, get_role
from app.tools.contracts import (
    SANDBOX_STOPPED,
    TOOL_CALL_FAILED,
    TOOL_CALL_SUCCEEDED,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ExecResult,
    SandboxProcess,
    SandboxSpec,
    ToolCallRequest,
    ToolRunContext,
    TurnToolScope,
)
from app.tools.events import (
    SANDBOX_RUN_STARTED,
    SANDBOX_RUN_STOPPED,
    SUBAGENT_COMPLETED,
    SUBAGENT_STARTED,
)
from app.tools.executor import TurnToolExecutor
from app.tools.models import (
    AgentToolCall,
    ProjectRepository,
    ProjectToolPolicy,
    SandboxRun,
)
from app.tools.sandbox.git import HostGitService
from app.tools.wiring import REASON_TURN_FINISHED, build_turn_wiring, turn_wiring
from app.workflow.contracts import ATTEMPT_RUNNING, RUN_RUNNING, VERSION_ACTIVE
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowPlan, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.agent_helpers import (
    ModelSpec,
    RecordingFactory,
    ScriptedAdapter,
    prepare_turn,
    read_journal,
)

FIRST_URL = "https://first.example.com/v1"
APPROVAL_PENDING = "pending"


class FakeDriver:
    """Драйвер песочницы подменён: контейнер не создаётся, вызовы фиксируются."""

    def __init__(self) -> None:
        self.started: list[SandboxSpec] = []
        self.stopped: list[str] = []
        self.commands: list[str] = []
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
        self.commands.append(command)
        return ExecResult(exit_code=0, stdout=f"вывод: {command}\n", duration_ms=1)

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

    async def list_sandbox_containers(self) -> list[str]:
        return list(self.containers)


async def _make_remote(git: HostGitService, root: Path) -> Path:
    """Локальный bare-репозиторий с одним коммитом."""

    seed = root / "seed"
    remote = root / "remote.git"
    await git.run_git(["init", "-q", "-b", "main", str(seed)], cwd=root)
    await git.run_git(["-C", str(seed), "config", "user.email", "seed@localhost"], cwd=seed)
    await git.run_git(["-C", str(seed), "config", "user.name", "seed"], cwd=seed)
    (seed / "README.md").write_text("основа", encoding="utf-8")
    await git.run_git(["-C", str(seed), "add", "-A"], cwd=seed)
    await git.run_git(["-C", str(seed), "commit", "-qm", "init"], cwd=seed)
    await git.run_git(["init", "-q", "--bare", str(remote)], cwd=root)
    await git.run_git(["-C", str(seed), "push", str(remote), "main:refs/heads/main"], cwd=seed)
    return remote


async def _add_repository(
    db_session: AsyncSession, *, project_id: uuid.UUID, url: str
) -> ProjectRepository:
    """Настройки репозитория проекта."""

    row = ProjectRepository(
        project_id=project_id,
        provider="github",
        url=url,
        default_branch="main",
    )
    db_session.add(row)
    await db_session.flush()
    await db_session.commit()
    return row


async def _owner_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """Владелец workspace: он подтверждает вызовы тулзов."""

    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    assert workspace.created_by is not None
    return workspace.created_by


async def _approve_pending(
    *, workspace_id: uuid.UUID, turn_id: uuid.UUID, decided_by: uuid.UUID
) -> int:
    """Подтверждает ожидающий запрос хода: человек принимает решение, пока ход ждёт (D4)."""

    for _ in range(400):
        async with session_scope() as session:
            rows = list(
                (
                    await session.execute(
                        select(Approval).where(
                            Approval.turn_id == turn_id,
                            Approval.status == APPROVAL_PENDING,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for approval in rows:
                await decide_approval(
                    session,
                    workspace_id=workspace_id,
                    approval=approval,
                    decision=DECISION_APPROVE,
                    decided_by=decided_by,
                )
        if rows:
            return len(rows)
        await asyncio.sleep(0.05)
    raise AssertionError("Запрос подтверждения не появился")


async def _tool_calls(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentToolCall]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == session_id)
        .order_by(AgentToolCall.seq)
    )
    return list(result.scalars().all())


async def _sandbox_runs(db_session: AsyncSession) -> list[SandboxRun]:
    db_session.expire_all()
    result = await db_session.execute(select(SandboxRun).order_by(SandboxRun.created_at))
    return list(result.scalars().all())


async def test_turn_runs_tools_and_subagent_and_stops_sandbox(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Сквозной ход: саб-агент, файл, команда с подтверждением и git (D1, D3, D5, D9).

    Все вызовы идут в одну песочницу хода, которая останавливается в его конце.
    """

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    # Файлы, команды, git и саб-агент — ход роли `developer`: у основной сессии
    # ассистента таких тулзов нет (D4).
    role_session, turn = await _prepare_role_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_DEVELOPER,
    )
    # Идентификаторы читаются сразу: хелперы выборок сбрасывают объекты сессии (expire_all),
    # и обращение к атрибуту просроченного объекта в асинхронном тесте даёт MissingGreenlet.
    role_session_id = role_session.id
    turn_id = turn.id
    root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote))
    # В v2 `shell_exec` по умолчанию allowed; для проверки сценария с approval переводим его явно.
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
        agent_approval_poll_seconds=0.05,
    )
    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="call_1",
                name="subagent_spawn",
                arguments={"task": "Перечисли файлы", "allowed_tools": ["fs_list"]},
            ),
            ToolCall(id="call_2", name="fs_read", arguments={"path": "README.md"}),
            ToolCall(id="call_3", name="shell_exec", arguments={"command": "echo привет"}),
            ToolCall(id="call_4", name="git_status", arguments={}),
            Usage(10, 5, 0),
            Done("tool_calls"),
        ],
        [
            ToolCall(id="call_5", name="fs_list", arguments={"path": "."}),
            Usage(3, 2, 0),
            Done("tool_calls"),
        ],
        [TextDelta("Саб-агент: README.md"), Done("stop")],
        [TextDelta("Готово"), Done("stop")],
    )
    approver = asyncio.create_task(
        _approve_pending(
            workspace_id=workspace_id,
            turn_id=turn.id,
            decided_by=await _owner_id(db_session, workspace_id),
        )
    )

    async with turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=settings,
    ) as wiring:
        assert wiring is not None
        first_result = await execute_turn(
            turn_id=turn.id,
            job_id=turn.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
        )
    # Двухфазный durable suspend v2: ход освободил контейнер и перешёл в `waiting_human`.
    assert first_result == TURN_WAITING_HUMAN
    approved = await approver
    assert approved == 1

    # Возобновление в свежем `turn_wiring` продолжает батч с `shell_exec` без повтора `0..k-1`.
    async with turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=settings,
    ) as resumed_wiring:
        assert resumed_wiring is not None
        result = await execute_turn(
            turn_id=turn.id,
            job_id=turn.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=resumed_wiring.registry,
            executor_factory=resumed_wiring.executor_factory,
        )

    assert result == TURN_SUCCEEDED
    calls = await _tool_calls(db_session, role_session_id)
    assert [(call.name, call.status) for call in calls] == [
        ("subagent_spawn", TOOL_CALL_SUCCEEDED),
        ("fs_read", TOOL_CALL_SUCCEEDED),
        ("shell_exec", TOOL_CALL_SUCCEEDED),
        ("git_status", TOOL_CALL_SUCCEEDED),
    ]
    assert "основа" in (calls[1].result or "")
    assert "вывод: echo привет" in (calls[2].result or "")
    assert driver.commands == ["echo привет"]
    # Связи вызовов с песочницей читаются сразу: следующая выборка сбрасывает объекты сессии.
    call_links = [call.sandbox_run_id for call in calls]
    # Саб-агент: дочерняя сессия, вызов тулза привязан к `child_turn_id` (v2, D8),
    # но использует песочницу родительского хода (не останавливая её).
    child = (
        await db_session.execute(
            select(AgentSession).where(AgentSession.parent_session_id == role_session_id)
        )
    ).scalar_one()
    child_turn = (
        await db_session.execute(select(AgentTurn).where(AgentTurn.session_id == child.id))
    ).scalar_one()
    child_turn_id = child_turn.id
    assert calls[0].subagent_session_id == child.id
    child_calls = await _tool_calls(db_session, child.id)
    assert [(call.name, call.status, call.turn_id) for call in child_calls] == [
        ("fs_list", TOOL_CALL_SUCCEEDED, child_turn_id)
    ]
    child_links = [call.sandbox_run_id for call in child_calls]
    # В v2 при durable suspend первая песочница останавливается (`waiting_human`),
    # а после одобрения запускается новая (`turn_finished`) и обе корректно закрываются.
    runs = await _sandbox_runs(db_session)
    assert len(runs) == 2
    assert runs[0].status == SANDBOX_STOPPED
    assert runs[0].reason == "waiting_human"
    assert runs[1].status == SANDBOX_STOPPED
    assert runs[1].reason == REASON_TURN_FINISHED
    assert runs[0].session_id == role_session_id
    assert runs[0].turn_id == turn_id
    assert runs[1].session_id == role_session_id
    assert runs[1].turn_id == turn_id
    assert runs[0].finished_at is not None
    assert runs[1].finished_at is not None
    assert driver.stopped == [runs[0].container_name, runs[1].container_name]
    assert driver.containers == []
    # Вызовы до приостановки (fs_read + саб-агент fs_list) связаны с run[0], после — с run[1].
    assert call_links[0] is None
    assert call_links[1] == runs[0].id
    assert call_links[2:] == [runs[1].id, runs[1].id]
    assert child_links == [runs[0].id]
    types = [event.type for event in await read_journal(db_session)]
    assert types.count(SANDBOX_RUN_STARTED) == 2
    assert types.count(SANDBOX_RUN_STOPPED) == 2
    assert types.count(EVENT_APPROVAL_REQUESTED) == 1
    assert types.count(EVENT_APPROVAL_APPROVED) == 1
    assert types.count(SUBAGENT_STARTED) == 1
    assert types.count(SUBAGENT_COMPLETED) == 1


async def test_sandbox_is_stopped_when_turn_ends_without_executor(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Песочница останавливается контекстом сборки, даже если исполнитель не создан (D1, D5)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    root = tmp_path / "sandbox"
    driver = FakeDriver()
    settings = Settings(sandbox_root=str(root), sandbox_image="alpine:3.20")

    async with turn_wiring(
        turn_id=setup.turn_id,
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
                session_id=setup.session_id,
                turn_id=setup.turn_id,
                tool_call_id=uuid.uuid4(),
                services=wiring.services,
            )
        )
        assert driver.containers == [info.container_name]
        # Повторная попытка чужой задачи: ход завершается до сборки исполнителя.
        result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, attempt=2)

    assert result == TURN_FAILED
    assert driver.stopped == [info.container_name]
    runs = await _sandbox_runs(db_session)
    assert len(runs) == 1
    assert runs[0].status == SANDBOX_STOPPED
    assert runs[0].reason == REASON_TURN_FINISHED


async def test_wiring_is_not_built_for_cancelled_or_unknown_turn(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Отменённый до начала и неизвестный ход не получают ни реестра, ни сервисов."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    async with session_scope() as session:
        turn = await session.get(AgentTurn, setup.turn_id)
        assert turn is not None
        await request_cancel(session, turn=turn)
    driver = FakeDriver()
    settings = Settings(sandbox_root=str(tmp_path / "sandbox"))

    cancelled = await build_turn_wiring(
        turn_id=setup.turn_id,
        session_factory=session_factory,
        driver=driver,
        settings=settings,
    )
    unknown = await build_turn_wiring(
        turn_id=uuid.uuid4(),
        session_factory=session_factory,
        driver=driver,
        settings=settings,
    )

    assert cancelled is None
    assert unknown is None
    assert driver.started == []


async def test_wiring_registry_follows_role_tool_set_and_project_policy(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Реестр хода роли: набор роли с реализациями и режимы по политике проекта (D2, D3).

    Весь каталог доступен только роли с файловыми и командными тулзами: у основной
    сессии ассистента набор `ceo` (D4).
    """

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    assert setup.turn_id
    _role_session, turn = await _prepare_role_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_DEVELOPER,
    )
    db_session.add(
        ProjectToolPolicy(project_id=project_id, tool_name="fs_read", mode=TOOL_MODE_DISABLED)
    )
    await db_session.commit()
    wiring = await build_turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    )
    assert wiring is not None
    role = get_role(ROLE_DEVELOPER)
    assert role is not None

    assert set(wiring.registry.names()) == set(role.tool_names)
    assert wiring.registry.mode("fs_read") == TOOL_MODE_DISABLED
    assert wiring.registry.mode("shell_exec") == TOOL_MODE_ALLOWED
    assert wiring.registry.mode("git_push") == TOOL_MODE_APPROVAL_REQUIRED
    assert wiring.registry.mode("fs_list") == TOOL_MODE_ALLOWED
    disabled = wiring.registry.get("fs_read")
    assert disabled is not None
    assert disabled.builtin is not None
    assert "fs_read" not in {item.name for item in wiring.registry.definitions()}

    await wiring.aclose()


async def _prepare_role_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str = ROLE_CEO,
    title: str = "Задача офиса",
) -> tuple[AgentSession, AgentTurn]:
    """Сессия роли с задачей и ходом: цепочка моделей к этому моменту назначена (D4)."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=title,
        description="Описание задачи",
    )
    db_session.add(task)
    await db_session.flush()
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=role_key,
        task_id=task.id,
    )
    sent = await send_message(db_session, agent_session=role_session, content="Начни задачу")
    await db_session.commit()
    return role_session, sent.turn


async def test_wiring_registry_follows_role_tool_set(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Сборка хода роли: реестр по набору роли и промпт роли (D2, D4)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    role_session, turn = await _prepare_role_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    wiring = await build_turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    )
    assert wiring is not None
    role = get_role(ROLE_CEO)
    assert role is not None

    assert set(wiring.registry.names()) == set(role.tool_names)
    assert wiring.registry.get("shell_exec") is None
    assert wiring.role is not None
    assert wiring.role.allow_mcp is False
    assert wiring.system_prompt is not None
    assert "Ты — Координатор проекта" in wiring.system_prompt
    assert "Задача офиса" in wiring.system_prompt
    assert role_session.role_key == ROLE_CEO

    await wiring.aclose()


async def test_role_turn_reports_tool_not_found_outside_role_set(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Тулз вне набора роли не исполняется: модель получает отказ с кодом (D2)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    role_session, turn = await _prepare_role_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    adapter = ScriptedAdapter(
        [
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Usage(5, 3, 0),
            Done("tool_calls"),
        ],
        [TextDelta("Готово"), Done("stop")],
    )

    async with turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    ) as wiring:
        assert wiring is not None
        result = await execute_turn(
            turn_id=turn.id,
            job_id=turn.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
            system_prompt=wiring.system_prompt,
        )

    assert result == TURN_SUCCEEDED
    calls = await _tool_calls(db_session, role_session.id)
    assert [(call.name, call.status, call.error_code) for call in calls] == [
        ("shell_exec", TOOL_CALL_FAILED, "tool_not_found")
    ]


async def test_main_session_turn_uses_assistant_role(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Основная сессия проекта исполняется в роли ceo (D4, «Роль ассистента»).

    Реестр хода содержит только тулзы набора ceo, а системный промпт — инструкцию ceo
    без блока задачи: у основной сессии задачи нет.
    """

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id

    wiring = await build_turn_wiring(
        turn_id=setup.turn_id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    )
    assert wiring is not None
    role = get_role(ROLE_CEO)
    assert role is not None

    assert set(wiring.registry.names()) == set(role.tool_names)
    assert wiring.registry.get("shell_exec") is None
    assert wiring.registry.get("edit_file") is None
    assert wiring.registry.get("write_file") is None
    assert wiring.registry.get("subagent_spawn") is None
    assert wiring.registry.get("read_file") is not None
    assert wiring.role is not None
    assert wiring.role.role_key == ROLE_COORDINATOR
    assert wiring.role.allow_mcp is False
    assert wiring.system_prompt is not None
    assert "Ты — Координатор проекта" in wiring.system_prompt
    assert TASK_HEADING not in wiring.system_prompt

    await wiring.aclose()


async def test_main_session_reports_tool_not_found_outside_assistant_set(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Тулз вне набора ceo не исполняется: модель получает отказ с кодом (D2, D4)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    adapter = ScriptedAdapter(
        [
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Usage(5, 3, 0),
            Done("tool_calls"),
        ],
        [TextDelta("Готово"), Done("stop")],
    )

    async with turn_wiring(
        turn_id=setup.turn_id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    ) as wiring:
        assert wiring is not None
        result = await execute_turn(
            turn_id=setup.turn_id,
            job_id=setup.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
            system_prompt=wiring.system_prompt,
        )

    assert result == TURN_SUCCEEDED
    calls = await _tool_calls(db_session, setup.session_id)
    assert [(call.name, call.status, call.error_code) for call in calls] == [
        ("shell_exec", TOOL_CALL_FAILED, "tool_not_found")
    ]


async def _prepare_role_turn_in_run(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str = ROLE_TESTER,
) -> tuple[AgentSession, AgentTurn]:
    """Шаг задачи внутри прогона: сессия роли со ссылкой на попытку ноды (D6, D8).

    Прогон и попытка создаются напрямую: их ведёт движок, а сборка хода только спрашивает
    о шаге сессии (D1).
    """

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача прогона",
        description="Описание задачи",
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key=role_key, status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()
    plan = WorkflowPlan(workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    db_session.add(plan)
    await db_session.flush()
    version = WorkflowVersion(
        plan_id=plan.id,
        version=1,
        status=VERSION_ACTIVE,
        definition={
            "start": "check",
            "nodes": [{"key": "check", "type": "agent", "title": "Проверка", "role": role_key}],
            "edges": [],
            "limits": {},
        },
    )
    db_session.add(version)
    await db_session.flush()
    run = ExecutionRun(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        plan_id=plan.id,
        version_id=version.id,
        status=RUN_RUNNING,
        limits={},
    )
    db_session.add(run)
    await db_session.flush()
    attempt = NodeExecution(
        run_id=run.id,
        task_id=task.id,
        plan_version_id=version.id,
        node_key="check",
        node_type="agent",
        role_key=role_key,
        attempt=1,
        visit_seq=1,
        retry_seq=0,
        status=ATTEMPT_RUNNING,
    )
    db_session.add(attempt)
    await db_session.flush()
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=role_key,
        task_id=task.id,
        step_id=step.id,
        node_execution_id=attempt.id,
    )
    sent = await send_message(db_session, agent_session=role_session, content="Начни задачу")
    await db_session.commit()
    return role_session, sent.turn


async def test_wiring_hides_request_acceptance_inside_run(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """В прогоне request_acceptance скрыт из реестра: приёмка идёт через ноду (D6)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    _role_session, turn = await _prepare_role_turn_in_run(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
    )

    wiring = await build_turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    )
    assert wiring is not None
    role = get_role(ROLE_TESTER)
    assert role is not None

    assert wiring.registry.get("request_acceptance") is None
    assert "request_acceptance" not in {item.name for item in wiring.registry.definitions()}
    # Остальные тулзы роли в прогоне остаются: скрывается только приёмка (D6).
    assert wiring.registry.get("fs_read") is not None
    assert set(wiring.registry.names()) == set(role.tool_names) - {"request_acceptance"}

    await wiring.aclose()


async def test_request_acceptance_inside_run_reports_tool_not_found(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Вызов скрытого в прогоне тулза даёт модели отказ с кодом tool_not_found (D6)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    assert setup.turn_id
    role_session, turn = await _prepare_role_turn_in_run(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
    )

    wiring = await build_turn_wiring(
        turn_id=turn.id,
        session_factory=session_factory,
        driver=FakeDriver(),
        settings=Settings(sandbox_root=str(tmp_path / "sandbox")),
    )
    assert wiring is not None
    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=role_session.id,
            turn_id=turn.id,
            registry=wiring.registry,
        )
    )
    outcome = await executor.execute(
        ToolCallRequest(
            name="request_acceptance",
            arguments={"summary": "Проверка готова"},
            iteration=1,
            position=1,
            call_id="call_1",
        )
    )
    await executor.aclose()
    await wiring.aclose()

    assert outcome.error_code == "tool_not_found"
    calls = await _tool_calls(db_session, role_session.id)
    assert [(call.name, call.status, call.error_code) for call in calls] == [
        ("request_acceptance", TOOL_CALL_FAILED, "tool_not_found")
    ]
