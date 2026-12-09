"""Клиент статического in-sandbox агента и доставка его бинарника через daemon-local том (D4).

Модуль инкапсулирует:
1. Поиск и (при необходимости в dev/test) статическую сборку `berry-sandbox-agent` под `linux/amd64`
   и `linux/arm64` (`CGO_ENABLED=0`).
2. Идемпотентное создание и наполнение daemon-local именованного тома `berry-agent-<sha>-<arch>`
   через потоковый tar без хостовых bind-mount (работает в `local_rootful`, `rootless`, `remote`).
3. Выполнение файловых, git- и командных операций внутри контейнера через JSON-lines RPC по
   `docker exec -i` с потоковой доставкой отредактированного вывода `shell_exec`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import posixpath
import shutil
import subprocess
import tarfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn
from weakref import WeakKeyDictionary

from app.core.logging import get_logger
from app.core.redaction import MASK, redact
from app.tools.contracts import ToolsError
from app.tools.sandbox.daemon import (
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SandboxDaemon,
)
from app.tools.sandbox.driver import (
    DAEMON_TIMEOUT_SECONDS,
    HOST_TIMEOUT_GRACE_SECONDS,
    CommandResult,
    CommandRunner,
    CommandTimeoutError,
    SandboxExecTimeoutError,
    SandboxUnavailableError,
    SpawnedProcess,
    SubprocessCommandRunner,
    strip_address_credentials,
)
from app.tools.sandbox.paths import (
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
)

log = get_logger(__name__)

# Имя бинарника и точка монтирования read-only тома внутри контейнера песочницы.
AGENT_BINARY_NAME = "berry-sandbox-agent"
AGENT_MOUNT_DIR = "/opt/berry"
AGENT_CONTAINER_PATH = f"{AGENT_MOUNT_DIR}/{AGENT_BINARY_NAME}"
AGENT_DEFAULT_WORKSPACE_ROOT = "/workspace"
AGENT_VOLUME_PREFIX = "berry-agent"
AGENT_HELPER_IMAGE = "alpine:3.20"

# Переменная окружения для переопределения каталога собранных бинарников агента.
AGENT_BIN_DIR_ENV = "BERRY_SANDBOX_AGENT_BIN_DIR"

# Унифицированные метки управляемых Docker-ресурсов (D4, D5).
MANAGED_LABEL = "berry.managed"
RESOURCE_KIND_LABEL = "berry.resource_kind"
RESOURCE_KIND_AGENT_BINARY = "agent_binary"
RESOURCE_KIND_AGENT_LOADER = "agent_loader"
AGENT_BIN_LABEL = "berry.agent_bin"
EPHEMERAL_LABEL = "berry.ephemeral"
AGENT_ARCH_LABEL = "berry.agent_arch"

# Ограничения RPC и команд.
MIN_SHELL_TIMEOUT_SECONDS = 1.0
MAX_SHELL_TIMEOUT_SECONDS = 600.0
DEFAULT_SHELL_TIMEOUT_SECONDS = 60.0
DEFAULT_SHELL_MAX_OUTPUT_BYTES = 65536
AGENT_BUILD_TIMEOUT_SECONDS = 180.0
PROCESS_CLOSE_TIMEOUT_SECONDS = 5.0

# Поддерживаемые архитектуры целевого Docker-демона.
_ARCH_ALIASES: Mapping[str, str] = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}

# Признаки недоступности Docker-демона в stderr CLI.
_DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "cannot connect to the docker daemon at",
    "docker daemon is not running",
    "dial unix",
)

# Тип колбэка для потоковых чанков `shell_exec`: (stream_name, redacted_text).
ChunkCallback = Callable[[str, str], Awaitable[None]]

# Кэш готовности томов агента в памяти процесса и блокировки по event loop.
_READY_AGENT_VOLUMES: set[tuple[int, str, str, str, str]] = set()
_LOOP_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


class SandboxAgentError(ToolsError):
    """Структурированная ошибка операции агента песочницы."""

    status_code = 400
    code = "sandbox_agent_error"
    message = "Ошибка операции агента песочницы"

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        super().__init__(message, details=details)


@dataclass(frozen=True, slots=True)
class ReadFileResult:
    """Результат `read_file`: пронумерованные строки и метаданные диапазона."""

    path: str
    content: str
    total_lines: int
    start_line: int
    end_line: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class EditFileResult:
    """Результат `edit_file`: число замен и записанный объём."""

    path: str
    replacements: int
    bytes_written: int


@dataclass(frozen=True, slots=True)
class ApplyPatchResult:
    """Результат `apply_patch`: списки затронутых файлов."""

    files: tuple[str, ...]
    created: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WriteFileResult:
    """Результат `write_file`: нормализованный путь и число байт."""

    path: str
    bytes_written: int


@dataclass(frozen=True, slots=True)
class DeleteFileResult:
    """Результат `delete_file`."""

    path: str
    deleted: bool


@dataclass(frozen=True, slots=True)
class MoveFileResult:
    """Результат `move_file`."""

    src: str
    dst: str
    moved: bool


@dataclass(frozen=True, slots=True)
class GlobFilesResult:
    """Результат `glob_files`: совпавшие пути с учётом `.gitignore`."""

    files: tuple[str, ...]
    total_matched: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class GrepMatch:
    """Одно совпадение `grep_search`: путь, номер строки (1-based) и текст."""

    path: str
    line: int
    text: str


@dataclass(frozen=True, slots=True)
class GrepSearchResult:
    """Результат `grep_search`."""

    matches: tuple[GrepMatch, ...]
    total_matches: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class GitStatusResult:
    """Результат `git_status` внутри песочницы."""

    branch: str
    clean: bool
    staged: tuple[str, ...]
    unstaged: tuple[str, ...]
    untracked: tuple[str, ...]
    output: str


@dataclass(frozen=True, slots=True)
class GitDiffResult:
    """Результат `git_diff` внутри песочницы."""

    diff: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class GitCommitEntry:
    """Одна запись истории `git_log`."""

    sha: str
    short_sha: str
    author: str
    date: str
    subject: str


@dataclass(frozen=True, slots=True)
class GitLogResult:
    """Результат `git_log` внутри песочницы."""

    commits: tuple[GitCommitEntry, ...]
    output: str


@dataclass(frozen=True, slots=True)
class GitCommitResult:
    """Результат `git_commit` внутри песочницы."""

    commit_sha: str
    message: str
    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ShellExecResult:
    """Результат `shell_exec`: раздельные потоки, head+tail усечение и таймаут."""

    exit_code: int
    stdout: str
    stderr: str
    truncated: bool
    omitted_bytes: int
    timed_out: bool
    duration_ms: int


def normalize_agent_arch(arch: str) -> str:
    """Нормализует архитектуру демона Docker к значениям Go (`amd64` или `arm64`)."""

    key = arch.strip().lower()
    normalized = _ARCH_ALIASES.get(key)
    if normalized is None:
        raise SandboxAgentError(
            f"Неподдерживаемая архитектура агента песочницы: {arch!r}",
            code="unsupported_architecture",
        )
    return normalized


def _default_agent_source_dir() -> Path:
    """Каталог исходников Go-модуля `backend/sandbox_agent`."""

    return Path(__file__).resolve().parents[3] / "sandbox_agent"


def _default_bin_dir() -> Path:
    """Каталог собранных статических бинарников агента."""

    override = os.environ.get(AGENT_BIN_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    return _default_agent_source_dir() / "bin"


def _find_go_binary() -> str | None:
    """Ищет компилятор Go в PATH и стандартных путях macOS/Linux."""

    found = shutil.which("go")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/go", "/usr/local/go/bin/go"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def agent_binary_path(
    arch: str,
    bin_dir: Path | None = None,
    *,
    allow_build: bool = True,
) -> Path:
    """Возвращает путь к статическому Linux-бинарнику агента для `amd64`/`arm64`.

    Если предсобранный бинарник отсутствует и разрешена сборка (`allow_build=True`),
    в dev/test-окружении выполняет статическую кросс-компиляцию `CGO_ENABLED=0` через `go build`.
    """

    norm_arch = normalize_agent_arch(arch)
    target_dir = (bin_dir or _default_bin_dir()).resolve()
    binary = target_dir / f"{AGENT_BINARY_NAME}-linux-{norm_arch}"
    if binary.is_file() and binary.stat().st_size > 0:
        return binary

    if not allow_build:
        raise SandboxUnavailableError(f"Статический бинарник агента песочницы не найден: {binary}")

    source_dir = _default_agent_source_dir()
    if not (source_dir / "go.mod").is_file():
        raise SandboxUnavailableError(
            f"Исходники агента песочницы не найдены в {source_dir}, бинарник {binary} отсутствует"
        )
    go_bin = _find_go_binary()
    if go_bin is None:
        raise SandboxUnavailableError(
            f"Бинарник агента {binary} отсутствует и компилятор Go не найден"
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    tmp_target = target_dir / f".{binary.name}.tmp.{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "CGO_ENABLED": "0",
        "GOOS": "linux",
        "GOARCH": norm_arch,
    }
    try:
        completed = subprocess.run(  # noqa: S603 - фиксированный вызов компилятора Go без оболочки
            [
                go_bin,
                "build",
                "-trimpath",
                "-ldflags=-s -w",
                "-o",
                str(tmp_target),
                ".",
            ],
            cwd=source_dir,
            env=env,
            capture_output=True,
            timeout=AGENT_BUILD_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        with contextlib.suppress(OSError):
            tmp_target.unlink()
        raise SandboxUnavailableError(
            f"Не удалось собрать бинарник агента песочницы ({norm_arch}): {exc}"
        ) from exc

    if completed.returncode != 0 or not tmp_target.is_file() or tmp_target.stat().st_size == 0:
        err_text = completed.stderr.decode("utf-8", errors="replace").strip()
        with contextlib.suppress(OSError):
            tmp_target.unlink()
        raise SandboxUnavailableError(
            f"Сборка бинарника агента песочницы ({norm_arch}) завершилась ошибкой: {err_text}"
        )

    os.chmod(tmp_target, 0o755)  # noqa: S103 - статический бинарник запускается от UID контейнера
    os.replace(tmp_target, binary)
    log.info("sandbox.agent_binary_built", arch=norm_arch, path=str(binary))
    return binary


def agent_volume_name(binary_path: Path, arch: str) -> str:
    """Детерминированное имя тома агента по SHA-256 бинарника и архитектуре.

    Формат: `berry-agent-<sha256[:12]>-<arch>`.
    """

    norm_arch = normalize_agent_arch(arch)
    hasher = hashlib.sha256()
    with binary_path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest()[:12]
    return f"{AGENT_VOLUME_PREFIX}-{digest}-{norm_arch}"


def build_agent_tar(binary_path: Path, *, entry_name: str = AGENT_BINARY_NAME) -> bytes:
    """Упаковывает бинарник агента в детерминированный USTAR tar-архив с правами 0555."""

    data = binary_path.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(name=entry_name)
        info.size = len(data)
        info.mode = 0o555
        info.uid = 0
        info.gid = 0
        info.uname = "root"
        info.gname = "root"
        info.mtime = 0
        archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def clear_agent_volume_cache() -> None:
    """Сбрасывает кэш готовности томов агента (используется в тестах)."""

    _READY_AGENT_VOLUMES.clear()


def _volume_cache_lock() -> asyncio.Lock:
    """Возвращает `asyncio.Lock`, привязанный к текущему event loop."""

    loop = asyncio.get_running_loop()
    lock = _LOOP_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOCKS[loop] = lock
    return lock


def _volume_cache_key(
    runner: CommandRunner, daemon: SandboxDaemon, volume_name: str
) -> tuple[int, str, str, str, str]:
    return (
        id(runner),
        daemon.mode,
        daemon.host or "",
        daemon.cert_path or "",
        volume_name,
    )


def _is_daemon_error(result: CommandResult) -> bool:
    text = result.stderr.decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _DAEMON_ERROR_MARKERS)


def _format_daemon_error(result: CommandResult) -> str:
    text = result.stderr.decode("utf-8", errors="replace").strip()
    text = strip_address_credentials(redact(text))
    if len(text) > 400:
        text = text[:400]
    return text or "демон Docker вернул ошибку"


async def detect_daemon_arch(
    runner: CommandRunner,
    *,
    daemon: SandboxDaemon,
    docker_binary: str | None = None,
) -> str:
    """Определяет архитектуру целевого демона Docker (`amd64` или `arm64`)."""

    docker = docker_binary or shutil.which("docker") or "docker"
    try:
        result = await runner.run(
            [docker, "info", "--format", "{{.Architecture}}"],
            timeout_seconds=DAEMON_TIMEOUT_SECONDS,
            env=daemon.env(),
        )
    except CommandTimeoutError as exc:
        raise SandboxUnavailableError("Демон Docker не ответил при проверке архитектуры") from exc
    if result.returncode != 0:
        raise SandboxUnavailableError(_format_daemon_error(result))
    raw_arch = result.stdout.decode("utf-8", errors="replace").strip()
    return normalize_agent_arch(raw_arch)


def _inspect_and_name_volume(binary_path: Path, norm_arch: str) -> tuple[str, int]:
    """Проверяет бинарник на диске и вычисляет имя тома и размер файла."""

    if not binary_path.is_file():
        raise SandboxUnavailableError(f"Бинарник агента песочницы не найден: {binary_path}")
    expected_size = binary_path.stat().st_size
    if expected_size <= 0:
        raise SandboxUnavailableError(f"Бинарник агента песочницы пуст: {binary_path}")
    return agent_volume_name(binary_path, norm_arch), expected_size


async def ensure_agent_volume(
    runner: CommandRunner,
    *,
    daemon: SandboxDaemon,
    arch: str,
    binary_path: Path,
    helper_image: str = AGENT_HELPER_IMAGE,
    docker_binary: str | None = None,
) -> str:
    """Идемпотентно создаёт и наполняет daemon-local том `berry-agent-<sha>-<arch>`.

    Бинарник доставляется потоковым tar через `docker run --rm -i -v <vol>:/agent ...`
    без хостовых bind-mount, поэтому механизм одинаково работает в `local_rootful`,
    `rootless` и `remote` режимах (D4). Готовность тома кэшируется в памяти.
    """

    norm_arch = normalize_agent_arch(arch)
    vol_name, expected_size = await asyncio.to_thread(
        _inspect_and_name_volume, binary_path, norm_arch
    )
    cache_key = _volume_cache_key(runner, daemon, vol_name)
    if cache_key in _READY_AGENT_VOLUMES:
        return vol_name

    docker = docker_binary or shutil.which("docker") or "docker"
    env = daemon.env()

    async with _volume_cache_lock():
        if cache_key in _READY_AGENT_VOLUMES:
            return vol_name

        # Шаг 1: проверяем наличие именованного тома на целевом демоне.
        try:
            inspect_res = await runner.run(
                [docker, "volume", "inspect", vol_name],
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=env,
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError(
                "Демон Docker не ответил при проверке тома агента"
            ) from exc

        volume_existed = inspect_res.returncode == 0
        if not volume_existed:
            if _is_daemon_error(inspect_res):
                raise SandboxUnavailableError(_format_daemon_error(inspect_res))
            try:
                create_res = await runner.run(
                    [
                        docker,
                        "volume",
                        "create",
                        "--label",
                        f"{MANAGED_LABEL}=true",
                        "--label",
                        f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_BINARY}",
                        "--label",
                        f"{AGENT_BIN_LABEL}=true",
                        "--label",
                        f"{EPHEMERAL_LABEL}=false",
                        "--label",
                        f"{AGENT_ARCH_LABEL}={norm_arch}",
                        vol_name,
                    ],
                    timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                    env=env,
                )
            except CommandTimeoutError as exc:
                raise SandboxUnavailableError(
                    "Демон Docker не ответил при создании тома агента"
                ) from exc
            if create_res.returncode != 0:
                raise SandboxUnavailableError(_format_daemon_error(create_res))

        # Шаг 2: если том уже существовал, проверяем, что бинарник в нём не пуст и исполняем.
        if volume_existed:
            verify_cmd = (
                f"test -s /agent/{AGENT_BINARY_NAME} "
                f"&& test -x /agent/{AGENT_BINARY_NAME} "
                f'&& test "$(wc -c < /agent/{AGENT_BINARY_NAME} | tr -d \' \')" = "{expected_size}"'
            )
            try:
                verify_res = await runner.run(
                    [
                        docker,
                        "run",
                        "--rm",
                        "--network",
                        "none",
                        "--label",
                        f"{MANAGED_LABEL}=true",
                        "--label",
                        f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_LOADER}",
                        "--label",
                        f"{EPHEMERAL_LABEL}=true",
                        "-v",
                        f"{vol_name}:/agent:ro",
                        helper_image,
                        "sh",
                        "-c",
                        verify_cmd,
                    ],
                    timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                    env=env,
                )
            except CommandTimeoutError as exc:
                raise SandboxUnavailableError(
                    "Демон Docker не ответил при проверке содержимого тома агента"
                ) from exc
            if verify_res.returncode == 0:
                _READY_AGENT_VOLUMES.add(cache_key)
                return vol_name
            if _is_daemon_error(verify_res):
                raise SandboxUnavailableError(_format_daemon_error(verify_res))

        # Шаг 3: загружаем бинарник через потоковый tar и атомарно перемещаем внутри тома.
        tar_bytes = await asyncio.to_thread(build_agent_tar, binary_path)
        stage_dir = f"/agent/.stage-{uuid.uuid4().hex[:8]}"
        load_cmd = (
            f"set -e; mkdir -p {stage_dir}; "
            f"tar -xf - -C {stage_dir}; "
            f"chmod 0555 {stage_dir}/{AGENT_BINARY_NAME}; "
            f"mv -f {stage_dir}/{AGENT_BINARY_NAME} /agent/{AGENT_BINARY_NAME}; "
            f"rmdir {stage_dir} 2>/dev/null || true; "
            f"test -s /agent/{AGENT_BINARY_NAME}; "
            f"test -x /agent/{AGENT_BINARY_NAME}; "
            f'test "$(wc -c < /agent/{AGENT_BINARY_NAME} | tr -d \' \')" = "{expected_size}"'
        )
        try:
            load_res = await runner.run(
                [
                    docker,
                    "run",
                    "--rm",
                    "-i",
                    "--network",
                    "none",
                    "--label",
                    f"{MANAGED_LABEL}=true",
                    "--label",
                    f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_LOADER}",
                    "--label",
                    f"{EPHEMERAL_LABEL}=true",
                    "-v",
                    f"{vol_name}:/agent",
                    helper_image,
                    "sh",
                    "-c",
                    load_cmd,
                ],
                stdin=tar_bytes,
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=env,
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError(
                "Демон Docker не ответил при загрузке бинарника агента в том"
            ) from exc
        if load_res.returncode != 0:
            raise SandboxUnavailableError(
                f"Не удалось загрузить бинарник агента в том {vol_name}: "
                f"{_format_daemon_error(load_res)}"
            )

        _READY_AGENT_VOLUMES.add(cache_key)
        log.info(
            "sandbox.agent_volume_ready",
            volume=vol_name,
            arch=norm_arch,
            size_bytes=expected_size,
            docker_mode=daemon.mode,
            docker_address=daemon.safe_address,
        )
        return vol_name


def validate_workspace_relative_path(
    raw_path: str,
    *,
    workspace_root: str = AGENT_DEFAULT_WORKSPACE_ROOT,
    allow_root: bool = False,
) -> str:
    """Предварительная валидация относительного пути рабочей копии (зеркало правил Go-агента).

    Отклоняет NUL-байт, выход за пределы `workspace_root`, `..` и любые пути в `.git`.
    """

    if "\x00" in raw_path:
        raise PathOutsideWorkspaceError("Путь не должен содержать NUL-байт")
    if raw_path == "":
        if allow_root:
            return "."
        raise SandboxAgentError("Путь не должен быть пустым", code="invalid_arguments")

    root_clean = posixpath.normpath(workspace_root)
    if raw_path.startswith("/"):
        cleaned_abs = posixpath.normpath(raw_path)
        if cleaned_abs == root_clean:
            if allow_root:
                return "."
            raise NotARegularFileError("Путь указывает на корневой каталог рабочей копии")
        prefix = root_clean.rstrip("/") + "/"
        if not cleaned_abs.startswith(prefix):
            raise PathOutsideWorkspaceError(f"Путь за пределами рабочей копии: {raw_path}")
        rel_raw = cleaned_abs[len(prefix) :]
    else:
        rel_raw = raw_path

    for raw_seg in rel_raw.split("/"):
        if raw_seg.lower() == ".git":
            raise PathOutsideWorkspaceError("Доступ к .git запрещён")

    cleaned = posixpath.normpath(rel_raw)
    if cleaned == ".." or cleaned.startswith("../"):
        raise PathOutsideWorkspaceError(f"Путь выходит за пределы рабочей копии: {raw_path}")
    if cleaned == ".":
        if allow_root:
            return "."
        raise NotARegularFileError("Путь указывает на корневой каталог рабочей копии")

    parts = [seg for seg in cleaned.split("/") if seg not in ("", ".")]
    for seg in parts:
        if seg == ".." or seg.lower() == ".git":
            raise PathOutsideWorkspaceError(f"Запрещённый путь в рабочей копии: {raw_path}")
    return "/".join(parts)


def truncate_head_tail(data: bytes, max_bytes: int) -> tuple[str, bool, int]:
    """Усечение вывода с сохранением первых 40% и последних 60% и явным маркером пропуска.

    Повторяет алгоритм `HeadTailBuffer` агента песочницы с аккуратным срезом по границе UTF-8.
    """

    if max_bytes < 1:
        raise ValueError("max_bytes должен быть >= 1")
    total = len(data)
    if total <= max_bytes:
        return data.decode("utf-8", errors="replace"), False, 0

    head_cap = max_bytes * 40 // 100
    tail_cap = max_bytes - head_cap
    head_bytes = _trim_incomplete_utf8_suffix(data[:head_cap])
    tail_bytes = _trim_incomplete_utf8_prefix(data[total - tail_cap :]) if tail_cap > 0 else b""
    omitted = max(0, total - len(head_bytes) - len(tail_bytes))
    marker = f"\n[... omitted {omitted} bytes ...]\n"
    text = (
        head_bytes.decode("utf-8", errors="replace")
        + marker
        + tail_bytes.decode("utf-8", errors="replace")
    )
    return text, True, omitted


def _trim_incomplete_utf8_suffix(data: bytes) -> bytes:
    """Убирает оборванную многобайтовую последовательность UTF-8 в конце среза."""

    if not data:
        return data
    # Ищем начало последнего символа в пределах 4 байт от конца.
    start = len(data) - 1
    limit = max(0, len(data) - 4)
    while start > limit and (data[start] & 0xC0) == 0x80:
        start -= 1
    lead = data[start]
    if lead < 0x80:
        expected = 1
    elif (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return data
    if len(data) - start < expected:
        return data[:start]
    return data


def _trim_incomplete_utf8_prefix(data: bytes) -> bytes:
    """Пропускает ведущие continuation-байты UTF-8 в начале хвоста."""

    idx = 0
    while idx < len(data) and idx < 3 and (data[idx] & 0xC0) == 0x80:
        idx += 1
    return data[idx:]


def _raise_agent_error(error_code: str, error_message: str) -> NoReturn:
    """Преобразует код ошибки RPC-ответа агента в типизированное исключение `ToolsError`."""

    message = error_message or error_code or "Ошибка операции агента песочницы"
    if error_code == "path_outside_workspace":
        raise PathOutsideWorkspaceError(message)
    if error_code == "file_too_large":
        raise FileTooLargeError(message)
    if error_code == "not_a_regular_file":
        raise NotARegularFileError(message)
    if error_code == "file_not_found":
        raise SandboxAgentError(message, code="file_not_found", status_code=404)
    raise SandboxAgentError(message, code=error_code or "sandbox_agent_error")


def _as_dict(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SandboxAgentError(
            f"Некорректный формат ответа агента ({context}): ожидался объект JSON",
            code="invalid_agent_response",
        )
    return value


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value)


class SandboxAgentClient:
    """RPC-клиент `berry-sandbox-agent` поверх `docker exec -i` (или кастомного `CommandRunner`)."""

    def __init__(
        self,
        container_name: str,
        *,
        runner: CommandRunner | None = None,
        daemon: SandboxDaemon | None = None,
        docker_binary: str | None = None,
        agent_path: str = AGENT_CONTAINER_PATH,
        workspace_root: str = AGENT_DEFAULT_WORKSPACE_ROOT,
        user: str | None = None,
        default_timeout_seconds: float = DEFAULT_SHELL_TIMEOUT_SECONDS,
        secrets: Sequence[str] = (),
    ) -> None:
        self._container_name = container_name
        self._runner: CommandRunner = runner or SubprocessCommandRunner()
        self._daemon = daemon or SandboxDaemon(mode=SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL)
        self._docker = docker_binary or shutil.which("docker") or "docker"
        self._agent_path = agent_path
        self._workspace_root = workspace_root
        self._user = user
        self._default_timeout_seconds = default_timeout_seconds
        self._secrets = tuple(s for s in secrets if s)

    @property
    def container_name(self) -> str:
        """Имя целевого контейнера песочницы."""

        return self._container_name

    def _exec_args(self, *, cancel_on_eof: bool = False) -> list[str]:
        """Формирует аргументы `docker exec -i` для вызова статического агента."""

        args = [self._docker, "exec", "-i"]
        if self._user:
            args += ["--user", self._user]
        args += [self._container_name, self._agent_path, "--root", self._workspace_root]
        if cancel_on_eof:
            args.append("--cancel-on-eof")
        return args

    def _sanitize_output(self, text: str) -> str:
        """Редактирует шаблоны секретов и известные значения секретов хода."""

        cleaned = str(redact(text))
        for secret in self._secrets:
            cleaned = cleaned.replace(secret, MASK)
        return cleaned

    async def _call(
        self,
        op: str,
        params: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Выполняет одноразовый JSON-lines RPC вызов агента через `runner.run`."""

        req_id = uuid.uuid4().hex[:12]
        payload = (
            json.dumps(
                {"id": req_id, "op": op, "params": dict(params)},
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        limit = (
            timeout_seconds if timeout_seconds is not None else self._default_timeout_seconds
        ) + HOST_TIMEOUT_GRACE_SECONDS
        try:
            cmd_res = await self._runner.run(
                self._exec_args(),
                stdin=payload,
                timeout_seconds=limit,
                env=self._daemon.env(),
            )
        except CommandTimeoutError as exc:
            raise SandboxExecTimeoutError(
                f"Операция {op} в песочнице превысила отведённое время"
            ) from exc

        if _is_daemon_error(cmd_res):
            raise SandboxUnavailableError(_format_daemon_error(cmd_res))

        lines = [
            raw.strip()
            for raw in cmd_res.stdout.decode("utf-8", errors="replace").splitlines()
            if raw.strip()
        ]
        if not lines:
            if cmd_res.returncode != 0:
                raise SandboxUnavailableError(
                    f"Агент песочницы завершился с кодом {cmd_res.returncode}: "
                    f"{_format_daemon_error(cmd_res)}"
                )
            raise SandboxAgentError(
                f"Агент песочницы вернул пустой ответ на операцию {op}",
                code="invalid_agent_response",
            )

        # Берём финальную строку ответа (на случай, если операция прислала промежуточные события).
        final_line = lines[-1]
        try:
            response = json.loads(final_line)
        except json.JSONDecodeError as exc:
            raise SandboxAgentError(
                f"Невалидный JSON в ответе агента на операцию {op}: {exc}",
                code="invalid_agent_response",
            ) from exc

        envelope = _as_dict(response, op)
        if not envelope.get("ok"):
            _raise_agent_error(
                str(envelope.get("error_code") or "sandbox_agent_error"),
                str(envelope.get("error") or ""),
            )
        return _as_dict(envelope.get("result"), op)

    async def read_file(
        self,
        path: str,
        *,
        offset_line: int | None = None,
        limit_lines: int | None = None,
        max_bytes: int | None = None,
    ) -> ReadFileResult:
        """Читает файл или диапазон строк внутри `/workspace` с нумерацией строк."""

        params: dict[str, Any] = {"path": path}
        if offset_line is not None:
            params["offset_line"] = offset_line
        if limit_lines is not None:
            params["limit_lines"] = limit_lines
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        data = await self._call("read_file", params)
        return ReadFileResult(
            path=str(data.get("path", path)),
            content=str(data.get("content", "")),
            total_lines=int(data.get("total_lines", 0)),
            start_line=int(data.get("start_line", 0)),
            end_line=int(data.get("end_line", 0)),
            truncated=bool(data.get("truncated", False)),
        )

    async def edit_file(
        self,
        path: str,
        *,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
        max_bytes: int | None = None,
    ) -> EditFileResult:
        """Атомарно заменяет точное вхождение `old_text` на `new_text` в регулярном файле."""

        params: dict[str, Any] = {
            "path": path,
            "old_text": old_text,
            "new_text": new_text,
            "replace_all": replace_all,
        }
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        data = await self._call("edit_file", params)
        return EditFileResult(
            path=str(data.get("path", path)),
            replacements=int(data.get("replacements", 0)),
            bytes_written=int(data.get("bytes_written", 0)),
        )

    async def apply_patch(
        self,
        patch: str,
        *,
        max_bytes: int | None = None,
    ) -> ApplyPatchResult:
        """Применяет unified diff по одному или нескольким файлам внутри `/workspace`."""

        params: dict[str, Any] = {"patch": patch}
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        data = await self._call("apply_patch", params)
        return ApplyPatchResult(
            files=_as_str_tuple(data.get("files")),
            created=_as_str_tuple(data.get("created")),
            modified=_as_str_tuple(data.get("modified")),
            deleted=_as_str_tuple(data.get("deleted")),
        )

    async def write_file(
        self,
        path: str,
        *,
        content: str,
        max_bytes: int | None = None,
    ) -> WriteFileResult:
        """Создаёт или перезаписывает регулярный файл внутри `/workspace`."""

        params: dict[str, Any] = {"path": path, "content": content}
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        data = await self._call("write_file", params)
        return WriteFileResult(
            path=str(data.get("path", path)),
            bytes_written=int(data.get("bytes_written", 0)),
        )

    async def delete_file(self, path: str) -> DeleteFileResult:
        """Удаляет регулярный файл внутри `/workspace`."""

        data = await self._call("delete_file", {"path": path})
        return DeleteFileResult(
            path=str(data.get("path", path)),
            deleted=bool(data.get("deleted", False)),
        )

    async def move_file(self, src: str, dst: str) -> MoveFileResult:
        """Перемещает регулярный файл внутри `/workspace`."""

        data = await self._call("move_file", {"src": src, "dst": dst})
        return MoveFileResult(
            src=str(data.get("src", src)),
            dst=str(data.get("dst", dst)),
            moved=bool(data.get("moved", False)),
        )

    async def glob_files(
        self,
        pattern: str,
        *,
        path: str | None = None,
        max_results: int | None = None,
    ) -> GlobFilesResult:
        """Ищет файлы по glob-шаблону с учётом `.gitignore` и пропуском `.git`."""

        params: dict[str, Any] = {"pattern": pattern}
        if path is not None:
            params["path"] = path
        if max_results is not None:
            params["max_results"] = max_results
        data = await self._call("glob_files", params)
        files = _as_str_tuple(data.get("files"))
        return GlobFilesResult(
            files=files,
            total_matched=int(data.get("total_matched", len(files))),
            truncated=bool(data.get("truncated", False)),
        )

    async def grep_search(
        self,
        pattern: str,
        *,
        path: str | None = None,
        glob: str | None = None,
        case_insensitive: bool = False,
        max_results: int | None = None,
        max_file_bytes: int | None = None,
    ) -> GrepSearchResult:
        """Ищет совпадения RE2-regexp с учётом `.gitignore` и пропуском бинарных файлов."""

        params: dict[str, Any] = {
            "pattern": pattern,
            "case_insensitive": case_insensitive,
        }
        if path is not None:
            params["path"] = path
        if glob is not None:
            params["glob"] = glob
        if max_results is not None:
            params["max_results"] = max_results
        if max_file_bytes is not None:
            params["max_file_bytes"] = max_file_bytes
        data = await self._call("grep_search", params)
        raw_matches = data.get("matches")
        matches: list[GrepMatch] = []
        if isinstance(raw_matches, list):
            for item in raw_matches:
                if isinstance(item, dict):
                    matches.append(
                        GrepMatch(
                            path=str(item.get("path", "")),
                            line=int(item.get("line", 0)),
                            text=str(item.get("text", "")),
                        )
                    )
        return GrepSearchResult(
            matches=tuple(matches),
            total_matches=int(data.get("total_matches", len(matches))),
            truncated=bool(data.get("truncated", False)),
        )

    async def git_status(self) -> GitStatusResult:
        """Возвращает состояние git-репозитория внутри `/workspace`."""

        data = await self._call("git_status", {})
        return GitStatusResult(
            branch=str(data.get("branch", "")),
            clean=bool(data.get("clean", False)),
            staged=_as_str_tuple(data.get("staged")),
            unstaged=_as_str_tuple(data.get("unstaged")),
            untracked=_as_str_tuple(data.get("untracked")),
            output=str(data.get("output", "")),
        )

    async def git_diff(
        self,
        *,
        staged: bool = False,
        path: str | None = None,
        base_ref: str | None = None,
        max_bytes: int | None = None,
    ) -> GitDiffResult:
        """Возвращает diff рабочей копии или индекса внутри `/workspace`."""

        params: dict[str, Any] = {"staged": staged}
        if path is not None:
            params["path"] = path
        if base_ref is not None:
            params["base_ref"] = base_ref
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        data = await self._call("git_diff", params)
        return GitDiffResult(
            diff=str(data.get("diff", "")),
            truncated=bool(data.get("truncated", False)),
        )

    async def git_log(
        self,
        *,
        limit: int | None = None,
        base_ref: str | None = None,
    ) -> GitLogResult:
        """Возвращает историю коммитов внутри `/workspace`."""

        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if base_ref is not None:
            params["base_ref"] = base_ref
        data = await self._call("git_log", params)
        raw_commits = data.get("commits")
        commits: list[GitCommitEntry] = []
        if isinstance(raw_commits, list):
            for item in raw_commits:
                if isinstance(item, dict):
                    commits.append(
                        GitCommitEntry(
                            sha=str(item.get("sha", "")),
                            short_sha=str(item.get("short_sha", "")),
                            author=str(item.get("author", "")),
                            date=str(item.get("date", "")),
                            subject=str(item.get("subject", "")),
                        )
                    )
        return GitLogResult(
            commits=tuple(commits),
            output=str(data.get("output", "")),
        )

    async def git_commit(
        self,
        *,
        message: str,
        paths: Sequence[str] | None = None,
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> GitCommitResult:
        """Фиксирует изменения внутри `/workspace` с отключёнными хуками и fsmonitor."""

        params: dict[str, Any] = {"message": message}
        if paths is not None:
            params["paths"] = list(paths)
        if author_name is not None:
            params["author_name"] = author_name
        if author_email is not None:
            params["author_email"] = author_email
        data = await self._call("git_commit", params)
        return GitCommitResult(
            commit_sha=str(data.get("commit_sha", "")),
            message=str(data.get("message", message)),
            paths=_as_str_tuple(data.get("paths")),
        )

    async def shell_exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: float = DEFAULT_SHELL_TIMEOUT_SECONDS,
        max_output_bytes: int = DEFAULT_SHELL_MAX_OUTPUT_BYTES,
        stream: bool = False,
        on_chunk: ChunkCallback | None = None,
    ) -> ShellExecResult:
        """Выполняет команду `sh -c` в песочнице с разделением потоков, стримингом и head+tail."""

        if not command:
            raise SandboxAgentError("Команда не должна быть пустой", code="invalid_arguments")
        if (
            timeout_seconds < MIN_SHELL_TIMEOUT_SECONDS
            or timeout_seconds > MAX_SHELL_TIMEOUT_SECONDS
        ):
            raise SandboxAgentError(
                f"timeout_seconds должен быть в диапазоне "
                f"{int(MIN_SHELL_TIMEOUT_SECONDS)}..{int(MAX_SHELL_TIMEOUT_SECONDS)}",
                code="invalid_arguments",
            )
        if max_output_bytes < 1:
            raise SandboxAgentError("max_output_bytes должен быть >= 1", code="invalid_arguments")

        use_stream = stream or on_chunk is not None
        params: dict[str, Any] = {
            "command": command,
            "timeout_seconds": timeout_seconds,
            "max_output_bytes": max_output_bytes,
            "stream": use_stream,
        }
        if cwd is not None:
            params["cwd"] = cwd

        if not use_stream:
            data = await self._call("shell_exec", params, timeout_seconds=timeout_seconds)
            return self._parse_shell_result(data)

        return await self._shell_exec_streaming(
            params=params,
            timeout_seconds=timeout_seconds,
            on_chunk=on_chunk,
        )

    async def _shell_exec_streaming(
        self,
        *,
        params: Mapping[str, Any],
        timeout_seconds: float,
        on_chunk: ChunkCallback | None,
    ) -> ShellExecResult:
        """Потоковое исполнение `shell_exec` через `runner.spawn` с отменой при EOF/отмене."""

        req_id = uuid.uuid4().hex[:12]
        payload = (
            json.dumps(
                {"id": req_id, "op": "shell_exec", "params": dict(params)},
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        process = await self._runner.spawn(
            self._exec_args(cancel_on_eof=True),
            env=self._daemon.env(),
        )
        deadline = time.monotonic() + timeout_seconds + HOST_TIMEOUT_GRACE_SECONDS
        final_envelope: dict[str, Any] | None = None
        try:
            writer = process.stdin
            reader = process.stdout
            if writer is None or reader is None:
                raise SandboxUnavailableError("Процесс агента песочницы не открыл потоки RPC")

            writer.write(payload)
            await writer.drain()

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxExecTimeoutError(
                        "Команда в песочнице не завершилась за отведённое время"
                    )
                try:
                    raw_line = await asyncio.wait_for(reader.readline(), timeout=remaining)
                except TimeoutError as exc:
                    raise SandboxExecTimeoutError(
                        "Команда в песочнице не завершилась за отведённое время"
                    ) from exc

                if not raw_line:
                    break
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                try:
                    event = json.loads(text_line)
                except json.JSONDecodeError as exc:
                    raise SandboxAgentError(
                        f"Невалидный JSON в потоке агента: {exc}",
                        code="invalid_agent_response",
                    ) from exc
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if event_type == "chunk":
                    if on_chunk is not None:
                        stream_name = str(event.get("stream") or "stdout")
                        chunk_data = self._sanitize_output(str(event.get("data") or ""))
                        await on_chunk(stream_name, chunk_data)
                    continue
                if event_type == "result" or "ok" in event:
                    final_envelope = event
                    break
        except asyncio.CancelledError:
            await self._terminate_spawned(process, send_cancel=True)
            raise
        except Exception:
            await self._terminate_spawned(process, send_cancel=True)
            raise
        else:
            await self._close_spawned(process)

        if final_envelope is None:
            stderr_bytes = await self._read_remaining_stderr(process)
            probe = CommandResult(returncode=1, stderr=stderr_bytes)
            if _is_daemon_error(probe):
                raise SandboxUnavailableError(_format_daemon_error(probe))
            raise SandboxUnavailableError(
                f"Агент песочницы завершился без итогового результата: "
                f"{_format_daemon_error(probe)}"
            )

        if not final_envelope.get("ok"):
            _raise_agent_error(
                str(final_envelope.get("error_code") or "sandbox_agent_error"),
                str(final_envelope.get("error") or ""),
            )
        return self._parse_shell_result(_as_dict(final_envelope.get("result"), "shell_exec"))

    def _parse_shell_result(self, data: dict[str, Any]) -> ShellExecResult:
        return ShellExecResult(
            exit_code=int(data.get("exit_code", 0)),
            stdout=self._sanitize_output(str(data.get("stdout", ""))),
            stderr=self._sanitize_output(str(data.get("stderr", ""))),
            truncated=bool(data.get("truncated", False)),
            omitted_bytes=int(data.get("omitted_bytes", 0)),
            timed_out=bool(data.get("timed_out", False)),
            duration_ms=int(data.get("duration_ms", 0)),
        )

    async def _close_spawned(self, process: SpawnedProcess) -> None:
        writer = process.stdin
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        try:
            await asyncio.wait_for(process.wait(), timeout=PROCESS_CLOSE_TIMEOUT_SECONDS)
        except TimeoutError:
            process.terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=PROCESS_CLOSE_TIMEOUT_SECONDS)

    async def _terminate_spawned(
        self, process: SpawnedProcess, *, send_cancel: bool = False
    ) -> None:
        writer = process.stdin
        if writer is not None:
            if send_cancel:
                with contextlib.suppress(Exception):
                    writer.write(b'{"op":"cancel"}\n')
                    await writer.drain()
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        with contextlib.suppress(Exception):
            process.terminate()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=PROCESS_CLOSE_TIMEOUT_SECONDS)

    async def _read_remaining_stderr(self, process: SpawnedProcess) -> bytes:
        stderr = process.stderr
        if stderr is None:
            return b""
        try:
            return await asyncio.wait_for(stderr.read(8192), timeout=1.0)
        except Exception:
            return b""


__all__ = [
    "AGENT_ARCH_LABEL",
    "AGENT_BINARY_NAME",
    "AGENT_BIN_DIR_ENV",
    "AGENT_BIN_LABEL",
    "AGENT_CONTAINER_PATH",
    "AGENT_DEFAULT_WORKSPACE_ROOT",
    "AGENT_HELPER_IMAGE",
    "AGENT_MOUNT_DIR",
    "AGENT_VOLUME_PREFIX",
    "EPHEMERAL_LABEL",
    "MANAGED_LABEL",
    "RESOURCE_KIND_AGENT_BINARY",
    "RESOURCE_KIND_LABEL",
    "ApplyPatchResult",
    "ChunkCallback",
    "DeleteFileResult",
    "EditFileResult",
    "GitCommitEntry",
    "GitCommitResult",
    "GitDiffResult",
    "GitLogResult",
    "GitStatusResult",
    "GlobFilesResult",
    "GrepMatch",
    "GrepSearchResult",
    "MoveFileResult",
    "ReadFileResult",
    "SandboxAgentClient",
    "SandboxAgentError",
    "ShellExecResult",
    "WriteFileResult",
    "agent_binary_path",
    "agent_volume_name",
    "build_agent_tar",
    "clear_agent_volume_cache",
    "detect_daemon_arch",
    "ensure_agent_volume",
    "normalize_agent_arch",
    "truncate_head_tail",
    "validate_workspace_relative_path",
]
