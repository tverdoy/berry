"""Менеджер песочницы хода: ленивое создание, состояние в БД и остановка (D5).

Песочница создаётся при первом обращении, её состояние пишется в `sandbox_runs`, а события
`sandbox.run_started`, `sandbox.run_stopped` и `sandbox.run_failed` публикуются в той же
транзакции, что и изменение состояния (D3, D10).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import SANDBOX_DOCKER_MODE_ROOTLESS, Settings, get_settings
from app.core.logging import get_logger
from app.core.redaction import MASK
from app.events.publisher import publish
from app.observability.metrics import record_sandbox_exec, record_sandbox_run
from app.observability.tracing import start_span
from app.tools.contracts import (
    SANDBOX_CREATING,
    SANDBOX_FAILED,
    SANDBOX_RUNNING,
    SANDBOX_STOPPED,
    ExecResult,
    SandboxChannel,
    SandboxDriver,
    SandboxProcess,
    SandboxRunInfo,
    SandboxSpec,
    ToolRunContext,
    ToolsError,
)
from app.tools.events import (
    SANDBOX_RUN_FAILED,
    SANDBOX_RUN_STARTED,
    SANDBOX_RUN_STOPPED,
)
from app.tools.models import AgentToolCall, ProjectRepository, SandboxRun
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import (
    SandboxExecTimeoutError,
    SandboxUnavailableError,
    SpawnedProcess,
)
from app.tools.sandbox.git import (
    HostGitService,
    RepositoryConfig,
    repository_config,
    sandbox_branch,
)

log = get_logger(__name__)

# Фабрика сессии БД: менеджер открывает короткие транзакции состояния песочницы.
SessionFactory = Callable[[], AsyncSession]

# Причина отказа песочницы: демон недоступен или рабочая копия не подготовлена.
REASON_SANDBOX_UNAVAILABLE = "sandbox_unavailable"

# Срок ожидания завершения процесса при закрытии канала.
CHANNEL_CLOSE_TIMEOUT_SECONDS = 5.0


class SandboxChannelClosedError(ToolsError):
    """Процесс песочницы завершился: канал больше не принимает обмен."""

    status_code = 503
    code = "sandbox_channel_closed"
    message = "Процесс песочницы завершился"


@runtime_checkable
class ProcessSpawner(Protocol):
    """Драйвер песочницы, отдающий потоки запущенного процесса (D8)."""

    async def spawn_process(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SpawnedProcess: ...


class ProcessChannel:
    """Построчный канал к процессу песочницы: stdin и stdout процесса (D8).

    Промежуточных файлов в контейнере нет: запрос уходит в stdin процесса,
    ответ приходит из stdout.
    """

    def __init__(self, process: SpawnedProcess) -> None:
        self._process = process

    async def write_line(self, line: str) -> None:
        """Пишет строку запроса в stdin процесса."""

        writer = self._process.stdin
        if writer is None:
            raise SandboxChannelClosedError("Процесс песочницы не принимает ввод")
        writer.write(line.encode("utf-8") + b"\n")
        await writer.drain()

    async def read_line(self) -> str:
        """Читает строку ответа из stdout процесса."""

        reader = self._process.stdout
        if reader is None:
            raise SandboxChannelClosedError("Процесс песочницы не отдаёт вывод")
        raw = await reader.readline()
        if not raw:
            raise SandboxChannelClosedError("Процесс песочницы завершился")
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    async def aclose(self) -> None:
        """Закрывает потоки и останавливает процесс."""

        writer = self._process.stdin
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        self._process.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._process.wait(), timeout=CHANNEL_CLOSE_TIMEOUT_SECONDS)


@dataclass(slots=True)
class SandboxState:
    """Состояние песочницы хода, известное менеджеру."""

    id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    workspace_id: uuid.UUID
    workspace_path: Path
    branch: str | None = None
    base_commit: str | None = None
    mirror_path: Path | None = None
    container_name: str | None = None
    started_at: datetime | None = None


class SandboxManagerImpl:
    """Менеджер песочницы хода: ленивое создание, запись состояния и остановка.

    Менеджер живёт в рамках хода: одна песочница на ход, остановка — в любом исходе
    хода (успех, отказ, отмена, таймаут) (D5).
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        driver: SandboxDriver,
        git: HostGitService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._driver = driver
        self._git = git
        self._settings = settings or get_settings()
        self._state: SandboxState | None = None
        self._secrets: list[str] = []

    @property
    def sandbox_root(self) -> Path:
        """Корень каталога песочниц: зеркала и рабочие копии."""

        return Path(self._settings.sandbox_root).resolve()

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        """Создаёт песочницу при первом обращении и возвращает её состояние."""

        state = self._state
        if state is not None:
            await self._link_call(ctx, state)
            return self._info(state)
        root = self.sandbox_root
        root.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4()
        workspace = root / "runs" / str(run_id) / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        state = SandboxState(
            id=run_id,
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
            workspace_path=workspace,
        )
        self._state = state
        await self._create_record(state)
        try:
            await self._prepare_workspace(ctx, state)
            await self._start_container(state)
        except Exception as exc:
            # Любой отказ создания оформляется состоянием failed и событием отказа.
            code = getattr(exc, "code", REASON_SANDBOX_UNAVAILABLE)
            await self._mark_failed(state, str(code))
            self._state = None
            raise
        await self._link_call(ctx, state)
        return self._info(state)

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в песочнице хода, создавая её при необходимости."""

        state = await self._ensure_state(ctx)
        container = self._require_container(state)
        limit = (
            timeout_seconds
            if timeout_seconds is not None
            else float(self._settings.sandbox_exec_timeout_seconds)
        )
        with start_span(
            "sandbox.exec",
            attributes={
                "sandbox.run_id": str(state.id),
                "sandbox.container": container,
                "sandbox.docker_mode": self._docker_mode(),
            },
        ):
            try:
                result = await self._driver.exec(
                    container, command, timeout_seconds=limit, user=user, stdin=stdin
                )
            except SandboxExecTimeoutError:
                record_sandbox_exec(result="timeout", duration=limit)
                raise
            except ToolsError:
                record_sandbox_exec(result="error", duration=limit)
                raise
        record_sandbox_exec(
            result="success" if result.exit_code == 0 else "error",
            duration=result.duration_ms / 1000,
        )
        return self._mask_secrets(result)

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        """Запускает долгоживущий процесс в песочнице хода."""

        state = await self._ensure_state(ctx)
        container = self._require_container(state)
        return await self._driver.spawn(container, command, user=user)

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        """Открывает построчный канал к процессу в песочнице хода (D8).

        Канал работает поверх потоков процесса: stdio-сервер MCP пишет в stdin и
        читает stdout процесса, запущенного от своего uid.
        """

        state = await self._ensure_state(ctx)
        container = self._require_container(state)
        if not isinstance(self._driver, ProcessSpawner):
            raise ToolsError("Драйвер песочницы не умеет открывать канал процесса")
        process = await self._driver.spawn_process(container, command, user=user)
        return ProcessChannel(process)

    async def stop(self, reason: str) -> None:
        """Останавливает песочницу с указанием причины."""

        state = self._state
        if state is None:
            return
        self._state = None
        if state.container_name:
            try:
                await self._driver.stop(state.container_name)
            except ToolsError as exc:
                log.warning("sandbox.stop_failed", container=state.container_name, error=str(exc))
        await self._stop_record(state, reason)
        record_sandbox_run(result="success", duration=_elapsed_seconds(state.started_at))

    async def _link_call(self, ctx: ToolRunContext, state: SandboxState) -> None:
        """Привязывает вызов тулза к песочнице хода (D2, D14).

        Песочница одна на ход, поэтому привязка выполняется при каждом обращении,
        включая обращение к уже созданной песочнице. У контекста обнаружения MCP
        строки вызова нет — обновление ничего не меняет.
        """

        async with self._write() as session:
            await session.execute(
                update(AgentToolCall)
                .where(AgentToolCall.id == ctx.tool_call_id)
                .values(sandbox_run_id=state.id)
                .execution_options(synchronize_session=False)
            )

    async def _ensure_state(self, ctx: ToolRunContext) -> SandboxState:
        await self.ensure(ctx)
        state = self._state
        if state is None:
            raise ToolsError("Песочница не создана")
        return state

    def _require_container(self, state: SandboxState) -> str:
        container = state.container_name
        if container is None:
            raise ToolsError("Контейнер песочницы не запущен")
        return container

    def _info(self, state: SandboxState) -> SandboxRunInfo:
        return SandboxRunInfo(
            id=state.id,
            status=SANDBOX_RUNNING if state.container_name else SANDBOX_CREATING,
            workspace_path=str(state.workspace_path),
            branch=state.branch,
            container_name=state.container_name,
            base_commit=state.base_commit,
            image=self._settings.sandbox_image,
            sandbox_uid=self._sandbox_ids()[0],
        )

    async def _load_repository(self, ctx: ToolRunContext) -> RepositoryConfig | None:
        """Настройки репозитория проекта: без них песочница получает пустой каталог."""

        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ProjectRepository).where(ProjectRepository.project_id == ctx.project_id)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return repository_config(row)

    async def _prepare_workspace(self, ctx: ToolRunContext, state: SandboxState) -> None:
        """Готовит рабочую копию: ветка песочницы в зеркале репозитория проекта."""

        if self._git is None:
            return
        config = await self._load_repository(ctx)
        if config is None:
            return
        branch = sandbox_branch(ctx.session_id, ctx.turn_id)
        worktree = await self._git.prepare_worktree(
            config=config, workspace=state.workspace_path, branch=branch
        )
        state.branch = worktree.branch
        state.base_commit = worktree.base_commit
        state.mirror_path = worktree.mirror_path
        if config.token:
            self._secrets.append(config.token)

    async def _start_container(self, state: SandboxState) -> None:
        """Запускает контейнер песочницы и переводит запись в состояние running."""

        self._check_workspace_owner(state)
        spec = SandboxSpec(
            image=self._settings.sandbox_image,
            workspace_path=str(state.workspace_path),
            mirror_path=str(state.mirror_path) if state.mirror_path else None,
            memory=self._settings.sandbox_memory,
            cpus=self._settings.sandbox_cpus,
            pids_limit=self._settings.sandbox_pids_limit,
            user=self._sandbox_user(),
            timeout_seconds=float(self._settings.sandbox_exec_timeout_seconds),
            network="none",
            run_id=state.id,
            mcp_uid=self._settings.sandbox_mcp_uid,
        )
        container = await self._driver.start(spec)
        state.container_name = container
        state.started_at = datetime.now(UTC)
        await self._start_record(state)

    def _check_workspace_owner(self, state: SandboxState) -> None:
        """Владелец рабочей копии в профиле rootless (D5).

        Код агента в песочнице работает от пользователя воркера: если рабочая копия
        принадлежит другому пользователю, контейнер не сможет в неё писать, и
        песочница не считается рабочей.
        """

        if self._settings.sandbox_docker_mode != SANDBOX_DOCKER_MODE_ROOTLESS:
            return
        expected = self._settings.sandbox_uid
        if expected is None:
            return
        try:
            owner = state.workspace_path.stat().st_uid
        except OSError:
            return
        if owner != expected:
            log.warning(
                "sandbox.workspace_owner_mismatch",
                docker_mode=self._settings.sandbox_docker_mode,
                owner_uid=owner,
                expected_uid=expected,
            )
            raise SandboxUnavailableError(
                "Рабочая копия принадлежит другому пользователю: "
                "в режиме rootless код агента работает от владельца каталога песочниц"
            )

    def _docker_mode(self) -> str:
        """Режим запуска демона песочницы: попадает в запись, событие и span (D3)."""

        return sandbox_daemon(self._settings).mode

    def _sandbox_user(self) -> str:
        """Пользователь контейнера: настройки оператора, иначе владелец каталога (D5)."""

        uid, gid = self._sandbox_ids()
        return f"{uid}:{gid}"

    def _sandbox_ids(self) -> tuple[int, int]:
        """uid и gid процесса кода агента в контейнере (D5).

        Заданные настройки важнее владельца каталога песочниц: в типовой развёртке
        каталог принадлежит root, и код агента исполняется в контейнере как root —
        тогда uid MCP-сервера не отличается от uid кода агента и изоляция секретов
        не работает.
        """

        settings = self._settings
        uid = settings.sandbox_uid
        gid = settings.sandbox_gid
        if uid is not None and gid is not None:
            return uid, gid
        owner_uid, owner_gid = self._sandbox_root_owner()
        return (uid if uid is not None else owner_uid, gid if gid is not None else owner_gid)

    def _sandbox_root_owner(self) -> tuple[int, int]:
        """Владелец каталога песочниц: запасной источник uid и gid."""

        try:
            stat = self.sandbox_root.stat()
        except OSError:
            return 1000, 1000
        return stat.st_uid, stat.st_gid

    def _mask_secrets(self, result: ExecResult) -> ExecResult:
        """Маскирует значения известных секретов в выводе команды (D5)."""

        if not self._secrets:
            return result
        stdout = result.stdout
        stderr = result.stderr
        for secret in self._secrets:
            if secret:
                stdout = stdout.replace(secret, MASK)
                stderr = stderr.replace(secret, MASK)
        return ExecResult(
            exit_code=result.exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=result.duration_ms,
            truncated=result.truncated,
        )

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[AsyncSession]:
        """Короткая транзакция состояния песочницы: коммит на выходе."""

        session = self._session_factory()
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        finally:
            await session.close()

    async def _create_record(self, state: SandboxState) -> None:
        """Запись песочницы в состоянии creating."""

        async with self._write() as session:
            run = SandboxRun(
                id=state.id,
                session_id=state.session_id,
                turn_id=state.turn_id,
                status=SANDBOX_CREATING,
                image=self._settings.sandbox_image,
                workspace_path=str(state.workspace_path),
                branch=state.branch,
                base_commit=state.base_commit,
                docker_mode=self._docker_mode(),
            )
            session.add(run)
            await session.flush()

    async def _start_record(self, state: SandboxState) -> None:
        """Переход в running и событие запуска в одной транзакции."""

        async with self._write() as session:
            run = await session.get(SandboxRun, state.id)
            if run is None:
                return
            run.status = SANDBOX_RUNNING
            run.container_name = state.container_name
            run.branch = state.branch
            run.base_commit = state.base_commit
            run.started_at = state.started_at
            await session.flush()
            await publish(
                session,
                event_type=SANDBOX_RUN_STARTED,
                payload={
                    "entity_id": str(state.id),
                    "session_id": str(state.session_id),
                    "turn_id": str(state.turn_id),
                    "image": self._settings.sandbox_image,
                    "branch": state.branch,
                    "docker_mode": self._docker_mode(),
                },
                idempotency_key=f"sandbox_run:{state.id}:started",
                workspace_id=state.workspace_id,
            )

    async def _stop_record(self, state: SandboxState, reason: str) -> None:
        """Переход в stopped и событие остановки в одной транзакции."""

        async with self._write() as session:
            run = await session.get(SandboxRun, state.id)
            if run is None:
                return
            run.status = SANDBOX_STOPPED
            run.reason = reason
            run.finished_at = datetime.now(UTC)
            duration_ms = _duration_ms(state.started_at, run.finished_at)
            await session.flush()
            await publish(
                session,
                event_type=SANDBOX_RUN_STOPPED,
                payload={
                    "entity_id": str(state.id),
                    "session_id": str(state.session_id),
                    "turn_id": str(state.turn_id),
                    "status": SANDBOX_STOPPED,
                    "duration_ms": duration_ms,
                    "reason": reason,
                },
                idempotency_key=f"sandbox_run:{state.id}:stopped",
                workspace_id=state.workspace_id,
            )

    async def _mark_failed(self, state: SandboxState, error_code: str) -> None:
        """Переход в failed и событие отказа в одной транзакции."""

        record_sandbox_run(result="failed", duration=_elapsed_seconds(state.started_at))
        async with self._write() as session:
            run = await session.get(SandboxRun, state.id)
            if run is not None:
                run.status = SANDBOX_FAILED
                run.reason = error_code
                run.finished_at = datetime.now(UTC)
            await session.flush()
            await publish(
                session,
                event_type=SANDBOX_RUN_FAILED,
                payload={
                    "entity_id": str(state.id),
                    "session_id": str(state.session_id),
                    "turn_id": str(state.turn_id),
                    "error_code": error_code,
                },
                idempotency_key=f"sandbox_run:{state.id}:failed",
                workspace_id=state.workspace_id,
            )


def _elapsed_seconds(started_at: datetime | None) -> float:
    """Длительность песочницы в секундах: для метрик наблюдаемости (D12)."""

    if started_at is None:
        return 0.0
    return (datetime.now(UTC) - started_at).total_seconds()


def _duration_ms(started_at: datetime | None, finished_at: datetime | None) -> int | None:
    """Длительность песочницы в миллисекундах."""

    if started_at is None or finished_at is None:
        return None
    return int((finished_at - started_at).total_seconds() * 1000)
