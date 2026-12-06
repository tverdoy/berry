"""Git-тулзы и команда песочницы: интеграция с фиктивным драйвером и провайдером.

Проверяются: исполнение команды, ненулевой код выхода, таймаут команды, коммит,
публикация ветки и открытие pull request через фиктивного провайдера (D3, D6, D7).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_QUEUED,
    AgentSession,
    AgentTurn,
)
from app.agent.sessions import create_session
from app.core.config import Settings
from app.core.crypto import encrypt_secret, mask_secret
from app.events.models import Event
from app.office.contracts import (
    ARTIFACT_PULL_REQUEST,
    STEP_RUNNING,
    TASK_IN_PROGRESS,
)
from app.office.models import Artifact, Task, TaskStep
from app.tools.builtin.git import (
    GitCommitTool,
    GitDiffTool,
    GitLogTool,
    GitOpenPrTool,
    GitPushTool,
    GitStatusTool,
)
from app.tools.builtin.shell import ShellExecTool
from app.tools.contracts import (
    SANDBOX_RUNNING,
    ExecResult,
    SandboxChannel,
    SandboxProcess,
    SandboxRunInfo,
    SandboxSpec,
    ToolRunContext,
    ToolServices,
)
from app.tools.events import GIT_PULL_REQUEST_OPENED
from app.tools.git.providers import PullRequestRef
from app.tools.git.service import GitToolService
from app.tools.models import ProjectRepository, PullRequest
from app.tools.sandbox.driver import CommandResult, SandboxExecTimeoutError
from app.tools.sandbox.git import HostGitService, PushRejectedError, repository_aad
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class FakeDriver:
    """Драйвер песочницы подменён: контейнер не создаётся, состояние фиксируется."""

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

    async def list_sandbox_containers(self) -> list[str]:
        return list(self.containers)


class FakeSandboxManager:
    """Песочница подменена: команда возвращает заданный результат или ошибку."""

    def __init__(
        self,
        *,
        result: ExecResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result if result is not None else ExecResult(exit_code=0, stdout="ok\n")
        self.error = error
        self.commands: list[str] = []
        self.timeouts: list[float | None] = []

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        return SandboxRunInfo(
            id=uuid.uuid4(),
            status=SANDBOX_RUNNING,
            workspace_path="/sandbox/workspace",
            branch="agent/00000000/00000000",
            base_commit="0" * 40,
        )

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        self.commands.append(command)
        self.timeouts.append(timeout_seconds)
        if self.error is not None:
            raise self.error
        return self.result

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        raise NotImplementedError("Фиктивная песочница не запускает процессы")

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        raise NotImplementedError("Фиктивная песочница не открывает каналы")

    async def stop(self, reason: str) -> None:
        return None


class StubGitService(HostGitService):
    """Хостовый git подменён: вывод задаётся тестом."""

    def __init__(self, *, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        super().__init__(sandbox_root=Path("/sandbox"), allow_local_repos=True)
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode

    async def run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return CommandResult(
            returncode=self.returncode,
            stdout=self.stdout.encode(),
            stderr=self.stderr.encode(),
        )

    def verify_git_file(self, workdir: Path, mirror: Path) -> None:
        return None


class FakeProvider:
    """Провайдер подменён: фиксирует вызов и возвращает ссылку на PR."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
    ) -> PullRequestRef:
        self.calls.append(
            {
                "repository": repository,
                "head": head,
                "base": base,
                "title": title,
                "body": body,
                "token": token,
            }
        )
        if self.error is not None:
            raise self.error
        return PullRequestRef(
            repository=repository,
            number=42,
            url=f"https://fake-git.test/{repository}/pull/42",
            title=title,
            head_branch=head,
            base_branch=base,
        )


