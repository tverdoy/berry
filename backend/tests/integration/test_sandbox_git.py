"""Песочница на хосте: рабочая копия, коммит, публикация и отказы (D5, D6).

Проверки идут на локальном bare-репозитории: сеть и внешние сервисы не нужны.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_session
from app.core.config import Settings
from app.events.models import Event
from app.tools.contracts import (
    ExecResult,
    SandboxProcess,
    SandboxSpec,
    ToolRunContext,
)
from app.tools.events import SANDBOX_RUN_STARTED, SANDBOX_RUN_STOPPED
from app.tools.models import ProjectRepository, SandboxRun
from app.tools.sandbox.git import (
    GitMetadataTamperedError,
    HostGitService,
    PushRejectedError,
    repository_config,
)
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


async def _make_remote(git: HostGitService, root: Path) -> tuple[Path, str]:
    """Локальный bare-репозиторий с одним коммитом: возвращает путь и хеш коммита."""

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
    sha = await git.rev_parse(seed, "HEAD")
    return remote, sha


async def _prepare(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> tuple[ToolRunContext, str, str]:
    """Сессия, ход и настройки репозитория проекта."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return (
        ToolRunContext(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=agent_session.id,
            turn_id=turn.id,
            tool_call_id=uuid.uuid4(),
        ),
        agent_session.id.hex,
        turn.id.hex,
    )


async def test_worktree_is_created_on_sandbox_branch(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Рабочая копия создаётся на ветке агента с базовым коммитом ветки по умолчанию."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote, seed_sha = await _make_remote(git, tmp_path)
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url=str(remote),
            default_branch="main",
        )
    )
    await db_session.commit()
    ctx, session_hex, turn_hex = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )

    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )

    info = await manager.ensure(ctx)

    assert info.branch == f"agent/{session_hex[:8]}/{turn_hex[:8]}"
    assert info.base_commit == seed_sha
    workspace = Path(info.workspace_path)
    assert (workspace / ".git").is_file()
    assert "gitdir:" in (workspace / ".git").read_text(encoding="utf-8")
    assert (workspace / "README.md").read_text(encoding="utf-8") == "основа"
    run = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == info.id))
    ).scalar_one()
    assert run.status == "running"
    assert run.branch == info.branch
    events = list(
        (await db_session.execute(select(Event).where(Event.type == SANDBOX_RUN_STARTED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["entity_id"] == str(info.id)


async def test_commit_and_publish_branch(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Коммит идёт от имени агента, публикация переносит ветку в удалённый репозиторий."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote, _ = await _make_remote(git, tmp_path)
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url=str(remote),
            default_branch="main",
        )
    )
    await db_session.commit()
    ctx, _, _ = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )
    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    (workspace / "change.txt").write_text("правка", encoding="utf-8")

    sha = await git.commit_changes(
        workdir=workspace, mirror=_mirror(sandbox_root, project_id), message="Правка агента"
    )

    assert len(sha) == 40
    author = await git.run_git(
        ["-C", str(workspace), "log", "-1", "--format=%an <%ae>"], cwd=workspace
    )
    assert author.stdout.decode().strip() == "berry-agent <berry-agent@localhost>"

    row = (
        await db_session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one()
    config = repository_config(row)
    await git.publish_branch(
        mirror=_mirror(sandbox_root, project_id),
        branch=info.branch or "",
        base_commit=info.base_commit or "",
        config=config,
    )

    published = await git.rev_parse(remote, f"refs/heads/{info.branch}")
    assert published == sha
    base = await git.rev_parse(remote, "refs/heads/main")
    assert base != published


def _mirror(sandbox_root: Path, project_id: uuid.UUID) -> Path:
    """Зеркало песочницы: bare-репозиторий проекта в корне песочниц."""

    return sandbox_root / "repos" / f"{project_id}.git"


async def test_tampered_git_metadata_is_restored(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Подмена `.git` рабочей копии восстанавливается хостом перед коммитом."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote, _ = await _make_remote(git, tmp_path)
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url=str(remote),
            default_branch="main",
        )
    )
    await db_session.commit()
    ctx, _, _ = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )
    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    mirror = _mirror(sandbox_root, project_id)
    git_file = workspace / ".git"
    expected = git_file.read_text(encoding="utf-8")
    git_file.write_text("gitdir: /tmp/подмена\n", encoding="utf-8")
    (workspace / "file.txt").write_text("данные", encoding="utf-8")

    sha = await git.commit_changes(workdir=workspace, mirror=mirror, message="После подмены")

    assert len(sha) == 40
    assert git_file.read_text(encoding="utf-8") == expected


async def test_unrecoverable_git_metadata_is_rejected(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Если метаданные восстановить нельзя, коммит отклоняется."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote, _ = await _make_remote(git, tmp_path)
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url=str(remote),
            default_branch="main",
        )
    )
    await db_session.commit()
    ctx, _, _ = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )
    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    info = await manager.ensure(ctx)
    workspace = Path(info.workspace_path)
    git_file = workspace / ".git"
    git_file.unlink()
    git_file.mkdir()
    (workspace / "file.txt").write_text("данные", encoding="utf-8")

    with pytest.raises(GitMetadataTamperedError) as error:
        await git.commit_changes(
            workdir=workspace, mirror=_mirror(sandbox_root, project_id), message="Правка"
        )

    assert error.value.code == "git_metadata_tampered"


async def test_publish_is_rejected_when_base_is_not_ancestor(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Публикация отклоняется, если базовый коммит не предок вершины ветки."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(
        sandbox_root=sandbox_root,
        author_name="berry-agent",
        author_email="berry-agent@localhost",
        allow_local_repos=True,
    )
    remote, _ = await _make_remote(git, tmp_path)
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url=str(remote),
            default_branch="main",
        )
    )
    await db_session.commit()
    ctx, _, _ = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )
    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    info = await manager.ensure(ctx)
    mirror = _mirror(sandbox_root, project_id)
    row = (
        await db_session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one()
    config = repository_config(row)

    with pytest.raises(PushRejectedError) as error:
        await git.publish_branch(
            mirror=mirror,
            branch=config.default_branch,
            base_commit=info.base_commit or "",
            config=config,
        )

    assert error.value.code == "push_rejected"


async def test_stop_marks_sandbox_stopped(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Остановка песочницы переводит запись в stopped и публикует событие."""

    sandbox_root = tmp_path / "sandbox"
    git = HostGitService(sandbox_root=sandbox_root, allow_local_repos=True)
    driver = FakeDriver()
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=driver,
        git=git,
        settings=Settings(sandbox_root=str(sandbox_root), sandbox_image="alpine:3.20"),
    )
    ctx, _, _ = await _prepare(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        request_context=request_context,
    )

    info = await manager.ensure(ctx)
    await manager.stop("turn_completed")

    db_session.expire_all()
    run = (
        await db_session.execute(select(SandboxRun).where(SandboxRun.id == info.id))
    ).scalar_one()
    assert run.status == "stopped"
    assert run.reason == "turn_completed"
    assert driver.stopped == [info.container_name]
    events = list(
        (await db_session.execute(select(Event).where(Event.type == SANDBOX_RUN_STOPPED)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload["reason"] == "turn_completed"
