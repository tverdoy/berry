"""Драйвер песочницы: контейнер через CLI `docker`, команды, процессы и остановка.

Новых зависимостей нет: работа идёт через CLI `docker` (D5). Контейнер создаётся с флагами
изоляции, команда исполняется как `docker exec -i … timeout -k 5 <секунды> sh -c <команда>`,
вывод обрезается до лимита и проходит редакцию секретов, а ошибки демона оформляются
как `ToolsError` с кодом `sandbox_unavailable`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redaction import redact
from app.observability.metrics import record_sandbox_daemon
from app.tools.contracts import ExecResult, SandboxProcess, SandboxSpec, ToolsError
from app.tools.sandbox.daemon import (
    CONTAINER_MODE_ENV,
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SANDBOX_DOCKER_MODE_ROOTLESS,
    DaemonStatus,
    SandboxDaemon,
    parse_daemon_info,
    sandbox_daemon,
)

log = get_logger(__name__)

# Унифицированные метки управляемых Docker-ресурсов berry (v2, D4).
MANAGED_LABEL = "berry.managed"
RESOURCE_KIND_LABEL = "berry.resource_kind"
RESOURCE_KIND_SANDBOX = "sandbox"
RESOURCE_KIND_SIDECAR = "sidecar"
RESOURCE_KIND_MCP_STDIO = "mcp_stdio"
RESOURCE_KIND_WORKSPACE_VOLUME = "workspace_volume"
RESOURCE_KIND_INTERNAL_NETWORK = "internal_network"
RESOURCE_KIND_AGENT_BINARY = "agent_binary"
RESOURCE_KIND_CACHE = "cache"

# Метки контейнера песочницы: по ним работает уборка (D5, D17).
SANDBOX_LABEL = "berry.sandbox"
RUN_ID_LABEL = "berry.run_id"
CONTAINER_PREFIX = "berry-sandbox"
VOLUME_PREFIX = "berry-ws"
NETWORK_PREFIX = "berry-net"
# `timeout` внутри контейнера добивает команду сигналом KILL через столько секунд.
TIMEOUT_KILL_SECONDS = 5
# Запас сверх срока команды: хост терпимо ждёт, пока `timeout` в контейнере добьёт процесс.
HOST_TIMEOUT_GRACE_SECONDS = 10.0
# Коды возврата `timeout` при превышении срока команды: GNU timeout — 124,
# busybox timeout — 143 (команда убита сигналом), 137 — после добивания KILL.
TIMEOUT_EXIT_CODES = (124, 137, 143)
# Допуск к длительности команды при разборе таймаута.
TIMEOUT_TOLERANCE_MS = 500
# Таймауты обращений к демону Docker.
DAEMON_TIMEOUT_SECONDS = 60.0
# Предел длины строки в потоках процесса: ответ MCP-сервера может быть больше
# стандартных 64 КиБ, а обмен построчный.
PROCESS_LINE_LIMIT_BYTES = 1024 * 1024
# Каталог служебных файлов песочницы: tmpfs с секретами stdio-серверов MCP (D8).
RUN_DIR = "/run/berry"
# Команда, удерживающая контейнер живым: образ может не содержать `tail`.
KEEPALIVE_COMMAND = ("sh", "-c", "while true; do sleep 3600; done")

# Метка рабочей копии в каталоге песочницы: по ней проверяется, что каталог
# доступен демону по ожидаемому пути (D6).
WORKSPACE_MARKER = ".berry-sandbox-workspace"
# Формат вывода `docker info`: версия сервера и параметры безопасности.
DAEMON_INFO_FORMAT = "{{.ServerVersion}} {{json .SecurityOptions}}"

# Признаки ошибок демона: демон недоступен или не смог разобрать запрос.
DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "cannot connect to the docker daemon at",
    "docker daemon is not running",
    "dial unix",
)


class SandboxUnavailableError(ToolsError):
    """Демон Docker недоступен или отказал в запуске контейнера."""

    status_code = 503
    code = "sandbox_unavailable"
    message = "Песочница недоступна"


class SandboxExecTimeoutError(ToolsError):
    """Команда в песочнице не завершилась за отведённое время."""

    status_code = 504
    code = "sandbox_exec_timeout"
    message = "Команда в песочнице не завершилась за отведённое время"


class CommandTimeoutError(Exception):
    """Внешний процесс не завершился за отведённое время на хосте."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Результат запуска внешней команды: код возврата и потоки."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class SpawnedProcess(Protocol):
    """Долгоживущий процесс: идентификатор, потоки и остановка.

    Потоки нужны MCP-серверу stdio: он пишет в процесс и читает его вывод (D8).
    """

    @property
    def pid(self) -> int | None: ...

    @property
    def stdin(self) -> asyncio.StreamWriter | None: ...

    @property
    def stdout(self) -> asyncio.StreamReader | None: ...

    @property
    def stderr(self) -> asyncio.StreamReader | None: ...

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...


