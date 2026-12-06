"""Сервис git-тулзов: состояние, diff, журнал, коммит, публикация и PR (D3, D6, D7).

Сервис реализует протокол GitService поверх операций хоста (HostGitService),
настроек репозитория проекта и провайдера открытия pull request.

Все операции записи в git выполняет хост: контейнер песочницы видит зеркало только
на чтение, поэтому код агента не может изменить метаданные репозитория (D6).

Границы, которые сервис держит сам (ревью безопасности):

- перед любой командой git в рабочей копии проверяются метаданные: подменённый
  файл .git даёт git_metadata_tampered, а не чтение чужого репозитория хоста;
- публикуется только ветка песочницы агента (agent/<session8>/<turn8>);
- ветка-приёмник PR должна существовать в зеркале;
- вывод git проходит редакцию секретов до того, как попадёт к агенту (D6, D8).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.redaction import MASK, redact
from app.observability.metrics import record_pull_request as record_pull_request_metric
from app.tools.contracts import ToolResult, ToolRunContext
from app.tools.git.providers import GitProvider, repository_slug
from app.tools.git.pull_requests import record_pull_request
from app.tools.models import ProjectRepository
from app.tools.sandbox.driver import SandboxUnavailableError
from app.tools.sandbox.git import (
    GitCommandError,
    HostGitService,
    PushRejectedError,
    RepositoryConfig,
    RepositoryNotConfiguredError,
    repository_config,
    sandbox_branch,
)

log = get_logger(__name__)

# Фабрика сессии БД: сервис открывает короткие транзакции настроек и PR.
SessionFactory = Callable[[], AsyncSession]

# Число коммитов по умолчанию в журнале.
DEFAULT_LOG_LIMIT = 20
# Предел числа коммитов в журнале: больше не нужно модели.
MAX_LOG_LIMIT = 200
# Префикс ветки песочницы: публикуются только такие ветки (D6).
SANDBOX_BRANCH_PREFIX = "agent/"


@dataclass(frozen=True, slots=True)
class WorktreeContext:
    """Рабочая копия песочницы вместе с настройками репозитория."""

    config: RepositoryConfig
    workspace_path: Path
    mirror_path: Path
    branch: str
    base_commit: str


class GitToolService:
    """Сервис git-тулзов: операции хоста над рабочей копией песочницы.

    Репозиторий берётся из настроек проекта, токен расшифровывается на время
    операции и не попадает ни в аргументы команд, ни в логи, ни в ответы (D6, D8).
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        git: HostGitService,
        provider: GitProvider,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._git = git
        self._provider = provider
        self._settings = settings or get_settings()

    async def status(self, ctx: ToolRunContext) -> ToolResult:
        """Состояние рабочей копии: ветка и список изменений."""

        worktree = await self._worktree(ctx)
        output = await self._output(worktree, ["status", "--porcelain", "--branch"])
        return ToolResult(content=output or "Рабочая копия чистая")

    async def diff(
        self, ctx: ToolRunContext, *, path: str | None = None, cached: bool = False
    ) -> ToolResult:
        """Изменения рабочей копии: незакоммиченные или подготовленные к коммиту."""

        worktree = await self._worktree(ctx)
        args = ["diff"]
        if cached:
            args.append("--cached")
        if path:
            args.extend(["--", path])
        output = await self._output(worktree, args)
        return ToolResult(content=output or "Изменений нет")

    async def log(self, ctx: ToolRunContext, *, limit: int = DEFAULT_LOG_LIMIT) -> ToolResult:
        """Журнал коммитов ветки песочницы."""

        worktree = await self._worktree(ctx)
        count = max(1, min(int(limit), MAX_LOG_LIMIT))
        output = await self._output(
            worktree,
            ["log", f"--max-count={count}", "--date=short", "--pretty=format:%h %ad %an %s"],
        )
        return ToolResult(content=output or "Журнал коммитов пуст")

    async def commit(self, ctx: ToolRunContext, *, message: str) -> ToolResult:
        """Коммит всех изменений рабочей копии от имени агента (D6)."""

        worktree = await self._worktree(ctx)
        commit = await self._git.commit_changes(
            workdir=worktree.workspace_path,
            mirror=worktree.mirror_path,
            message=message,
        )
        return ToolResult(content=f"Коммит создан: {commit}")

    async def push(self, ctx: ToolRunContext, *, branch: str | None = None) -> ToolResult:
        """Публикация ветки песочницы в удалённый репозиторий (D6)."""

        worktree = await self._worktree(ctx)
        target = branch or worktree.branch
        self._require_sandbox_branch(target)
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
    ) -> ToolResult:
        """Публикация ветки и открытие pull request (D7)."""

        worktree = await self._worktree(ctx)
        base_branch = base or worktree.config.default_branch
        token = worktree.config.token
        if not token:
            raise RepositoryNotConfiguredError("Токен репозитория не настроен")
        self._require_sandbox_branch(worktree.branch)
        await self._require_branch(worktree.mirror_path, base_branch)
        await self._git.publish_branch(
            mirror=worktree.mirror_path,
            branch=worktree.branch,
            base_commit=worktree.base_commit,
            config=worktree.config,
        )
        repository = repository_slug(worktree.config.url)
        try:
            ref = await self._provider.create_pull_request(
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
        )
        record_pull_request_metric(result="success")
        if ref.url:
            location = ref.url
        elif ref.number is not None:
            location = f"#{ref.number}"
        else:
            location = repository
        return ToolResult(
            content=(
                f"Pull request открыт: {location} (ветка {ref.head_branch} -> {ref.base_branch})"
            )
        )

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
    ) -> None:
        """Сохраняет открытый PR и публикует событие аудита в одной транзакции."""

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
            )
            await session.commit()

    async def _worktree(self, ctx: ToolRunContext) -> WorktreeContext:
        """Настройки репозитория и рабочая копия песочницы.

        Без настроек репозитория git-тулзы отвечают repository_not_configured,
        без песочницы — sandbox_unavailable: рабочей копии нет.
        """

        config = await self._load_config(ctx)
        sandbox = ctx.services.sandbox
        if sandbox is None:
            raise SandboxUnavailableError("Песочница недоступна: нет рабочей копии")
        info = await sandbox.ensure(ctx)
        branch = info.branch or sandbox_branch(ctx.session_id, ctx.turn_id)
        base_commit = info.base_commit
        if not base_commit:
            raise RepositoryNotConfiguredError(
                "Рабочая копия не подготовлена: операция git невозможна"
            )
        mirror_path = self._git.mirror_path(ctx.project_id)
        workspace_path = Path(info.workspace_path)
        # Перед любой командой git проверяются метаданные рабочей копии: код агента
        # не должен направить хостовый git в чужой репозиторий хоста (D6).
        self._git.verify_git_file(workspace_path, mirror_path)
        return WorktreeContext(
            config=config,
            workspace_path=workspace_path,
            mirror_path=mirror_path,
            branch=branch,
            base_commit=base_commit,
        )

    async def _load_config(self, ctx: ToolRunContext) -> RepositoryConfig:
        """Настройки репозитория проекта с расшифрованным токеном (только на время операции)."""

        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ProjectRepository).where(ProjectRepository.project_id == ctx.project_id)
                )
            ).scalar_one_or_none()
        if row is None:
            raise RepositoryNotConfiguredError("Репозиторий проекта не настроен")
        return repository_config(row)

    def _require_sandbox_branch(self, branch: str) -> None:
        """Публикуется только ветка песочницы агента: ветка по умолчанию неприкосновенна."""

        if not branch.startswith(SANDBOX_BRANCH_PREFIX):
            raise PushRejectedError(
                "Публикуется только ветка песочницы агента (agent/<сессия>/<ход>)"
            )

    async def _require_branch(self, mirror_path: Path, branch: str) -> None:
        """Ветка-приёмник должна существовать в зеркале: иначе PR некуда открывать."""

        result = await self._git.run_git(
            ["-C", str(mirror_path), "rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=mirror_path,
        )
        if result.returncode != 0:
            raise PushRejectedError(f"Ветка-приёмник не найдена в зеркале: {branch}")

    async def _output(self, worktree: WorktreeContext, args: list[str]) -> str:
        """Вывод команды git в рабочей копии: секреты редактируются (D6)."""

        token = worktree.config.token
        result = await self._git.run_git(
            ["-C", str(worktree.workspace_path), *args],
            cwd=worktree.workspace_path,
        )
        stdout = self._mask(result.stdout.decode("utf-8", errors="replace"), token)
        stderr = self._mask(result.stderr.decode("utf-8", errors="replace"), token)
        if result.returncode != 0:
            raise GitCommandError(stderr or "Команда git завершилась ошибкой")
        return stdout.rstrip("\n")

    def _mask(self, text: str, token: str | None) -> str:
        """Редакция секретов в выводе git: значение токена и секреты по образцу (D6, D8)."""

        masked = text
        if token:
            masked = masked.replace(token, MASK)
        redacted = redact(masked)
        return redacted if isinstance(redacted, str) else masked
