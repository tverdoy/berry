"""Сервис git-тулзов v2: состояние, diff, журнал, выборочный коммит, публикация и upsert PR (D5)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.redaction import MASK, redact
from app.observability.metrics import record_pull_request as record_pull_request_metric
from app.tools.contracts import ToolResult, ToolRunContext
from app.tools.git.providers import GitProvider, GitProviderV2, build_git_provider, repository_slug
from app.tools.git.pull_requests import record_pull_request
from app.tools.models import ProjectRepository
from app.tools.sandbox.driver import SandboxUnavailableError
from app.tools.sandbox.git import (
    GitCommandError,
    HostGitService,
    PushRejectedError,
    RepositoryConfig,
    RepositoryNotConfiguredError,
    is_agent_owned_branch,
    is_protected_branch,
    repository_config,
    session_branch,
)

log = get_logger(__name__)

SessionFactory = Callable[[], AsyncSession]

DEFAULT_LOG_LIMIT = 20
MAX_LOG_LIMIT = 200
# Поддерживаются ветки v2 (`berry/*`) и legacy (`agent/*`).
SANDBOX_BRANCH_PREFIXES = ("berry/", "agent/")


@dataclass(frozen=True, slots=True)
class WorktreeContext:
    """Рабочая копия песочницы вместе с настройками репозитория."""

    config: RepositoryConfig
    workspace_path: Path
    mirror_path: Path
    branch: str
    base_commit: str


class GitToolService:
    """Сервис git-тулзов v2: персистентные ветки задач, выборочный коммит и мульти-провайдер PR."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        git: HostGitService,
        provider: GitProvider | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._git = git
        self._provider = provider
        self._settings = settings or get_settings()

    async def status(self, ctx: ToolRunContext) -> ToolResult:
        worktree = await self._worktree(ctx)
        output = await self._output(worktree, ["status", "--porcelain", "--branch"])
        return ToolResult(content=output or "Рабочая копия чистая")

    async def diff(
        self, ctx: ToolRunContext, *, path: str | None = None, cached: bool = False
    ) -> ToolResult:
        worktree = await self._worktree(ctx)
        args = ["diff"]
        if cached:
            args.append("--cached")
        if path:
            args.extend(["--", path])
        output = await self._output(worktree, args)
        return ToolResult(content=output or "Изменений нет")

    async def log(self, ctx: ToolRunContext, *, limit: int = DEFAULT_LOG_LIMIT) -> ToolResult:
        worktree = await self._worktree(ctx)
        count = max(1, min(int(limit), MAX_LOG_LIMIT))
        output = await self._output(
            worktree,
            ["log", f"--max-count={count}", "--date=short", "--pretty=format:%h %ad %an %s"],
        )
        return ToolResult(content=output or "Журнал коммитов пуст")

    async def commit(
        self,
        ctx: ToolRunContext,
        *,
        message: str,
        paths: Sequence[str] | None = None,
    ) -> ToolResult:
        """Коммит изменений (по `paths` или целиком) с обновлением `Task.head_commit_sha`."""

        worktree = await self._worktree(ctx)
        commit_sha = await self._git.commit_changes(
            workdir=worktree.workspace_path,
            mirror=worktree.mirror_path,
            message=message,
            paths=paths,
        )
        await self._update_task_head_commit(ctx, branch=worktree.branch, commit_sha=commit_sha)
        return ToolResult(content=f"Коммит создан: {commit_sha}")

    async def push(self, ctx: ToolRunContext, *, branch: str | None = None) -> ToolResult:
        """Публикация ветки агента в удалённый репозиторий с защитой защищённых веток (D5)."""

        worktree = await self._worktree(ctx)
        target = branch or worktree.branch
        self._require_sandbox_branch(target, default_branch=worktree.config.default_branch)
        await self._git.publish_branch(
            mirror=worktree.mirror_path,
            branch=target,
            base_commit=worktree.base_commit,
            config=worktree.config,
        )
        return ToolResult(content=f"Ветка опубликована: {target}")

    async def open_pr(
        self,
        ctx: ToolRunContext,
        *,
        title: str,
        body: str = "",
        base: str | None = None,
        draft: bool = False,
    ) -> ToolResult:
        """Публикация ветки и идемпотентный upsert pull request (D5)."""

        worktree = await self._worktree(ctx)
        base_branch = base or worktree.config.default_branch
        token = worktree.config.token
        if not token:
            raise RepositoryNotConfiguredError("Токен репозитория не настроен")
        self._require_sandbox_branch(worktree.branch, default_branch=worktree.config.default_branch)
        await self._require_branch(worktree.mirror_path, base_branch)
        await self._git.publish_branch(
            mirror=worktree.mirror_path,
            branch=worktree.branch,
            base_commit=worktree.base_commit,
            config=worktree.config,
        )
        repository = repository_slug(worktree.config.url)
        provider = self._resolve_provider(worktree.config)
        try:
            if isinstance(provider, GitProviderV2):
                ref = await provider.upsert_pull_request(
                    repository=repository,
                    head=worktree.branch,
                    base=base_branch,
                    title=title,
                    body=body,
                    token=token,
                    draft=draft,
                )
            else:
                ref = await provider.create_pull_request(
                    repository=repository,
                    head=worktree.branch,
                    base=base_branch,
                    title=title,
                    body=body,
                    token=token,
                )
        except Exception:
            record_pull_request_metric(result="error")
            raise
        await self._save_pull_request(
            ctx,
            provider=worktree.config.provider,
            repository=repository,
            number=ref.number,
            url=ref.url,
            title=ref.title,
            head_branch=ref.head_branch,
            base_branch=ref.base_branch,
            status=ref.status,
            ci_status=ref.ci_status,
            review_summary=ref.review_summary,
        )
        record_pull_request_metric(result="success")
        if ref.url:
            location = ref.url
        elif ref.number is not None:
            location = f"#{ref.number}"
        else:
            location = repository
        verb = "открыт" if ref.created else "обновлён"
        return ToolResult(
            content=(
                f"Pull request {verb}: {location} (ветка {ref.head_branch} -> {ref.base_branch})"
            )
        )

    def _resolve_provider(self, config: RepositoryConfig) -> GitProvider:
        if self._provider is not None:
            return self._provider
        return build_git_provider(config.provider, api_base_url=config.api_base_url)

    async def _update_task_head_commit(
        self, ctx: ToolRunContext, *, branch: str, commit_sha: str
    ) -> None:
        from app.agent.models import AgentSession
        from app.office.models import Task

        async with self._session_factory() as session:
            agent_session = await session.get(AgentSession, ctx.session_id)
            if agent_session is None or agent_session.task_id is None:
                return
            task = await session.get(Task, agent_session.task_id)
            if task is None:
                return
            task.git_branch = branch
            task.head_commit_sha = commit_sha
            await session.commit()

    async def _save_pull_request(
        self,
        ctx: ToolRunContext,
        *,
        provider: str,
        repository: str,
        number: int | None,
        url: str | None,
        title: str,
        head_branch: str,
        base_branch: str,
        status: str = "open",
        ci_status: str | None = None,
        review_summary: dict[str, object] | None = None,
    ) -> None:
        async with self._session_factory() as session:
            await record_pull_request(
                session,
                project_id=ctx.project_id,
                provider=provider,
                repository=repository,
                head_branch=head_branch,
                base_branch=base_branch,
                title=title,
                number=number,
                url=url,
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                workspace_id=ctx.workspace_id,
                status=status,
                ci_status=ci_status,
                review_summary=review_summary,
            )
            await session.commit()

    async def _worktree(self, ctx: ToolRunContext) -> WorktreeContext:
        config = await self._load_config(ctx)
        sandbox = ctx.services.sandbox
        if sandbox is None:
            raise SandboxUnavailableError("Песочница недоступна: нет рабочей копии")
        info = await sandbox.ensure(ctx)
        branch = info.branch or session_branch(ctx.session_id)
        base_commit = info.base_commit or ""
        mirror_path = self._git.mirror_path(ctx.project_id)
        workspace_path = Path(info.workspace_path)
        self._git.verify_git_file(workspace_path, mirror_path)
        return WorktreeContext(
            config=config,
            workspace_path=workspace_path,
            mirror_path=mirror_path,
            branch=branch,
            base_commit=base_commit,
        )

    async def _load_config(self, ctx: ToolRunContext) -> RepositoryConfig:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ProjectRepository).where(ProjectRepository.project_id == ctx.project_id)
                )
            ).scalar_one_or_none()
        if row is None:
            raise RepositoryNotConfiguredError("Репозиторий проекта не настроен")
        return repository_config(row)

    def _require_sandbox_branch(self, branch: str, *, default_branch: str | None = None) -> None:
        """Публикуются только ветки агента (`berry/*`, `agent/*`); защищённые заблокированы."""

        if is_protected_branch(branch, default_branch=default_branch) or not is_agent_owned_branch(
            branch
        ):
            raise PushRejectedError(
                "Публикуются только ветки агента (berry/*, agent/*); защищённые ветки заблокированы"
            )

    async def _require_branch(self, mirror_path: Path, branch: str) -> None:
        result = await self._git.run_git(
            [
                "-C",
                str(mirror_path),
                "show-ref",
                "--verify",
                "--quiet",
                "--",
                f"refs/heads/{branch}",
            ],
            cwd=mirror_path,
        )
        if result.returncode != 0:
            raise PushRejectedError(f"Ветка-приёмник не найдена в зеркале: {branch}")

    async def _output(self, worktree: WorktreeContext, args: list[str]) -> str:
        result = await self._git.run_git(
            ["-C", str(worktree.workspace_path), *args],
            cwd=worktree.workspace_path,
        )
        if result.returncode != 0:
            raise GitCommandError("Команда git завершилась ошибкой")
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if worktree.config.token:
            text = text.replace(worktree.config.token, MASK)
        return str(redact(text))
