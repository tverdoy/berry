"""Git-операции хоста v2: персистентные ветки, bundle-обмен, advisory-lock и защита SSRF/CLI (D5).

Ключевые гарантии v2:
- Персистентная ветка задачи `berry/task-<short_id>` (или `berry/task-<short_id>/<node_key>`
  для параллельных ветвей DAG, `berry/session-<short_id>` для интерактивной сессии):
  разработчик, тестировщик и rework работают на одной ветке без потери коммитов.
- Ограниченный потоковый обмен `git bundle` (`BERRY_GIT_MAX_BUNDLE_BYTES`,
  `transfer.fsckObjects=true`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`).
- Сериализация операций над bare-зеркалом per-project блокировкой (`asyncio.Lock` +
  `pg_advisory_lock(hashtext(...))` при наличии `session_factory`).
- Строгая валидация URL (без `-`, `ext::`, встроенных кредов, SSRF) и имён веток
  (`validate_branch_name` + `git check-ref-format`), `--` перед позиционными аргументами.
- Скоупированный заголовок `http.<origin>.extraHeader`, `http.followRedirects=false` и
  опциональный `http.proxy` через Berry Egress Proxy.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import shutil
import tarfile
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import decrypt_secret
from app.core.logging import get_logger
from app.tools.contracts import (
    GIT_PROVIDER_GITEA,
    GIT_PROVIDER_GITHUB,
    GIT_PROVIDER_GITLAB,
    ToolsError,
)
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
GITLAB_AUTH_USER = "oauth2"
DEFAULT_AUTH_USER = "git"

# Префиксы защищённых веток, публикация в которые заблокирована системно (D5, D7).
PROTECTED_BRANCH_EXACT = frozenset({"trunk", "main", "master"})
PROTECTED_BRANCH_PREFIXES = ("release/",)
WIP_REF_PREFIX = "refs/berry/wip/"
WIP_TARBALL_PREFIX = "tarball:"
WIP_MAX_TARBALL_BYTES = 32 * 1024 * 1024

# Безопасные символы имени узла DAG в имени ветки.
_NODE_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
# Запрещённые символы и последовательности в имени ветки git (`git-check-ref-format`).
_BRANCH_FORBIDDEN_CHARS = re.compile(r"[\x00-\x1f\x7f ~^:?*\[\\]")

# In-process блокировки bare-зеркал по project_id (дополняются pg_advisory_lock).
_PROJECT_MIRROR_LOCKS: dict[uuid.UUID, asyncio.Lock] = {}


class RepositoryNotConfiguredError(ToolsError):
    """Репозиторий проекта не настроен или настроен недопустимо."""

    status_code = 400
    code = "repository_not_configured"
    message = "Репозиторий проекта не настроен"


class GitMetadataTamperedError(ToolsError):
    """Метаданные рабочей копии или входящий bundle подменены/повреждены."""

    status_code = 409
    code = "git_metadata_tampered"
    message = "Метаданные git рабочей копии подменены"


class PushRejectedError(ToolsError):
    """Публикация отклонена: защищённая ветка, нарушен предок или удалённый сервер отказал."""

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
    """Настройки репозитория проекта, нужные для операций хоста (v2, D5)."""

    id: uuid.UUID
    project_id: uuid.UUID
    provider: str
    url: str
    default_branch: str
    token: str | None = None
    api_base_url: str | None = None
    webhook_secret: str | None = None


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


def webhook_secret_aad(repository_id: uuid.UUID) -> str:
    """AAD связывает шифротекст секрета вебхука с настройками репозитория."""

    return f"project_repository:{repository_id}:webhook_secret"


def repository_config(row: ProjectRepository) -> RepositoryConfig:
    """Собирает настройки репозитория из записи: секреты расшифровываются на месте."""

    token: str | None = None
    if row.encrypted_token:
        token = decrypt_secret(row.encrypted_token, aad=repository_aad(row.id))
    webhook_secret: str | None = None
    if row.webhook_secret_encrypted:
        webhook_secret = decrypt_secret(
            row.webhook_secret_encrypted, aad=webhook_secret_aad(row.id)
        )
    return RepositoryConfig(
        id=row.id,
        project_id=row.project_id,
        provider=row.provider,
        url=row.url,
        default_branch=row.default_branch,
        token=token,
        api_base_url=row.api_base_url,
        webhook_secret=webhook_secret,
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


def task_branch(task_id: uuid.UUID, *, node_key: str | None = None) -> str:
    """Персистентное имя ветки задачи `berry/task-<short_id>` (или подветка узла DAG)."""

    base = f"berry/task-{task_id.hex[:8]}"
    if not node_key:
        return base
    safe_node = _NODE_KEY_UNSAFE.sub("-", node_key.strip()).strip(".-/")[:48]
    if not safe_node:
        return base
    return f"{base}/{safe_node}"


def session_branch(session_id: uuid.UUID) -> str:
    """Персистентное имя ветки интерактивной сессии `berry/session-<short_id>`."""

    return f"berry/session-{session_id.hex[:8]}"


def wip_ref_name(turn_id: uuid.UUID) -> str:
    """Detached-ссылка WIP-снимка незакоммиченных правок хода в bare-зеркале (D2)."""

    return f"{WIP_REF_PREFIX}{turn_id.hex}"


def wip_tarball_path(sandbox_root: Path, turn_id: uuid.UUID) -> Path:
    """Путь к архиву WIP-снимка при отсутствии git-репозитория в проекте (D2)."""

    return sandbox_root / "wip" / f"{turn_id.hex}.tar.gz"


def snapshot_wip_tarball(
    workspace: Path,
    *,
    sandbox_root: Path,
    turn_id: uuid.UUID,
    max_bytes: int = WIP_MAX_TARBALL_BYTES,
) -> str | None:
    """Сохраняет файлы рабочей копии без git в ограниченный `.tar.gz` для durable suspend."""

    if not workspace.is_dir():
        return None
    entries = [p for p in workspace.iterdir() if p.name != ".berry-sandbox-workspace"]
    if not entries:
        return None
    target = wip_tarball_path(sandbox_root, turn_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".tmp")
    root_resolved = workspace.resolve()
    total_size = 0
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tar:
            for item in sorted(workspace.rglob("*")):
                if item.name == ".berry-sandbox-workspace":
                    continue
                if item.is_symlink():
                    # Симлинки за пределы рабочей копии пропускаются.
                    resolved = item.resolve()
                    try:
                        resolved.relative_to(root_resolved)
                    except ValueError:
                        continue
                if item.is_file() and not item.is_symlink():
                    total_size += item.stat().st_size
                    if total_size > max_bytes:
                        raise GitCommandError(
                            f"Размер WIP-снимка без репозитория превысил лимит {max_bytes} байт"
                        )
                rel = item.relative_to(workspace)
                tar.add(item, arcname=rel.as_posix(), recursive=False)
        if tmp_path.stat().st_size > max_bytes:
            raise GitCommandError(
                f"Размер WIP-архива без репозитория превысил лимит {max_bytes} байт"
            )
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return f"{WIP_TARBALL_PREFIX}{turn_id.hex}"


def restore_wip_tarball(workspace: Path, *, sandbox_root: Path, wip_ref: str) -> bool:
    """Восстанавливает файлы рабочей копии без git из `.tar.gz` WIP-снимка (D2)."""

    if not wip_ref.startswith(WIP_TARBALL_PREFIX):
        return False
    token = wip_ref[len(WIP_TARBALL_PREFIX) :].strip()
    if not token or not token.isalnum():
        return False
    source = sandbox_root / "wip" / f"{token}.tar.gz"
    if not source.is_file() or source.is_symlink():
        return False
    workspace.mkdir(parents=True, exist_ok=True)
    root_resolved = workspace.resolve()
    with tarfile.open(source, mode="r:gz") as tar:
        for member in tar.getmembers():
            member_path = (root_resolved / member.name).resolve()
            try:
                member_path.relative_to(root_resolved)
            except ValueError:
                continue
            if member.issym() or member.islnk():
                continue
            tar.extract(member, path=root_resolved, set_attrs=False)
    return True


def delete_wip_tarball(*, sandbox_root: Path, wip_ref: str) -> None:
    """Удаляет `.tar.gz` WIP-снимок после завершения или отмены хода."""

    if not wip_ref.startswith(WIP_TARBALL_PREFIX):
        return
    token = wip_ref[len(WIP_TARBALL_PREFIX) :].strip()
    if not token or not token.isalnum():
        return
    (sandbox_root / "wip" / f"{token}.tar.gz").unlink(missing_ok=True)


def sandbox_branch(session_id: uuid.UUID, turn_id: uuid.UUID) -> str:
    """Legacy-имя ветки песочницы `agent/<session8>/<turn8>` (совместимость со старыми тестами)."""

    return f"agent/{session_id.hex[:8]}/{turn_id.hex[:8]}"


def is_protected_branch(branch: str, *, default_branch: str | None = None) -> bool:
    """Возвращает True, если ветка защищена и публикация в неё системно запрещена."""

    normalized = branch.strip()
    if not normalized:
        return True
    if default_branch and normalized == default_branch.strip():
        return True
    if normalized in PROTECTED_BRANCH_EXACT:
        return True
    return any(normalized.startswith(prefix) for prefix in PROTECTED_BRANCH_PREFIXES)


def is_agent_owned_branch(branch: str) -> bool:
    """Возвращает True для веток, принадлежащих задачам/сессиям агента (`berry/*` или `agent/*`)."""

    return branch.startswith(("berry/", "agent/"))


def validate_branch_name(branch: str) -> str:
    """Проверяет имя ветки git против инъекций и нарушений `git check-ref-format`."""

    cleaned = branch.strip()
    if not cleaned:
        raise ValueError("Имя ветки не может быть пустым")
    if cleaned.startswith("-") or cleaned.startswith("/") or cleaned.endswith("/"):
        raise ValueError("Имя ветки не может начинаться с '-' или '/'")
    if cleaned.endswith(".") or cleaned.endswith(".lock") or cleaned == "@":
        raise ValueError("Недопустимое окончание имени ветки")
    if ".." in cleaned or "//" in cleaned or "@{" in cleaned:
        raise ValueError("Недопустимая последовательность символов в имени ветки")
    if _BRANCH_FORBIDDEN_CHARS.search(cleaned):
        raise ValueError("Имя ветки содержит недопустимые символы")
    for part in cleaned.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            raise ValueError("Недопустимый сегмент в имени ветки")
    return cleaned


def has_embedded_credentials(url: str) -> bool:
    """Адрес со встроенными креденшелами (`https://user:token@host/repo.git`) запрещён."""

    if "://" not in url:
        return False
    parsed = urlsplit(url)
    return parsed.password is not None


def has_dangerous_git_url_syntax(url: str) -> bool:
    """Запрещает CLI-инъекции (`-`, `--upload-pack`), `ext::` и управляющие символы в URL git."""

    stripped = url.strip()
    if not stripped:
        return True
    if stripped.startswith("-"):
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return True
    lower = stripped.lower()
    if lower.startswith("ext::") or "::" in lower.split("/", 1)[0]:
        return True
    return False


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


def _http_origin(url: str) -> str | None:
    """Выделяет origin (`https://host[:port]`) для скоупинга `http.<origin>.extraHeader`."""

    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        return f"{parsed.scheme}://{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}"


def _auth_username(provider: str) -> str:
    if provider == GIT_PROVIDER_GITHUB:
        return GITHUB_AUTH_USER
    if provider == GIT_PROVIDER_GITLAB:
        return GITLAB_AUTH_USER
    if provider == GIT_PROVIDER_GITEA:
        return DEFAULT_AUTH_USER
    return DEFAULT_AUTH_USER


def _mirror_lock_for(project_id: uuid.UUID) -> asyncio.Lock:
    lock = _PROJECT_MIRROR_LOCKS.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _PROJECT_MIRROR_LOCKS[project_id] = lock
    return lock


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _check_regular_bundle_size(bundle_path: Path, limit: int) -> int:
    """Синхронно проверяет, что bundle — обычный файл (не симлинк) в пределах лимита байт."""

    if not bundle_path.is_file() or bundle_path.is_symlink():
        raise GitMetadataTamperedError("Файл git bundle отсутствует или является симлинком")
    size = bundle_path.stat().st_size
    if size > limit:
        raise GitCommandError(f"Входящий git bundle ({size} байт) превысил лимит {limit} байт")
    return size


def _check_exported_bundle_size(dest_path: Path, limit: int) -> None:
    """Синхронно проверяет размер экспортированного bundle и удаляет его при превышении."""

    size = dest_path.stat().st_size
    if size > limit:
        dest_path.unlink(missing_ok=True)
        raise GitCommandError(f"Размер git bundle ({size} байт) превысил лимит {limit} байт")


class HostGitService:
    """Git-операции хоста v2: зеркало, рабочая копия, bundle-обмен, коммит и публикация (D5)."""

    def __init__(
        self,
        *,
        runner: CommandRunner | None = None,
        sandbox_root: Path,
        author_name: str = "berry-agent",
        author_email: str = "berry-agent@localhost",
        allow_local_repos: bool = False,
        egress_proxy_url: str | None = None,
        session_factory: Callable[[], AsyncSession] | None = None,
        max_bundle_bytes: int | None = None,
    ) -> None:
        settings = get_settings()
        self._runner: CommandRunner = runner or SubprocessCommandRunner()
        self._sandbox_root = Path(sandbox_root)
        self._author_name = author_name
        self._author_email = author_email
        self._allow_local_repos = allow_local_repos
        self._egress_proxy_url = (
            egress_proxy_url if egress_proxy_url is not None else settings.sandbox_egress_proxy_url
        )
        self._session_factory = session_factory
        self._max_bundle_bytes = (
            max_bundle_bytes if max_bundle_bytes is not None else settings.git_max_bundle_bytes
        )
        self._git = shutil.which("git") or "git"

    def mirror_path(self, project_id: uuid.UUID) -> Path:
        """Путь bare-зеркала репозитория проекта (D5, D6)."""

        return self._sandbox_root / "repos" / f"{project_id}.git"

    @asynccontextmanager
    async def mirror_lock(self, project_id: uuid.UUID) -> AsyncIterator[None]:
        """Сериализует операции над bare-зеркалом (`asyncio.Lock` + `pg_advisory_lock`)."""

        async with _mirror_lock_for(project_id):
            if self._session_factory is None:
                yield
                return
            lock_key = f"berry:git:{project_id}"
            session = self._session_factory()
            locked = False
            try:
                await session.execute(
                    text("SELECT pg_advisory_lock(hashtext(:key))"), {"key": lock_key}
                )
                locked = True
                yield
            finally:
                if locked:
                    with contextlib.suppress(Exception):
                        await session.execute(
                            text("SELECT pg_advisory_unlock(hashtext(:key))"),
                            {"key": lock_key},
                        )
                        await session.commit()
                with contextlib.suppress(Exception):
                    await session.close()

    def validate_remote(self, config: RepositoryConfig) -> None:
        """Проверяет адрес и ветку репозитория против CLI-инъекций, кредов и локальных путей."""

        if has_dangerous_git_url_syntax(config.url):
            raise RepositoryNotConfiguredError(
                "Адрес репозитория содержит недопустимый синтаксис git"
            )
        if has_embedded_credentials(config.url):
            raise RepositoryNotConfiguredError(
                "Адрес репозитория не должен содержать встроенные креденшелы"
            )
        if is_local_url(config.url) and not self._allow_local_repos:
            raise RepositoryNotConfiguredError(
                "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS"
            )
        try:
            validate_branch_name(config.default_branch)
        except ValueError as exc:
            raise RepositoryNotConfiguredError(str(exc)) from exc

    async def check_ref_format(self, branch: str) -> None:
        """Дополнительная проверка имени ветки через `git check-ref-format --branch`."""

        try:
            validate_branch_name(branch)
        except ValueError as exc:
            raise GitCommandError(str(exc)) from exc
        result = await self.run_git(
            ["check-ref-format", "--branch", branch], cwd=self._sandbox_root
        )
        if result.returncode != 0:
            raise GitCommandError(f"Недопустимое имя ветки git: {branch}")

    async def run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Низкоуровневый вызов git с отключёнными хуками и fsmonitor."""

        command = [
            self._git,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            *args,
        ]
        try:
            return await self._runner.run(command, timeout_seconds=GIT_TIMEOUT_SECONDS, env=env)
        except CommandTimeoutError as exc:
            raise GitCommandError("Команда git не завершилась за отведённое время") from exc

    async def _branch_exists(self, repository: Path, branch: str) -> bool:
        result = await self.run_git(
            [
                "-C",
                str(repository),
                "show-ref",
                "--verify",
                "--quiet",
                "--",
                f"refs/heads/{branch}",
            ],
            cwd=repository,
        )
        return result.returncode == 0

    async def _is_empty_repo(self, repository: Path) -> bool:
        result = await self.run_git(
            ["-C", str(repository), "rev-list", "--max-count=1", "--all"],
            cwd=repository,
        )
        return result.returncode != 0 or not result.stdout.strip()

    async def ensure_mirror(self, config: RepositoryConfig) -> Path:
        """Создаёт или обновляет bare-зеркало проекта под проектной блокировкой (D5)."""

        self.validate_remote(config)
        async with self.mirror_lock(config.project_id):
            return await self._ensure_mirror_locked(config)

    async def _ensure_mirror_locked(self, config: RepositoryConfig) -> Path:
        mirror = self.mirror_path(config.project_id)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        env = self._auth_env(config)
        if not mirror.exists():
            result = await self.run_git(
                ["clone", "--bare", "--", config.url, str(mirror)],
                cwd=mirror.parent,
                env=env,
            )
            if result.returncode != 0:
                raise GitCommandError("Не удалось создать зеркало репозитория")
            log.info("sandbox.mirror_created", mirror=str(mirror))
            return mirror
        set_url = await self.run_git(
            ["-C", str(mirror), "remote", "set-url", "origin", "--", config.url],
            cwd=mirror,
        )
        if set_url.returncode != 0:
            raise GitCommandError("Не удалось обновить адрес зеркала")
        # Обновляем refs/remotes/origin/*, не перезаписывая локальные berry/* и agent/*.
        fetch = await self.run_git(
            [
                "-C",
                str(mirror),
                "fetch",
                "origin",
                "--",
                "+refs/heads/*:refs/remotes/origin/*",
            ],
            cwd=mirror,
            env=env,
        )
        if fetch.returncode != 0:
            raise GitCommandError("Не удалось обновить зеркало репозитория")
        # Проецируем удалённые не-агентские ветки (включая default_branch) в refs/heads/*,
        # сохраняя локальные коммиты на ветках berry/* и agent/*.
        remote_refs = await self.run_git(
            [
                "-C",
                str(mirror),
                "for-each-ref",
                "--format=%(refname:lstrip=3) %(objectname)",
                "refs/remotes/origin",
            ],
            cwd=mirror,
        )
        if remote_refs.returncode == 0:
            for line in remote_refs.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.strip().split(" ", 1)
                if len(parts) != 2:
                    continue
                ref_branch, sha = parts
                if not ref_branch or ref_branch == "HEAD" or is_agent_owned_branch(ref_branch):
                    continue
                await self.run_git(
                    ["-C", str(mirror), "update-ref", f"refs/heads/{ref_branch}", sha],
                    cwd=mirror,
                )
        return mirror

    async def prepare_worktree(
        self,
        *,
        config: RepositoryConfig,
        workspace: Path,
        branch: str,
    ) -> WorktreeInfo:
        """Готовит рабочую копию песочницы на персистентной ветке задачи/сессии (D5)."""

        self.validate_remote(config)
        validate_branch_name(branch)
        async with self.mirror_lock(config.project_id):
            mirror = await self._ensure_mirror_locked(config)
            if (workspace / ".git").is_file():
                base_commit = await self._safe_base_commit(mirror, branch, config.default_branch)
                return WorktreeInfo(
                    workspace_path=workspace,
                    mirror_path=mirror,
                    branch=branch,
                    base_commit=base_commit,
                )
            workspace.parent.mkdir(parents=True, exist_ok=True)
            await self.run_git(["-C", str(mirror), "worktree", "prune"], cwd=mirror)

            if await self._branch_exists(mirror, branch):
                # Персистентная ветка уже существует (передача developer -> tester -> rework):
                # снимаем возможную устаревшую привязку старого worktree и открываем ту же ветку.
                result = await self.run_git(
                    ["-C", str(mirror), "worktree", "add", "--force", "--", str(workspace), branch],
                    cwd=mirror,
                )
                if result.returncode != 0:
                    raise GitCommandError("Не удалось открыть рабочую копию существующей ветки")
                base_commit = await self._safe_base_commit(mirror, branch, config.default_branch)
                return WorktreeInfo(
                    workspace_path=workspace,
                    mirror_path=mirror,
                    branch=branch,
                    base_commit=base_commit,
                )

            if await self._is_empty_repo(mirror) or not await self._branch_exists(
                mirror, config.default_branch
            ):
                # Поддержка пустого репозитория (совместимо со всеми версиями git >= 2.28):
                # инициализируем рабочую копию на ветке без базового коммита и связываем с mirror.
                _ensure_dir(workspace)
                init_res = await self.run_git(
                    ["init", "-b", branch, "--", str(workspace)],
                    cwd=workspace.parent,
                )
                if init_res.returncode != 0:
                    raise GitCommandError("Не удалось создать рабочую копию в пустом репозитории")
                await self.run_git(
                    ["-C", str(workspace), "remote", "add", "origin", "--", str(mirror)],
                    cwd=workspace,
                )
                return WorktreeInfo(
                    workspace_path=workspace,
                    mirror_path=mirror,
                    branch=branch,
                    base_commit="",
                )

            result = await self.run_git(
                [
                    "-C",
                    str(mirror),
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    "--",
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

    async def _safe_base_commit(self, mirror: Path, branch: str, default_branch: str) -> str:
        """Находит базовый коммит ветки; для пустого репозитория возвращает пустую строку."""

        if await self._is_empty_repo(mirror):
            return ""
        if await self._branch_exists(mirror, default_branch):
            if await self._branch_exists(mirror, branch):
                res = await self.run_git(
                    ["-C", str(mirror), "merge-base", "--", branch, default_branch],
                    cwd=mirror,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.decode("utf-8", errors="replace").strip()
            return await self.rev_parse(mirror, default_branch)
        if await self._branch_exists(mirror, branch):
            return await self.rev_parse(mirror, branch)
        return ""

    async def export_branch_bundle(
        self,
        *,
        project_id: uuid.UUID,
        branch: str,
        dest_path: Path,
        max_bytes: int | None = None,
    ) -> Path | None:
        """Экспортирует ветку зеркала в ограниченный `git bundle` на диске (без буферизации в RAM).

        Для пустого репозитория без коммитов возвращает `None`.
        """

        limit = max_bytes if max_bytes is not None else self._max_bundle_bytes
        validate_branch_name(branch)
        async with self.mirror_lock(project_id):
            mirror = self.mirror_path(project_id)
            if not mirror.exists() or await self._is_empty_repo(mirror):
                return None
            if not await self._branch_exists(mirror, branch):
                return None
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            result = await self.run_git(
                [
                    "-C",
                    str(mirror),
                    "bundle",
                    "create",
                    str(dest_path),
                    f"refs/heads/{branch}",
                ],
                cwd=mirror,
            )
            if result.returncode != 0:
                raise GitCommandError("Не удалось создать git bundle для передачи в песочницу")
            _check_exported_bundle_size(dest_path, limit)
            return dest_path

    async def import_branch_bundle(
        self,
        *,
        project_id: uuid.UUID,
        bundle_path: Path,
        branch: str,
        expected_base_commit: str | None = None,
        max_bytes: int | None = None,
    ) -> str:
        """Безопасно импортирует `git bundle` из песочницы в bare-зеркало с `fsck` и проверкой.

        Хост никогда не обращается к `/workspace/.git` контейнера: проверяются размер,
        целостность `transfer.fsckObjects=true`, предок `expected_base_commit`, и только затем
        атомарно обновляется `refs/heads/{branch}`.
        """

        limit = max_bytes if max_bytes is not None else self._max_bundle_bytes
        validate_branch_name(branch)
        _check_regular_bundle_size(bundle_path, limit)

        async with self.mirror_lock(project_id):
            mirror = self.mirror_path(project_id)
            if not mirror.exists():
                raise RepositoryNotConfiguredError("Bare-зеркало репозитория не инициализировано")

            verify = await self.run_git(
                [
                    "-C",
                    str(mirror),
                    "-c",
                    "transfer.fsckObjects=true",
                    "bundle",
                    "verify",
                    "--",
                    str(bundle_path),
                ],
                cwd=mirror,
            )
            if verify.returncode != 0:
                raise GitMetadataTamperedError(
                    "Входящий git bundle не прошёл проверку целостности (fsck/verify)"
                )

            staging_ref = f"refs/berry/staging/{uuid.uuid4().hex}"
            try:
                fetch = await self.run_git(
                    [
                        "-C",
                        str(mirror),
                        "-c",
                        "transfer.fsckObjects=true",
                        "-c",
                        "fetch.fsckObjects=true",
                        "fetch",
                        "--no-tags",
                        str(bundle_path),
                        f"+refs/heads/{branch}:{staging_ref}",
                    ],
                    cwd=mirror,
                )
                if fetch.returncode != 0:
                    raise GitMetadataTamperedError(
                        "Не удалось безопасно распаковать git bundle в bare-зеркало"
                    )
                new_sha = await self.rev_parse(mirror, staging_ref)
                if expected_base_commit:
                    ancestor = await self.run_git(
                        [
                            "-C",
                            str(mirror),
                            "merge-base",
                            "--is-ancestor",
                            expected_base_commit,
                            new_sha,
                        ],
                        cwd=mirror,
                    )
                    if ancestor.returncode != 0:
                        raise GitMetadataTamperedError(
                            "История входящего git bundle не содержит базовый коммит ветки"
                        )
                update_ref = await self.run_git(
                    ["-C", str(mirror), "update-ref", f"refs/heads/{branch}", new_sha],
                    cwd=mirror,
                )
                if update_ref.returncode != 0:
                    raise GitCommandError("Не удалось обновить ссылку ветки в зеркале")
                return new_sha
            finally:
                await self.run_git(
                    ["-C", str(mirror), "update-ref", "-d", staging_ref],
                    cwd=mirror,
                )

    async def rev_parse(self, repository: Path, revision: str) -> str:
        """Разрешает ревизию в хеш коммита."""

        result = await self.run_git(
            ["-C", str(repository), "rev-parse", "--verify", revision], cwd=repository
        )
        if result.returncode != 0:
            raise GitCommandError(f"Не удалось разрешить ревизию: {revision}")
        return result.stdout.decode("utf-8", errors="replace").strip()

    async def merge_base(self, repository: Path, first: str, second: str) -> str:
        """Общий предок двух ревизий: база ветки песочницы."""

        result = await self.run_git(
            ["-C", str(repository), "merge-base", "--", first, second], cwd=repository
        )
        if result.returncode != 0:
            raise GitCommandError("Не удалось найти общий предок ревизий")
        return result.stdout.decode("utf-8", errors="replace").strip()

    async def commit_changes(
        self,
        *,
        workdir: Path,
        mirror: Path,
        message: str,
        paths: Sequence[str] | None = None,
    ) -> str:
        """Коммитит изменения рабочей копии от имени агента с `--no-verify` и выборочными путями."""

        self.verify_git_file(workdir, mirror)
        if paths:
            clean_paths = [p for p in paths if p and not p.startswith("-")]
            if not clean_paths:
                raise GitCommandError("Список путей для коммита не содержит валидных путей")
            add = await self.run_git(["-C", str(workdir), "add", "--", *clean_paths], cwd=workdir)
        else:
            add = await self.run_git(["-C", str(workdir), "add", "-A"], cwd=workdir)
        if add.returncode != 0:
            raise GitCommandError("Не удалось подготовить изменения к коммиту")
        commit = await self.run_git(
            ["-C", str(workdir), "commit", "--no-verify", "-m", message],
            cwd=workdir,
            env=self._author_env(),
        )
        if commit.returncode != 0:
            output = (commit.stdout + commit.stderr).decode("utf-8", errors="replace").lower()
            if "nothing to commit" in output or "nothing added" in output:
                raise GitNothingToCommitError("В рабочей копии нет изменений для коммита")
            raise GitCommandError("Не удалось закоммитить изменения")
        return await self.rev_parse(workdir, "HEAD")

    def verify_git_file(self, workdir: Path, mirror: Path) -> None:
        """Проверяет метаданные рабочей копии и восстанавливает подмену (D6)."""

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
            text_val = pointer.read_text(encoding="utf-8", errors="replace").strip()
            if not text_val:
                continue
            if Path(text_val).resolve() == expected:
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
        """Публикует ветку агента из зеркала под проектной блокировкой без редиректов (D5)."""

        self.validate_remote(config)
        validate_branch_name(branch)
        if is_protected_branch(branch, default_branch=config.default_branch):
            raise PushRejectedError("Публикация в защищённую ветку запрещена")
        async with self.mirror_lock(config.project_id):
            if base_commit:
                ancestor = await self.run_git(
                    ["-C", str(mirror), "merge-base", "--is-ancestor", base_commit, branch],
                    cwd=mirror,
                )
                if ancestor.returncode != 0:
                    raise PushRejectedError(
                        "Базовый коммит не является предком вершины ветки: публикация отклонена"
                    )
            push = await self.run_git(
                [
                    "-C",
                    str(mirror),
                    "push",
                    "--",
                    "origin",
                    f"refs/heads/{branch}:refs/heads/{branch}",
                ],
                cwd=mirror,
                env=self._auth_env(config),
            )
            if push.returncode != 0:
                raise PushRejectedError("Удалённый репозиторий отклонил публикацию ветки")
            log.info("sandbox.branch_published", branch=branch)

    def _auth_env(self, config: RepositoryConfig) -> dict[str, str]:
        """Окружение git: скоупированный `http.<origin>.extraHeader`, без редиректов."""

        env: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
        configs: list[tuple[str, str]] = [("http.followRedirects", "false")]
        origin = _http_origin(config.url)
        if config.token:
            username = _auth_username(config.provider)
            credentials = base64.b64encode(f"{username}:{config.token}".encode()).decode()
            header_key = f"http.{origin}.extraHeader" if origin else "http.extraHeader"
            configs.append((header_key, f"Authorization: Basic {credentials}"))
        if self._egress_proxy_url and origin is not None:
            configs.append(("http.proxy", self._egress_proxy_url))

        env["GIT_CONFIG_COUNT"] = str(len(configs))
        for idx, (key, value) in enumerate(configs):
            env[f"GIT_CONFIG_KEY_{idx}"] = key
            env[f"GIT_CONFIG_VALUE_{idx}"] = value
        return env

    async def snapshot_wip(
        self,
        *,
        workspace: Path,
        mirror_path: Path,
        turn_id: uuid.UUID,
        project_id: uuid.UUID | None = None,
    ) -> str | None:
        """Сохраняет незакоммиченные правки worktree в detached-ссылку `refs/berry/wip/<turn_id>`.

        Основной индекс worktree не затрагивается: используется временный `GIT_INDEX_FILE`.
        Возвращает имя ссылки или None, если незакоммиченных изменений нет.
        """

        if not await asyncio.to_thread(workspace.is_dir) or not await asyncio.to_thread(
            mirror_path.is_dir
        ):
            return None
        status = await self.run_git(
            ["-C", str(workspace), "status", "--porcelain", "--untracked-files=all"],
            cwd=workspace,
        )
        if status.returncode != 0:
            return None
        dirty_lines = [
            line
            for line in status.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip() and not line.endswith(".berry-sandbox-workspace")
        ]
        if not dirty_lines:
            return None

        head_res = await self.run_git(["-C", str(workspace), "rev-parse", "HEAD"], cwd=workspace)
        parent_sha = (
            head_res.stdout.decode("utf-8", errors="replace").strip()
            if head_res.returncode == 0
            else ""
        )
        ref = wip_ref_name(turn_id)

        with tempfile.TemporaryDirectory(prefix="berry-wip-idx-") as tmpdir:
            tmp_index = Path(tmpdir) / "index"
            env = {**self._author_env(), "GIT_INDEX_FILE": str(tmp_index)}
            if parent_sha:
                await self.run_git(
                    ["-C", str(workspace), "read-tree", parent_sha], cwd=workspace, env=env
                )
            add_res = await self.run_git(
                ["-C", str(workspace), "add", "-A", "--", ".", ":!.berry-sandbox-workspace"],
                cwd=workspace,
                env=env,
            )
            if add_res.returncode != 0:
                # Фоллбэк без pathspec-исключения, если файл маркера отсутствует/не поддержан.
                add_res = await self.run_git(
                    ["-C", str(workspace), "add", "-A"], cwd=workspace, env=env
                )
                if add_res.returncode != 0:
                    raise GitCommandError("Не удалось подготовить WIP-снимок рабочей копии")
            tree_res = await self.run_git(
                ["-C", str(workspace), "write-tree"], cwd=workspace, env=env
            )
            if tree_res.returncode != 0:
                raise GitCommandError("Не удалось записать дерево WIP-снимка")
            tree_sha = tree_res.stdout.decode("utf-8", errors="replace").strip()
            commit_args = ["-C", str(workspace), "commit-tree", tree_sha]
            if parent_sha:
                commit_args.extend(["-p", parent_sha])
            commit_args.extend(["-m", f"berry wip snapshot {turn_id}"])
            commit_res = await self.run_git(commit_args, cwd=workspace, env=env)
            if commit_res.returncode != 0:
                raise GitCommandError("Не удалось создать коммит WIP-снимка")
            commit_sha = commit_res.stdout.decode("utf-8", errors="replace").strip()

        async def _update() -> None:
            upd = await self.run_git(
                ["--git-dir", str(mirror_path), "update-ref", ref, commit_sha],
                cwd=mirror_path,
            )
            if upd.returncode != 0:
                raise GitCommandError("Не удалось обновить ссылку WIP-снимка в зеркале")

        if project_id is not None:
            async with self.mirror_lock(project_id):
                await _update()
        else:
            await _update()
        log.info("sandbox.wip_snapshot_saved", turn_id=str(turn_id), wip_ref=ref)
        return ref

    async def restore_wip(
        self,
        *,
        workspace: Path,
        mirror_path: Path,
        wip_ref: str,
    ) -> bool:
        """Восстанавливает WIP-снимок `refs/berry/wip/<turn_id>` как незакоммиченные правки."""

        if not wip_ref.startswith(WIP_REF_PREFIX) or not await asyncio.to_thread(
            mirror_path.is_dir
        ):
            return False
        verify = await self.run_git(
            ["--git-dir", str(mirror_path), "rev-parse", "--verify", wip_ref],
            cwd=mirror_path,
        )
        if verify.returncode != 0:
            return False
        wip_sha = verify.stdout.decode("utf-8", errors="replace").strip()
        read_res = await self.run_git(
            ["-C", str(workspace), "read-tree", "--reset", "-u", wip_sha],
            cwd=workspace,
        )
        if read_res.returncode != 0:
            raise GitCommandError("Не удалось восстановить дерево WIP-снимка")
        head_res = await self.run_git(["-C", str(workspace), "rev-parse", "HEAD"], cwd=workspace)
        if head_res.returncode == 0:
            await self.run_git(
                ["-C", str(workspace), "reset", "--mixed", "HEAD"],
                cwd=workspace,
            )
        log.info("sandbox.wip_snapshot_restored", wip_ref=wip_ref)
        return True

    async def delete_wip_ref(
        self,
        *,
        mirror_path: Path,
        wip_ref: str,
        project_id: uuid.UUID | None = None,
    ) -> None:
        """Удаляет detached-ссылку WIP-снимка после завершения или отмены хода."""

        if not wip_ref.startswith(WIP_REF_PREFIX) or not await asyncio.to_thread(
            mirror_path.is_dir
        ):
            return

        async def _delete() -> None:
            await self.run_git(
                ["--git-dir", str(mirror_path), "update-ref", "-d", wip_ref],
                cwd=mirror_path,
            )

        if project_id is not None:
            async with self.mirror_lock(project_id):
                await _delete()
        else:
            await _delete()

    def _author_env(self) -> dict[str, str]:
        """Автор коммита из настроек: значения не являются секретами."""

        return {
            "GIT_AUTHOR_NAME": self._author_name,
            "GIT_AUTHOR_EMAIL": self._author_email,
            "GIT_COMMITTER_NAME": self._author_name,
            "GIT_COMMITTER_EMAIL": self._author_email,
        }