async def _context(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    services: ToolServices | None = None,
) -> ToolRunContext:
    """Сессия агента, ход и контекст вызова тулза."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=services if services is not None else ToolServices(),
    )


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
    db_session: AsyncSession,
    *,
    project_id: uuid.UUID,
    url: str,
    default_branch: str = "main",
    token: str | None = None,
) -> ProjectRepository:
    """Настройки репозитория проекта: токен шифруется конвертом."""

    row = ProjectRepository(
        project_id=project_id,
        provider="github",
        url=url,
        default_branch=default_branch,
    )
    db_session.add(row)
    await db_session.flush()
    if token:
        row.encrypted_token = encrypt_secret(token, aad=repository_aad(row.id))
        row.token_mask = mask_secret(token)
    await db_session.commit()
    return row


async def test_shell_exec_runs_command_in_sandbox(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Команда исполняется в песочнице, вывод возвращается агенту."""

    sandbox = FakeSandboxManager(result=ExecResult(exit_code=0, stdout="привет\n"))
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=sandbox),
    )

    result = await ShellExecTool().execute({"command": "echo привет"}, ctx)

    assert result.is_error is False
    assert result.error_code is None
    assert result.content == "привет"
    assert sandbox.commands == ["echo привет"]


async def test_shell_exec_uses_timeout_argument(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Срок команды берётся из аргумента timeout_seconds."""

    sandbox = FakeSandboxManager()
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=sandbox),
    )

    await ShellExecTool().execute({"command": "sleep 1", "timeout_seconds": 5}, ctx)

    assert sandbox.timeouts == [5.0]


async def test_shell_exec_reports_nonzero_exit_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ненулевой код выхода — результат с ошибкой, а не отказ хода (D5)."""

    sandbox = FakeSandboxManager(result=ExecResult(exit_code=2, stderr="нет такого файла\n"))
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=sandbox),
    )

    result = await ShellExecTool().execute({"command": "cat нет.txt"}, ctx)

    assert result.is_error is True
    assert result.error_code == "sandbox_exec_failed"
    assert "2" in result.content


async def test_shell_exec_timeout_is_mapped_to_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Таймаут команды песочницы виден модели как код ошибки."""

    sandbox = FakeSandboxManager(error=SandboxExecTimeoutError("команда не уложилась в срок"))
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=sandbox),
    )

    result = await ShellExecTool().execute({"command": "sleep 100"}, ctx)

    assert result.is_error is True
    assert result.error_code == "sandbox_exec_timeout"


async def test_shell_exec_without_sandbox_reports_unavailable(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Без песочницы команда не исполняется: тулз отвечает sandbox_unavailable."""

    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(),
    )

    result = await ShellExecTool().execute({"command": "ls"}, ctx)

    assert result.is_error is True
    assert result.error_code == "sandbox_unavailable"