class CommandRunner(Protocol):
    """Запуск внешних команд: без оболочки, с подачей ввода и таймаутом."""

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...

    async def spawn(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> SpawnedProcess: ...


class _ProcessHandle:
    """Адаптер `asyncio.subprocess.Process` под протокол долгоживущего процесса."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    @property
    def pid(self) -> int | None:
        return self._process.pid

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        return self._process.stdin

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return self._process.stdout

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return self._process.stderr

    async def wait(self) -> int:
        return await self._process.wait()

    def terminate(self) -> None:
        if self._process.returncode is None:
            self._process.terminate()


class SubprocessCommandRunner:
    """Запуск команд через `asyncio`: аргументы без оболочки, ввод и таймаут."""

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_merged_env(env),
            limit=PROCESS_LINE_LIMIT_BYTES,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin), timeout=timeout_seconds
            )
        except TimeoutError:
            process.kill()
            await process.communicate()
            raise CommandTimeoutError("Процесс не завершился за отведённое время") from None
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=2.0)
            raise
        returncode = process.returncode if process.returncode is not None else 0
        return CommandResult(returncode=returncode, stdout=stdout, stderr=stderr)

    async def spawn(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> SpawnedProcess:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_merged_env(env),
            limit=PROCESS_LINE_LIMIT_BYTES,
        )
        return _ProcessHandle(process)


def _merged_env(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """Окружение процесса: переменные поверх системных, чтобы не терять PATH."""

    if env is None:
        return None
    return {**os.environ, **env}


def workspace_marker_path(workspace_path: str | Path) -> Path:
    """Путь метки рабочей копии: по ней проверяется доступность каталога (D6)."""

    return Path(workspace_path) / WORKSPACE_MARKER


def remove_workspace_marker(marker: Path | None) -> None:
    """Удаляет метку рабочей копии: код агента не должен её видеть (D6)."""

    if marker is None:
        return
    with contextlib.suppress(OSError):
        marker.unlink()


def container_identity(run_id: uuid.UUID | None) -> tuple[str, str]:
    """Имя контейнера детерминировано записью песочницы и уникально для неё.

    Без идентификатора записи имя разовое: метка `berry.run_id` тогда пустая.
    """

    identifier = run_id.hex if run_id is not None else ""
    if not identifier:
        identifier = uuid.uuid4().hex
    return f"{CONTAINER_PREFIX}-{identifier}", identifier


def run_dir_tmpfs(mcp_uid: int | None) -> str:
    """Опции tmpfs каталога служебных файлов песочницы (D8).

    Каталог принадлежит uid MCP-сервера и закрыт от остальных (режим 700): файл
    секретов недоступен коду агента, даже если он исполняется от uid 0 без прав.
    Без заданного uid каталог остаётся обычным tmpfs.
    """

    if mcp_uid is None:
        return f"{RUN_DIR}:rw,noexec,nosuid,size=16m"
    return f"{RUN_DIR}:uid={mcp_uid},gid={mcp_uid},mode=0700,noexec,nosuid,size=16m"


def normalize_docker_arch(raw_arch: str) -> str:
    """Нормализует архитектуру демона Docker к `amd64` или `arm64`."""

    cleaned = raw_arch.strip().lower()
    if cleaned in ("x86_64", "amd64"):
        return "amd64"
    if cleaned in ("aarch64", "arm64", "arm64/v8"):
        return "arm64"
    return cleaned or "amd64"


def truncate_output(data: bytes, limit: int) -> tuple[str, bool]:
    """Обрезает поток до лимита байт и сообщает, был ли вывод обрезан."""

    truncated = len(data) > limit
    chunk = data[:limit] if truncated else data
    return chunk.decode("utf-8", errors="replace"), truncated


def _stderr_text(result: CommandResult) -> str:
    return result.stderr.decode("utf-8", errors="replace")


def _is_daemon_error(result: CommandResult) -> bool:
    """Демон Docker недоступен или не смог разобрать запрос."""

    text = _stderr_text(result).lower()
    return any(marker in text for marker in DAEMON_ERROR_MARKERS)


def _is_missing_container(result: CommandResult) -> bool:
    """Контейнера нет: это не ошибка, а состояние песочницы."""

    text = _stderr_text(result).lower()
    return "no such container" in text or "no such object" in text


def _is_timeout_result(returncode: int, duration_ms: int, timeout_seconds: float) -> bool:
    """Была ли команда прервана по таймауту.

    GNU `timeout` завершается кодом 124, busybox `timeout` — кодом 143 или 137: в этом
    случае таймаут засчитывается только если команда проработала весь отведённый срок.
    """

    if returncode == 124:
        return True
    if returncode in (137, 143):
        return duration_ms >= timeout_seconds * 1000 - TIMEOUT_TOLERANCE_MS
    return False


# Учётные данные в адресе демона: `tcp://user:pass@host` → `tcp://host`.
_CREDENTIALS_PATTERN = re.compile(r"(?P<scheme>[a-zA-Z][\w+.-]*://)[^/\s@]*@")


def strip_address_credentials(text: str) -> str:
    """Убирает учётные данные из адресов в тексте ошибки демона (D3)."""

    return _CREDENTIALS_PATTERN.sub(r"\g<scheme>", text)


def _daemon_message(result: CommandResult) -> str:
    """Короткое сообщение демона без вывода команды и без секретов."""

    text = _stderr_text(result).strip()
    text = redact(text)
    text = strip_address_credentials(text)
    if len(text) > 400:
        text = text[:400]
    return text or "демон Docker не принял команду"


class DockerSandboxDriver:
    """Песочница на CLI `docker`: изоляция, лимиты, команды и остановка (D5).

    Пути передаются в том виде, в каком их видит воркер. Если воркер исполняется в
    контейнере, `host_root` задаёт путь на хосте: монтируется хостовый путь, а внутри
    контейнера песочницы путь остаётся тем же абсолютным (D5, D6).
    """

    def __init__(
        self,
        *,
        runner: CommandRunner | None = None,
        output_max_bytes: int = 65536,
        sandbox_root: str | Path | None = None,
        host_root: str | Path | None = None,
        docker_binary: str | None = None,
        clock: Callable[[], float] | None = None,
        daemon: SandboxDaemon | None = None,
    ) -> None:
        self._runner: CommandRunner = runner or SubprocessCommandRunner()
        self._clock: Callable[[], float] = clock or time.monotonic
        self._output_max_bytes = output_max_bytes
        self._docker = docker_binary or shutil.which("docker") or "docker"
        self._sandbox_root = str(Path(sandbox_root).resolve()) if sandbox_root else None
        self._host_root = str(Path(host_root).resolve()) if host_root else None
        # Демон песочницы: режим запуска, адрес и параметры TLS (D2).
        self._daemon = daemon or SandboxDaemon(mode=SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL)
        # Долгоживущие процессы контейнера: по контейнеру их список, порядок — по запуску.
        self._processes: dict[str, list[SpawnedProcess]] = {}
        self._cached_arch: str | None = None
        self._rootless_verified: bool = False

    @property
    def daemon(self) -> SandboxDaemon:
        """Демон песочницы: режим запуска, адрес и параметры TLS (D2)."""

        return self._daemon

    @property
    def mode(self) -> str:
        """Режим запуска демона песочницы: попадает в записи, события и спаны (D3)."""

        return self._daemon.mode

    def _env(self) -> dict[str, str]:
        """Окружение процессов `docker`: адрес демона и параметры TLS (D2)."""

        return self._daemon.env()

    async def daemon_status(self) -> DaemonStatus:
        """Проверка демона песочницы: доступность и строгий признак rootless (D4, D7).

        Если настроен режим `rootless`, но демон работает не в rootless-режиме,
        проверка помечает демон недоступным (`reachable=False`) и запрещает запуск.
        """

        try:
            result = await self._runner.run(
                [self._docker, "info", "--format", DAEMON_INFO_FORMAT],
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=self._env(),
            )
        except CommandTimeoutError:
            return DaemonStatus(
                reachable=False,
                error="демон Docker не ответил за отведённое время",
            )
        if result.returncode != 0:
            return DaemonStatus(reachable=False, error=_daemon_message(result))
        rootless, version = parse_daemon_info(result.stdout.decode("utf-8", errors="replace"))
        if self._daemon.mode == SANDBOX_DOCKER_MODE_ROOTLESS and not rootless:
            return DaemonStatus(
                reachable=False,
                rootless=False,
                version=version,
                error="Демон Docker работает не в режиме rootless",
            )
        return DaemonStatus(reachable=True, rootless=rootless, version=version)

    async def daemon_arch(self) -> str:
        """Архитектура демона Docker (`amd64` или `arm64`) с кэшированием."""

        if self._cached_arch is not None:
            return self._cached_arch
        try:
            result = await self._runner.run(
                [self._docker, "info", "--format", "{{.Architecture}}"],
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=self._env(),
            )
        except CommandTimeoutError:
            return "amd64"
        if result.returncode == 0:
            self._cached_arch = normalize_docker_arch(
                result.stdout.decode("utf-8", errors="replace")
            )
            return self._cached_arch
        return "amd64"

    async def run_docker(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float = DAEMON_TIMEOUT_SECONDS,
    ) -> CommandResult:
        """Выполняет команду `docker` в окружении настроенного демона."""

        try:
            return await self._runner.run(
                [self._docker, *args],
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                env=self._env(),
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError("Демон Docker не ответил за отведённое время") from exc

    async def create_volume(
        self,
        name: str,
        *,
        run_id: str | None = None,
        resource_kind: str = RESOURCE_KIND_WORKSPACE_VOLUME,
        disk_quota_mb: int | None = None,
    ) -> str:
        """Создаёт управляемый daemon-local том с метками и опциональной квотой размера (D4)."""

        base_args = [
            "volume",
            "create",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--label",
            f"{RESOURCE_KIND_LABEL}={resource_kind}",
        ]
        if run_id:
            base_args += ["--label", f"{RUN_ID_LABEL}={run_id}"]

        if disk_quota_mb and disk_quota_mb > 0:
            quota_args = [*base_args, "--opt", "type=tmpfs", "--opt", f"o=size={disk_quota_mb}m"]
            # Пробуем создать том с квотой; при отказе драйвера — обычный локальный том.
            result = await self.run_docker([*quota_args, name])
            if result.returncode == 0:
                return name
            log.debug("sandbox.volume_quota_fallback", volume=name, reason=_daemon_message(result))

        result = await self.run_docker([*base_args, name])
        if result.returncode != 0:
            raise SandboxUnavailableError(_daemon_message(result))
        return name

    async def remove_volume(self, name: str) -> None:
        """Удаляет управляемый том Docker (идемпотентно, если том уже отсутствует)."""

        result = await self.run_docker(["volume", "rm", "-f", name])
        if result.returncode != 0 and not _is_missing_container(result):
            stderr_low = _stderr_text(result).lower()
            if "no such volume" not in stderr_low:
                log.warning(
                    "sandbox.volume_remove_failed", volume=name, error=_daemon_message(result)
                )

    async def create_internal_network(self, name: str, *, run_id: str | None = None) -> str:
        """Создаёт изолированную `--internal` сеть Docker без выхода во внешний интернет (D4)."""

        args = [
            "network",
            "create",
            "--internal",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--label",
            f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_INTERNAL_NETWORK}",
        ]
        if run_id:
            args += ["--label", f"{RUN_ID_LABEL}={run_id}"]
        args.append(name)
        result = await self.run_docker(args)
        if result.returncode != 0:
            raise SandboxUnavailableError(_daemon_message(result))
        return name

    async def remove_network(self, name: str) -> None:
        """Удаляет управляемую `--internal` сеть Docker (идемпотентно)."""

        result = await self.run_docker(["network", "rm", name])
        if result.returncode != 0:
            stderr_low = _stderr_text(result).lower()
            if "not found" not in stderr_low and "no such network" not in stderr_low:
                log.warning(
                    "sandbox.network_remove_failed", network=name, error=_daemon_message(result)
                )

    async def list_managed_networks(self) -> list[str]:
        """Имена всех управляемых `--internal` сетей для уборки (D4)."""

        result = await self.run_docker(
            [
                "network",
                "ls",
                "--filter",
                f"label={MANAGED_LABEL}=true",
                "--filter",
                f"label={RESOURCE_KIND_LABEL}={RESOURCE_KIND_INTERNAL_NETWORK}",
                "--format",
                "{{.Name}}",
            ]
        )
        if _is_daemon_error(result):
            raise SandboxUnavailableError(_daemon_message(result))
        if result.returncode != 0:
            return []
        return [
            line.strip()
            for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]

    async def list_managed_ephemeral_volumes(self) -> list[str]:
        """Имена эфемерных рабочих томов (не затрагивает `agent_binary` и `cache`, D4)."""

        result = await self.run_docker(
            [
                "volume",
                "ls",
                "--filter",
                f"label={MANAGED_LABEL}=true",
                "--filter",
                f"label={RESOURCE_KIND_LABEL}={RESOURCE_KIND_WORKSPACE_VOLUME}",
                "--format",
                "{{.Name}}",
            ]
        )
        if _is_daemon_error(result):
            raise SandboxUnavailableError(_daemon_message(result))
        if result.returncode != 0:
            return []
        return [
            line.strip()
            for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]

    async def stream_exec_to_file(
        self,
        container_name: str,
        command_args: Sequence[str],
        *,
        stdout_path: Path,
        max_bytes: int,
        timeout_seconds: float = 120.0,
        user: str | None = None,
    ) -> tuple[int, int, str]:
        """Потоково читает stdout `docker exec` в файл с жёстким лимитом байт."""

        args = [self._docker, "exec"]
        if user:
            args += ["--user", user]
        args += [container_name, *command_args]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_merged_env(self._env()),
        )
        written = 0
        stderr_chunks: list[bytes] = []

        async def _pump() -> None:
            nonlocal written
            stdout_pipe = proc.stdout
            stderr_pipe = proc.stderr
            if stdout_pipe is None or stderr_pipe is None:
                raise SandboxUnavailableError("Потоки docker exec недоступны")

            async def _read_err() -> None:
                while True:
                    chunk = await stderr_pipe.read(8192)
                    if not chunk:
                        break
                    if sum(len(c) for c in stderr_chunks) < 16384:
                        stderr_chunks.append(chunk)

            err_task = asyncio.create_task(_read_err())
            try:
                with stdout_path.open("wb") as out_file:
                    while True:
                        chunk = await stdout_pipe.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_bytes:
                            proc.kill()
                            await proc.wait()
                            raise ToolsError(f"Поток превысил предельный размер {max_bytes} байт")
                        out_file.write(chunk)
                await proc.wait()
            finally:
                await err_task

        try:
            await asyncio.wait_for(_pump(), timeout=timeout_seconds)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise SandboxExecTimeoutError(
                "Потоковая операция в песочнице не завершилась за отведённое время"
            ) from exc
        stderr_text = redact(b"".join(stderr_chunks).decode("utf-8", errors="replace"))
        return proc.returncode or 0, written, stderr_text

    async def stream_file_to_exec(
        self,
        container_name: str,
        command_args: Sequence[str],
        *,
        stdin_path: Path,
        timeout_seconds: float = 120.0,
        user: str | None = None,
    ) -> CommandResult:
        """Потоково подаёт файл в stdin `docker exec -i` без загрузки целиком в RAM."""

        args = [self._docker, "exec", "-i"]
        if user:
            args += ["--user", user]
        args += [container_name, *command_args]
        with stdin_path.open("rb") as in_file:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=in_file,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_merged_env(self._env()),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            except TimeoutError as exc:
                proc.kill()
                await proc.communicate()
                raise SandboxExecTimeoutError(
                    "Потоковая загрузка в песочницу не завершилась за отведённое время"
                ) from exc
        return CommandResult(returncode=proc.returncode or 0, stdout=stdout, stderr=stderr)

    def _write_workspace_marker(self, spec: SandboxSpec) -> Path | None:
        """Метка рабочей копии для проверки на хосте демона (D6).

        Метка нужна только в режиме `remote`: демон на отдельном хосте монтирует путь
        своего хоста, и без метки нельзя отличить рабочую копию от пустого каталога,
        который создал сам демон. Метка удаляется сразу после проверки, и код агента
        её не видит.
        """

        if not self._daemon.is_remote:
            return None
        marker = workspace_marker_path(spec.workspace_path)
        marker.write_text(spec.run_id.hex if spec.run_id is not None else "", encoding="utf-8")
        return marker

    async def _check_workspace_on_daemon(self, container_name: str, spec: SandboxSpec) -> None:
        """Проверяет, что рабочая копия доступна демону по ожидаемому пути (D6).

        На отдельном хосте демон монтирует путь своего хоста: если пути не совпадают,
        контейнер получает пустой каталог, и песочница не считается рабочей.
        """

        args = [
            self._docker,
            "exec",
            container_name,
            "sh",
            "-c",
            f"test -f /workspace/{WORKSPACE_MARKER}",
        ]
        try:
            result = await self._runner.run(
                args, timeout_seconds=DAEMON_TIMEOUT_SECONDS, env=self._env()
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError("Демон Docker не ответил за отведённое время") from exc
        if result.returncode == 0:
            return
        log.warning(
            "sandbox.workspace_path_mismatch",
            docker_mode=self._daemon.mode,
            docker_address=self._daemon.safe_address,
            workspace_path=spec.workspace_path,
        )
        await self.stop(container_name)
        raise SandboxUnavailableError("Рабочая копия недоступна на хосте демона по ожидаемому пути")

    def host_path(self, path: str) -> str:
        """Путь на хосте для монтирования каталога песочниц."""

        if self._daemon.is_remote:
            # Демон на отдельном хосте: путь рабочей копии должен совпадать на
            # обоих хостах, иначе монтируется пустой каталог (D6).
            return path
        if self._host_root is None or self._sandbox_root is None:
            return path
        if path == self._sandbox_root:
            return self._host_root
        prefix = self._sandbox_root + os.sep
        if path.startswith(prefix):
            return self._host_root + path[len(self._sandbox_root) :]
        return path

    async def start(self, spec: SandboxSpec) -> str:
        """Запускает усиленный контейнер песочницы и возвращает его имя (v2, D4)."""

        name, run_label = container_identity(spec.run_id)
        use_volume = bool(spec.workspace_volume)
        args = [
            self._docker,
            "run",
            "-d",
            "--name",
            name,
            "--network",
            spec.network,
        ]
        if spec.read_only_rootfs:
            args.append("--read-only")
        args += [
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--ipc",
            spec.ipc_mode,
            "--ulimit",
            f"nofile={spec.nofile_limit}:{spec.nofile_limit}",
            "--memory",
            spec.memory,
            "--cpus",
            spec.cpus,
            "--pids-limit",
            str(spec.pids_limit),
            "--user",
            spec.user,
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={spec.tmpfs_size_mb}m",  # noqa: S108 - tmpfs контейнера
            "--tmpfs",
            run_dir_tmpfs(spec.mcp_uid),
            "-e",
            "GIT_OPTIONAL_LOCKS=0",
            "-e",
            f"{CONTAINER_MODE_ENV}={self._daemon.mode}",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--label",
            f"{RESOURCE_KIND_LABEL}={spec.resource_kind}",
            "--label",
            f"{SANDBOX_LABEL}=true",
            "--label",
            f"{RUN_ID_LABEL}={run_label}",
            "--workdir",
            "/workspace",
        ]
        if use_volume:
            args += ["-v", f"{spec.workspace_volume}:/workspace"]
        else:
            args += ["-v", f"{self.host_path(spec.workspace_path)}:/workspace"]
        if spec.agent_volume:
            args += ["-v", f"{spec.agent_volume}:/opt/berry:ro"]
        if spec.mirror_path and not use_volume:
            args += ["-v", f"{self.host_path(spec.mirror_path)}:{spec.mirror_path}:ro"]
        for mount in spec.extra_mounts:
            args += ["-v", mount]
        for env_key, env_value in spec.extra_env:
            args += ["-e", f"{env_key}={env_value}"]
        args += [spec.image, *KEEPALIVE_COMMAND]
        marker = None if use_volume else self._write_workspace_marker(spec)
        try:
            try:
                result = await self._runner.run(
                    args, timeout_seconds=DAEMON_TIMEOUT_SECONDS, env=self._env()
                )
            except CommandTimeoutError as exc:
                raise SandboxUnavailableError(
                    "Демон Docker не ответил за отведённое время"
                ) from exc
            if result.returncode != 0:
                raise SandboxUnavailableError(_daemon_message(result))
            log.info(
                "sandbox.container_started",
                container=name,
                image=spec.image,
                docker_mode=self._daemon.mode,
                docker_address=self._daemon.safe_address,
                network_mode=spec.network,
                mount_mode="volume" if use_volume else "bind",
            )
            if self._daemon.is_remote and not use_volume:
                await self._check_workspace_on_daemon(name, spec)
            return name
        finally:
            remove_workspace_marker(marker)

    async def exec(
        self,
        container_name: str,
        command: str,
        *,
        timeout_seconds: float,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в контейнере с таймаутом и обрезкой вывода."""

        # Расширенных прав нет ни у одной команды: контейнер запущен с
        # `--cap-drop ALL`, а файлы секретов принадлежат uid MCP-сервера (D5, D8).
        args = [self._docker, "exec", "-i"]
        if user:
            args += ["--user", user]
        args += [
            container_name,
            "timeout",
            "-k",
            str(TIMEOUT_KILL_SECONDS),
            f"{timeout_seconds:g}",
            "sh",
            "-c",
            command,
        ]
        started = self._clock()
        try:
            result = await self._runner.run(
                args,
                stdin=stdin,
                timeout_seconds=timeout_seconds + HOST_TIMEOUT_GRACE_SECONDS,
                env=self._env(),
            )
        except CommandTimeoutError as exc:
            raise SandboxExecTimeoutError(
                "Команда в песочнице не завершилась за отведённое время"
            ) from exc
        duration_ms = int((self._clock() - started) * 1000)
        if _is_daemon_error(result):
            raise SandboxUnavailableError(_daemon_message(result))
        if _is_timeout_result(result.returncode, duration_ms, timeout_seconds):
            raise SandboxExecTimeoutError(
                "Команда в песочнице превысила отведённое время и была прервана"
            )
        stdout, stdout_truncated = truncate_output(result.stdout, self._output_max_bytes)
        stderr, stderr_truncated = truncate_output(result.stderr, self._output_max_bytes)
        return ExecResult(
            exit_code=result.returncode,
            stdout=redact(stdout),
            stderr=redact(stderr),
            duration_ms=duration_ms,
            truncated=stdout_truncated or stderr_truncated,
        )

    async def spawn(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        """Запускает долгоживущий процесс в контейнере."""

        process = await self.spawn_process(container_name, command, user=user)
        return SandboxProcess(
            container_name=container_name,
            command=command,
            started_at=datetime.now(UTC),
            pid=process.pid,
        )

    async def spawn_process(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SpawnedProcess:
        """Запускает долгоживущий процесс и отдаёт его вместе с потоками (D8).

        Потоки процесса нужны stdio-серверу MCP: обмен идёт через stdin и stdout
        процесса, без промежуточных файлов в контейнере.
        """

        args = [self._docker, "exec", "-i"]
        if user:
            args += ["--user", user]
        args += [container_name, "sh", "-c", command]
        process = await self._runner.spawn(args, env=self._env())
        self._processes.setdefault(container_name, []).append(process)
        return process

    async def stop(self, container_name: str) -> None:
        """Останавливает и удаляет контейнер песочницы."""

        for process in self._processes.pop(container_name, []):
            process.terminate()
        try:
            result = await self._runner.run(
                [self._docker, "rm", "-f", container_name],
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=self._env(),
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError("Демон Docker не ответил за отведённое время") from exc
        if result.returncode != 0 and not _is_missing_container(result):
            raise SandboxUnavailableError(_daemon_message(result))
        log.info("sandbox.container_stopped", container=container_name)

    async def is_running(self, container_name: str) -> bool:
        """Жив ли контейнер песочницы."""

        try:
            result = await self._runner.run(
                [self._docker, "inspect", "-f", "{{.State.Running}}", container_name],
                timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                env=self._env(),
            )
        except CommandTimeoutError as exc:
            raise SandboxUnavailableError("Демон Docker не ответил за отведённое время") from exc
        if result.returncode != 0:
            if _is_missing_container(result):
                return False
            if _is_daemon_error(result):
                raise SandboxUnavailableError(_daemon_message(result))
            return False
        return result.stdout.strip() == b"true"

    async def list_sandbox_containers(self) -> list[str]:
        """Имена всех управляемых контейнеров (`berry.managed=true` или `berry.sandbox=true`)."""

        found: set[str] = set()
        for label_filter in (f"label={MANAGED_LABEL}=true", f"label={SANDBOX_LABEL}=true"):
            try:
                result = await self._runner.run(
                    [
                        self._docker,
                        "ps",
                        "-a",
                        "--filter",
                        label_filter,
                        "--format",
                        "{{.Names}}",
                    ],
                    timeout_seconds=DAEMON_TIMEOUT_SECONDS,
                    env=self._env(),
                )
            except CommandTimeoutError as exc:
                raise SandboxUnavailableError(
                    "Демон Docker не ответил за отведённое время"
                ) from exc
            if _is_daemon_error(result):
                raise SandboxUnavailableError(_daemon_message(result))
            names = result.stdout.decode("utf-8", errors="replace")
            for line in names.splitlines():
                stripped = line.strip()
                if stripped:
                    found.add(stripped)
        return sorted(found)

    async def process_for(self, container_name: str) -> SpawnedProcess | None:
        """Последний запущенный процесс контейнера: нужен MCP-серверу stdio (D8)."""

        processes = self._processes.get(container_name)
        if not processes:
            return None
        return processes[-1]


async def check_sandbox_daemon(settings: Settings) -> DaemonStatus:
    """Проверяет демон песочницы по настройкам и фиксирует результат (D7).

    Недоступный демон не останавливает воркер: тулзы песочницы отвечают кодом
    `sandbox_unavailable`, а результат проверки виден в логе и метриках. В лог
    попадает только вид адреса демона: учётные данные наружу не выдаются (D3).
    """

    daemon = sandbox_daemon(settings)
    driver = DockerSandboxDriver(daemon=daemon)
    status = await driver.daemon_status()
    record_sandbox_daemon(reachable=status.reachable, mode=daemon.mode)
    log.info(
        "sandbox.daemon_checked",
        docker_mode=daemon.mode,
        docker_address=daemon.safe_address,
        reachable=status.reachable,
        rootless=status.rootless,
        version=status.version,
        error=status.error,
    )
    return status
