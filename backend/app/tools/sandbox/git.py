"""Git-операции хоста: зеркало, рабочая копия, коммит и публикация (D6).

Все операции записи в git выполняет хост: контейнер видит зеркало только на чтение, поэтому
код агента не может изменить метаданные, конфигурацию и хуки репозитория. Токен
передаётся git через переменные окружения процесса, а не через аргументы (D6).
"""

from __future__ import annotations

import base64
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.core.crypto import decrypt_secret
from app.core.logging import get_logger
from app.tools.contracts import ToolsError
from app.tools.models import ProjectRepository
from app.tools.sandbox.driver import (
    CommandResult,
    CommandRunner,
    CommandTimeoutError,
    SubprocessCommandRunner,
)

log = get_logger(__name__)

# Таймаут команд git на хосте.
GIT_TIMEOUT_SECONDS = 120.0
# Имя пользователя в заголовке авторизации по провайдеру.
GITHUB_AUTH_USER = "x-access-token"
DEFAULT_AUTH_USER = "git"


class RepositoryNotConfiguredError(ToolsError):
    """Репозиторий проекта не настроен или настроен недопустимо."""

    status_code = 400
    code = "repository_not_configured"
    message = "Репозиторий проекта не настроен"


class GitMetadataTamperedError(ToolsError):
    """Метаданные рабочей копии подменены и не восстановлены."""

    status_code = 409
    code = "git_metadata_tampered"
    message = "Метаданные git рабочей копии подменены"


class PushRejectedError(ToolsError):
    """Публикация отклонена: база не предок вершины или удалённый репозиторий отказал."""

    status_code = 409
    code = "push_rejected"
    message = "Публикация ветки отклонена"


class GitCommandError(ToolsError):
    """Команда git завершилась ошибкой."""

    status_code = 500
    code = "git_failed"
    message = "Команда git завершилась ошибкой"


class GitNothingToCommitError(ToolsError):
    """В рабочей копии нет изменений для коммита."""

    status_code = 409
    code = "git_nothing_to_commit"
    message = "В рабочей копии нет изменений"


@dataclass(frozen=True, slots=True)
class RepositoryConfig:
    """Настройки репозитория проекта, нужные для операций хоста.

    `token` расшифровывается на месте использования и не попадает ни в аргументы
    команд, ни в журнал (D6, D8).
    """

    id: uuid.UUID
    project_id: uuid.UUID
    provider: str
    url: str
    default_branch: str
    token: str | None = None


@dataclass(frozen=True, slots=True)
class WorktreeInfo:
    """Рабочая копия песочницы: путь, ветка, зеркало и базовый коммит."""

    workspace_path: Path
    mirror_path: Path
    branch: str
    base_commit: str


def repository_aad(repository_id: uuid.UUID) -> str:
    """AAD связывает шифротекст токена с настройками репозитория."""

    return f"project_repository:{repository_id}"


def repository_config(row: ProjectRepository) -> RepositoryConfig:
    """Собирает настройки репозитория из записи: токен расшифровывается на месте."""

    token: str | None = None
    if row.encrypted_token:
        token = decrypt_secret(row.encrypted_token, aad=repository_aad(row.id))
    return RepositoryConfig(
        id=row.id,
        project_id=row.project_id,
        provider=row.provider,
        url=row.url,
        default_branch=row.default_branch,
        token=token,
    )


def _gitdir_path(content: str) -> Path | None:
    """Путь каталога worktree из содержимого файла `.git`."""

    prefix = "gitdir:"
    if not content.startswith(prefix):
        return None
    value = content[len(prefix) :].strip()
    if not value:
        return None
    return Path(value).resolve()


def sandbox_branch(session_id: uuid.UUID, turn_id: uuid.UUID) -> str:
    """Имя ветки песочницы: `agent/<session8>/<turn8>` (D6)."""

    return f"agent/{session_id.hex[:8]}/{turn_id.hex[:8]}"


def has_embedded_credentials(url: str) -> bool:
    """Адрес со встроенными креденшелами (`https://user:token@host/repo.git`) запрещён."""

    if "://" not in url:
        return False
    parsed = urlsplit(url)
    return parsed.password is not None


def is_local_url(url: str) -> bool:
    """Локальный адрес: путь или `file://`. Scp-подобный ssh-адрес — не локальный."""

    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https", "ssh", "git"):
        return False
    if parsed.scheme == "file":
        return True
    _, _, tail = url.partition("@")
    if "@" in url and ":" in tail:
        return False
    return True