async def test_git_tools_without_git_service_report_not_configured(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Без сервиса git тулзы отвечают repository_not_configured."""

    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(),
    )

    for tool in (GitStatusTool(), GitDiffTool(), GitLogTool(), GitPushTool()):
        result = await tool.execute({}, ctx)
        assert result.is_error is True
        assert result.error_code == "repository_not_configured"


async def test_git_commit_and_push_publish_branch(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Коммит и публикация ветки: изменения доходят до удалённого репозитория."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote))
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    service = GitToolService(
        session_factory=session_factory,
        git=git,
        provider=FakeProvider(),
    )
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "change.txt").write_text("правка", encoding="utf-8")

    committed = await GitCommitTool().execute({"message": "Правка агента"}, ctx)
    pushed = await GitPushTool().execute({}, ctx)

    assert committed.is_error is False, committed.content
    assert pushed.is_error is False, pushed.content
    assert info.branch is not None
    published = await git.rev_parse(remote, f"refs/heads/{info.branch}")
    assert published == await git.rev_parse(workspace, "HEAD")
    base = await git.rev_parse(remote, "refs/heads/main")
    assert base != published


async def test_git_open_pr_uses_provider_and_records_pull_request(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """PR открывается через провайдера, записывается в таблицу и попадает в журнал."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    token = "repo-token-value"
    await _add_repository(db_session, project_id=project_id, url=str(remote), token=token)
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    provider = FakeProvider()
    service = GitToolService(session_factory=session_factory, git=git, provider=provider)
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "change.txt").write_text("правка", encoding="utf-8")
    await GitCommitTool().execute({"message": "Правка агента"}, ctx)

    result = await GitOpenPrTool().execute({"title": "Правка", "body": "Описание"}, ctx)

    assert result.is_error is False, result.content
    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["token"] == token
    assert call["title"] == "Правка"
    assert call["head"] == info.branch
    assert call["base"] == "main"
    db_session.expire_all()
    rows = list((await db_session.execute(select(PullRequest))).scalars().all())
    assert len(rows) == 1
    assert rows[0].number == 42
    assert rows[0].head_branch == info.branch
    assert rows[0].base_branch == "main"
    events = list(
        (await db_session.execute(select(Event).where(Event.type == GIT_PULL_REQUEST_OPENED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["number"] == 42
    assert events[0].payload["title_length"] == len("Правка")


async def test_git_status_reports_workspace_state(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Состояние рабочей копии видно агенту: ветка и список изменений."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote))
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    service = GitToolService(
        session_factory=session_factory,
        git=git,
        provider=FakeProvider(),
    )
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "README.md").write_text("основа изменена", encoding="utf-8")

    status = await GitStatusTool().execute({}, ctx)
    diff = await GitDiffTool().execute({"path": "README.md"}, ctx)
    log_result = await GitLogTool().execute({"limit": 5}, ctx)

    assert status.is_error is False, status.content
    assert "README.md" in status.content
    assert diff.is_error is False, diff.content
    assert "основа изменена" in diff.content
    assert log_result.is_error is False, log_result.content
    assert info.branch is not None
    assert info.branch in status.content


async def _sandbox_git(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    token: str | None = None,
) -> tuple[HostGitService, SandboxManagerImpl, Path, GitToolService, ToolRunContext]:
    """Настроенный репозиторий, песочница и сервис git для проверок границ."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote), token=token)
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    service = GitToolService(
        session_factory=session_factory,
        git=git,
        provider=FakeProvider(),
    )
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )
    return git, manager, tmp_path, service, ctx


async def test_tampered_git_file_is_rejected_by_read_tools(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Подменённый .git даёт git_metadata_tampered и для чтения, а не только для коммита."""

    _, manager, _, _, ctx = await _sandbox_git(
        db_session,
        session_factory,
        workspace_id=workspace_id,
        project_id=project_id,
        tmp_path=tmp_path,
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    git_file = workspace / ".git"
    git_file.unlink()
    git_file.mkdir()

    for tool in (GitStatusTool(), GitDiffTool(), GitLogTool()):
        result = await tool.execute({}, ctx)
        assert result.is_error is True
        assert result.error_code == "git_metadata_tampered"


async def test_push_rejects_branch_outside_sandbox(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Публикуется только ветка песочницы агента: ветка по умолчанию неприкосновенна."""

    _, _, _, service, ctx = await _sandbox_git(
        db_session,
        session_factory,
        workspace_id=workspace_id,
        project_id=project_id,
        tmp_path=tmp_path,
    )

    with pytest.raises(PushRejectedError) as failure:
        await service.push(ctx, branch="main")

    assert failure.value.code == "push_rejected"


async def test_open_pr_rejects_unknown_base_branch(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Ветка-приёмник должна существовать в зеркале: иначе публикация отклонена."""

    _, _, _, _, ctx = await _sandbox_git(
        db_session,
        session_factory,
        workspace_id=workspace_id,
        project_id=project_id,
        tmp_path=tmp_path,
        token="repo-token-value",
    )

    result = await GitOpenPrTool().execute({"title": "Правка", "base": "нет-такой-ветки"}, ctx)

    assert result.is_error is True
    assert result.error_code == "push_rejected"


async def test_git_output_is_redacted(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Вывод git проходит редакцию секретов: значение токена не попадает к агенту."""

    token = "repo-token-value"
    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(sandbox_root=sandbox_root, allow_local_repos=True)
    remote = await _make_remote(git, tmp_path)
    await _add_repository(
        db_session,
        project_id=project_id,
        url=str(remote),
        token=token,
    )
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    stub = StubGitService(stdout=f"remote: токен {token} принят\n")
    service = GitToolService(
        session_factory=session_factory,
        git=stub,
        provider=FakeProvider(),
    )
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )

    result = await GitStatusTool().execute({}, ctx)

    assert result.is_error is False, result.content
    assert token not in result.content
    assert "[REDACTED]" in result.content


async def test_git_error_text_is_redacted(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Текст ошибки git не раскрывает значение токена (D6, D8)."""

    token = "repo-token-value"
    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(sandbox_root=sandbox_root, allow_local_repos=True)
    remote = await _make_remote(git, tmp_path)
    await _add_repository(
        db_session,
        project_id=project_id,
        url=str(remote),
        token=token,
    )
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    stub = StubGitService(stderr=f"fatal: токен {token} отклонён\n", returncode=128)
    service = GitToolService(
        session_factory=session_factory,
        git=stub,
        provider=FakeProvider(),
    )
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )

    result = await GitStatusTool().execute({}, ctx)

    assert result.is_error is True
    assert result.error_code == "git_failed"
    assert token not in result.content


async def test_open_pr_in_step_creates_pull_request_artifact(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """PR, открытый в ходе шага задачи, становится артефактом вида `pull_request` (D9)."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote), token="repo-token")
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    service = GitToolService(session_factory=session_factory, git=git, provider=FakeProvider())

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_IN_PROGRESS,
        current_role="developer",
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="developer", status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()
    role_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(role_session)
    await db_session.flush()
    turn = AgentTurn(session_id=role_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    task_id, step_id = task.id, step.id

    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=role_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=manager, git=service),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "change.txt").write_text("правка", encoding="utf-8")
    await GitCommitTool().execute({"message": "Правка агента"}, ctx)

    result = await GitOpenPrTool().execute({"title": "Правка", "body": "Описание"}, ctx)

    assert result.is_error is False, result.content
    db_session.expire_all()
    artifacts = list((await db_session.execute(select(Artifact))).scalars().all())
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact.kind == ARTIFACT_PULL_REQUEST
    assert artifact.task_id == task_id
    assert artifact.step_id == step_id
    assert artifact.title == "Правка"
    assert artifact.url is not None
    assert artifact.url.endswith("/pull/42")
    assert artifact.metadata_["number"] == 42

    events = list(
        (await db_session.execute(select(Event).where(Event.type == "artifact.created")))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["kind"] == ARTIFACT_PULL_REQUEST
    assert events[0].payload["task_id"] == str(task_id)
    assert events[0].payload["step_id"] == str(step_id)


async def test_open_pr_outside_step_creates_no_artifact(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """PR основной сессии проекта к задаче не относится: артефакта нет (D9)."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote = await _make_remote(git, tmp_path)
    await _add_repository(db_session, project_id=project_id, url=str(remote), token="repo-token")
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=FakeDriver(),
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    service = GitToolService(session_factory=session_factory, git=git, provider=FakeProvider())
    ctx = await _context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        services=ToolServices(sandbox=manager, git=service),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "change.txt").write_text("правка", encoding="utf-8")
    await GitCommitTool().execute({"message": "Правка агента"}, ctx)

    result = await GitOpenPrTool().execute({"title": "Правка", "body": "Описание"}, ctx)

    assert result.is_error is False, result.content
    db_session.expire_all()
    assert list((await db_session.execute(select(PullRequest))).scalars().all())
    assert list((await db_session.execute(select(Artifact))).scalars().all()) == []