class HostGitService:
    """Git-операции хоста: зеркало, рабочая копия, коммит и публикация (D6).

    Зеркало — bare-репозиторий `<sandbox_root>/repos/<project_id>.git`, рабочая копия —
    worktree этого зеркала. Ветка песочницы остаётся в зеркале после уборки: коммиты
    не теряются (D17).
    """

    def __init__(
        self,
        *,
        runner: CommandRunner | None = None,
        sandbox_root: Path,
        author_name: str = "berry-agent",
        author_email: str = "berry-agent@localhost",
        allow_local_repos: bool = False,
    ) -> None:
        self._runner: CommandRunner = runner or SubprocessCommandRunner()
        self._sandbox_root = Path(sandbox_root)
        self._author_name = author_name
        self._author_email = author_email
        self._allow_local_repos = allow_local_repos
        self._git = shutil.which("git") or "git"

    def mirror_path(self, project_id: uuid.UUID) -> Path:
        """Путь bare-зеркала репозитория проекта (D6)."""

        return self._sandbox_root / "repos" / f"{project_id}.git"

    def validate_remote(self, config: RepositoryConfig) -> None:
        """Проверяет адрес репозитория: без встроенных креденшелов и локальных путей."""

        if has_embedded_credentials(config.url):
            raise RepositoryNotConfiguredError(
                "Адрес репозитория не должен содержать встроенные креденшелы"
            )
        if is_local_url(config.url) and not self._allow_local_repos:
            raise RepositoryNotConfiguredError(
                "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS"
            )

    async def run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Низкоуровневый вызов git: используется сервисом git-тулзов (D3)."""

        command = [self._git, *args]
        try:
            return await self._runner.run(command, timeout_seconds=GIT_TIMEOUT_SECONDS, env=env)
        except CommandTimeoutError as exc:
            raise GitCommandError("Команда git не завершилась за отведённое время") from exc

    async def ensure_mirror(self, config: RepositoryConfig) -> Path:
        """Создаёт или обновляет bare-зеркало репозитория проекта."""

        self.validate_remote(config)
        mirror = self.mirror_path(config.project_id)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        env = self._auth_env(config)
        if not mirror.exists():
            # Bare-клон, а не --mirror: зеркало запрещает явный refspec при публикации,
            # а публикация должна идти в ветку агента, а не во все refs сразу (D6).
            result = await self.run_git(
                ["clone", "--bare", config.url, str(mirror)], cwd=mirror.parent, env=env
            )
            if result.returncode != 0:
                raise GitCommandError("Не удалось создать зеркало репозитория")
            log.info("sandbox.mirror_created", mirror=str(mirror))
            return mirror
        set_url = await self.run_git(
            ["-C", str(mirror), "remote", "set-url", "origin", config.url], cwd=mirror
        )
        if set_url.returncode != 0:
            raise GitCommandError("Не удалось обновить адрес зеркала")
        # Ветки песочницы в зеркале не удаляются: обновление без prune (D17).
        update = await self.run_git(
            ["-C", str(mirror), "fetch", "origin", "+refs/heads/*:refs/heads/*"],
            cwd=mirror,
            env=env,
        )
        if update.returncode != 0:
            raise GitCommandError("Не удалось обновить зеркало репозитория")
        return mirror

    async def prepare_worktree(
        self,
        *,
        config: RepositoryConfig,
        workspace: Path,
        branch: str,
    ) -> WorktreeInfo:
        """Готовит рабочую копию песочницы на ветке агента (D6)."""

        mirror = await self.ensure_mirror(config)
        if (workspace / ".git").is_file():
            base_commit = await self.merge_base(mirror, branch, config.default_branch)
            return WorktreeInfo(
                workspace_path=workspace,
                mirror_path=mirror,
                branch=branch,
                base_commit=base_commit,
            )
        workspace.parent.mkdir(parents=True, exist_ok=True)
        await self.run_git(["-C", str(mirror), "worktree", "prune"], cwd=mirror)
        result = await self.run_git(
            [
                "-C",
                str(mirror),
                "worktree",
                "add",
                "-b",
                branch,
                str(workspace),
                config.default_branch,
            ],
            cwd=mirror,
        )
        if result.returncode != 0:
            raise GitCommandError("Не удалось создать рабочую копию песочницы")
        base_commit = await self.rev_parse(mirror, config.default_branch)
        return WorktreeInfo(
            workspace_path=workspace,
            mirror_path=mirror,
            branch=branch,
            base_commit=base_commit,
        )

    async def rev_parse(self, repository: Path, revision: str) -> str:
        """Разрешает ревизию в хеш коммита."""

        result = await self.run_git(["-C", str(repository), "rev-parse", revision], cwd=repository)
        if result.returncode != 0:
            raise GitCommandError(f"Не удалось разрешить ревизию: {revision}")
        return result.stdout.decode("utf-8", errors="replace").strip()

    async def merge_base(self, repository: Path, first: str, second: str) -> str:
        """Общий предок двух ревизий: база ветки песочницы."""

        result = await self.run_git(
            ["-C", str(repository), "merge-base", first, second], cwd=repository
        )
        if result.returncode != 0:
            raise GitCommandError("Не удалось найти общий предок ревизий")
        return result.stdout.decode("utf-8", errors="replace").strip()

    async def commit_changes(self, *, workdir: Path, mirror: Path, message: str) -> str:
        """Коммитит изменения рабочей копии от имени агента (D6).

        Перед коммитом проверяется, что `<workdir>/.git` — обычный файл с ожидаемым
        содержимым: подмена восстанавливается, невосстановимая — отказом.
        """

        self.verify_git_file(workdir, mirror)
        add = await self.run_git(["-C", str(workdir), "add", "-A"], cwd=workdir)
        if add.returncode != 0:
            raise GitCommandError("Не удалось подготовить изменения к коммиту")
        commit = await self.run_git(
            ["-C", str(workdir), "commit", "-m", message], cwd=workdir, env=self._author_env()
        )
        if commit.returncode != 0:
            output = (commit.stdout + commit.stderr).decode("utf-8", errors="replace").lower()
            if "nothing to commit" in output or "nothing added" in output:
                raise GitNothingToCommitError("В рабочей копии нет изменений для коммита")
            raise GitCommandError("Не удалось закоммитить изменения")
        return await self.rev_parse(workdir, "HEAD")

    def verify_git_file(self, workdir: Path, mirror: Path) -> None:
        """Проверяет метаданные рабочей копии и восстанавливает подмену (D6).

        Ожидаемое содержимое `.git` — путь к каталогу worktree зеркала. Если файл
        подменён, хост ищет каталог worktree по зеркалу и восстанавливает содержимое;
        восстановить нельзя — отказ с кодом `git_metadata_tampered`.
        """

        git_file = workdir / ".git"
        admin_dir = self._find_worktree_admin_dir(workdir, mirror)
        if admin_dir is None:
            raise GitMetadataTamperedError(
                "Метаданные git рабочей копии не найдены в зеркале: коммит отменён"
            )
        expected = admin_dir.resolve()
        if git_file.is_file() and not git_file.is_symlink():
            current = git_file.read_text(encoding="utf-8", errors="replace").strip()
            if _gitdir_path(current) == expected:
                return
        try:
            if git_file.is_dir() and not git_file.is_symlink():
                raise OSError("путь .git занят каталогом")
            git_file.write_text(f"gitdir: {expected}\n", encoding="utf-8")
        except OSError as exc:
            raise GitMetadataTamperedError(
                "Не удалось восстановить метаданные git рабочей копии: коммит отменён"
            ) from exc
        log.warning("sandbox.git_metadata_restored", workspace=str(workdir))

    def _find_worktree_admin_dir(self, workdir: Path, mirror: Path) -> Path | None:
        """Каталог worktree зеркала, отвечающий за рабочую копию."""

        worktrees = mirror / "worktrees"
        if not worktrees.is_dir():
            return None
        expected = workdir.resolve() / ".git"
        for candidate in sorted(worktrees.iterdir()):
            pointer = candidate / "gitdir"
            if not pointer.is_file():
                continue
            text = pointer.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                continue
            if Path(text).resolve() == expected:
                return candidate
        return None

    async def publish_branch(
        self,
        *,
        mirror: Path,
        branch: str,
        base_commit: str,
        config: RepositoryConfig,
    ) -> None:
        """Публикует ветку песочницы из зеркала (D6).

        Публикация разрешена, только если базовый коммит — предок вершины ветки, и
        только в ветку агента: ветка по умолчанию не перезаписывается.
        """

        self.validate_remote(config)
        if branch == config.default_branch:
            raise PushRejectedError("Публикация в ветку по умолчанию запрещена")
        ancestor = await self.run_git(
            ["-C", str(mirror), "merge-base", "--is-ancestor", base_commit, branch],
            cwd=mirror,
        )
        if ancestor.returncode != 0:
            raise PushRejectedError(
                "Базовый коммит не является предком вершины ветки: публикация отклонена"
            )
        push = await self.run_git(
            ["-C", str(mirror), "push", "origin", f"{branch}:{branch}"],
            cwd=mirror,
            env=self._auth_env(config),
        )
        if push.returncode != 0:
            raise PushRejectedError("Удалённый репозиторий отклонил публикацию ветки")
        log.info("sandbox.branch_published", branch=branch)

    def _auth_env(self, config: RepositoryConfig) -> dict[str, str]:
        """Переменные окружения git: токен не попадает в аргументы (D6)."""

        env = {"GIT_TERMINAL_PROMPT": "0"}
        token = config.token
        if token:
            username = GITHUB_AUTH_USER if config.provider == "github" else DEFAULT_AUTH_USER
            credentials = base64.b64encode(f"{username}:{token}".encode()).decode()
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {credentials}"
        return env

    def _author_env(self) -> dict[str, str]:
        """Автор коммита из настроек: значения не являются секретами."""

        return {
            "GIT_AUTHOR_NAME": self._author_name,
            "GIT_AUTHOR_EMAIL": self._author_email,
            "GIT_COMMITTER_NAME": self._author_name,
            "GIT_COMMITTER_EMAIL": self._author_email,
        }
