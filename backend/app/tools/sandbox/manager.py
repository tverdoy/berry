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
from typing import Any, Protocol, runtime_checkable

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
from app.tools.hooks import get_task_git_hook
from app.tools.models import AgentToolCall, ProjectRepository, SandboxRun
from app.tools.sandbox.agent_client import (
    SandboxAgentClient,
    agent_binary_path,
    detect_daemon_arch,
    ensure_agent_volume,
)
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import (
    DockerSandboxDriver,
    SandboxExecTimeoutError,
    SandboxUnavailableError,
    SpawnedProcess,
    SubprocessCommandRunner,
)
from app.tools.sandbox.git import (
    WIP_REF_PREFIX,
    WIP_TARBALL_PREFIX,
    HostGitService,
    RepositoryConfig,
    delete_wip_tarball,
    repository_config,
    restore_wip_tarball,
    session_branch,
    snapshot_wip_tarball,
    task_branch,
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
    workspace_volume: str | None = None
    agent_volume: str | None = None
    internal_network: str | None = None
    sidecar_containers: tuple[str, ...] = ()
    network_mode: str = "none"
    mount_mode: str = "bind"
    image: str = ""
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
        self._ensure_lock = asyncio.Lock()

    async def agent_client(self, ctx: ToolRunContext) -> SandboxAgentClient | None:
        """Возвращает `SandboxAgentClient`, если контейнер поднят с томом `berry-sandbox-agent`."""

        state = await self._ensure_state(ctx)
        if not state.agent_volume or not state.container_name:
            return None
        if not isinstance(self._driver, DockerSandboxDriver):
            return None
        return SandboxAgentClient(
            state.container_name,
            runner=self._driver._runner,
            daemon=self._driver._daemon,
            docker_binary=self._driver._docker,
            user=self._sandbox_user(),
            default_timeout_seconds=float(self._settings.sandbox_exec_timeout_seconds),
            secrets=self._secrets,
        )

    @property
    def sandbox_root(self) -> Path:
        """Корень каталога песочниц: зеркала и рабочие копии."""

        return Path(self._settings.sandbox_root).resolve()

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        """Создаёт песочницу при первом обращении с защитой от гонок запуска (`asyncio.Lock`)."""

        async with self._ensure_lock:
            state = self._state
            if state is not None:
                await self._link_call(ctx, state)
                return self._info(state)
            root = self.sandbox_root
            root.mkdir(parents=True, exist_ok=True)
            run_id = uuid.uuid4()
            workspace = root / "runs" / str(run_id) / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            use_volume = self._should_use_volume()
            state = SandboxState(
                id=run_id,
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                workspace_id=ctx.workspace_id,
                workspace_path=workspace,
                mount_mode="volume" if use_volume else "bind",
                image=self._settings.sandbox_image,
            )
            self._state = state
            await self._create_record(state)
            try:
                await self._prepare_workspace(ctx, state)
                await self._start_container(state, ctx)
            except Exception as exc:
                # Любой отказ создания оформляется состоянием failed и событием отказа.
                code = getattr(exc, "code", REASON_SANDBOX_UNAVAILABLE)
                await self._cleanup_state_resources(state)
                await self._mark_failed(state, str(code))
                self._state = None
                raise
            await self._link_call(ctx, state)
            return self._info(state)

    def _should_use_volume(self) -> bool:
        """В `rootless`/`remote` используется daemon-local том (без NFS и UID-конфликтов)."""

        daemon = sandbox_daemon(self._settings)
        if daemon.mode not in (SANDBOX_DOCKER_MODE_ROOTLESS, "remote"):
            return False
        return hasattr(self._driver, "create_volume")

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
        """Останавливает песочницу и убирает ресурсы в порядке containers -> networks -> volumes."""

        state = self._state
        if state is None:
            return
        self._state = None
        await self._cleanup_state_resources(state)
        await self._stop_record(state, reason)
        record_sandbox_run(result="success", duration=_elapsed_seconds(state.started_at))

    async def _cleanup_state_resources(self, state: SandboxState) -> None:
        """Детерминированная уборка ресурсов запуска: контейнеры -> сети -> эфемерные тома (D4)."""

        containers: list[str] = []
        if state.container_name:
            containers.append(state.container_name)
        containers.extend(state.sidecar_containers)
        for container in containers:
            try:
                await self._driver.stop(container)
            except ToolsError as exc:
                log.warning("sandbox.stop_failed", container=container, error=str(exc))
        if state.internal_network and hasattr(self._driver, "remove_network"):
            with contextlib.suppress(Exception):
                await self._driver.remove_network(state.internal_network)
        if state.workspace_volume and hasattr(self._driver, "remove_volume"):
            with contextlib.suppress(Exception):
                await self._driver.remove_volume(state.workspace_volume)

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
            image=state.image or self._settings.sandbox_image,
            sandbox_uid=self._sandbox_ids()[0],
            workspace_volume=state.workspace_volume,
            network_mode=state.network_mode,
            mount_mode=state.mount_mode,
            docker_mode=self._docker_mode(),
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

    async def _resolve_branch(self, ctx: ToolRunContext) -> str:
        """Персистентная ветка задачи (`berry/task-<id>`) или сессии (`berry/session-<id>`)."""

        from app.agent.models import AgentSession

        hook = get_task_git_hook()
        async with self._write() as session:
            if hook is not None:
                resolved = await hook.resolve_task_branch(session, session_id=ctx.session_id)
                if resolved:
                    return resolved
            agent_session = await session.get(AgentSession, ctx.session_id)
            if agent_session is not None and agent_session.task_id is not None:
                return task_branch(agent_session.task_id)
        return session_branch(ctx.session_id)

    async def snapshot_wip(self, turn_id: uuid.UUID) -> str | None:
        """Сохраняет незакоммиченные правки текущей песочницы в WIP-снимок для durable suspend."""

        state = self._state
        if state is None:
            return None
        if state.mirror_path is not None and self._git is not None:
            return await self._git.snapshot_wip(
                workspace=state.workspace_path,
                mirror_path=state.mirror_path,
                turn_id=turn_id,
            )
        return snapshot_wip_tarball(
            state.workspace_path,
            sandbox_root=self.sandbox_root,
            turn_id=turn_id,
        )

    async def _load_turn_wip_ref(self, turn_id: uuid.UUID) -> str | None:
        from app.agent.models import AgentTurn

        async with self._session_factory() as session:
            turn = await session.get(AgentTurn, turn_id)
            return turn.wip_ref if turn is not None else None

    async def _prepare_workspace(self, ctx: ToolRunContext, state: SandboxState) -> None:
        """Готовит рабочую копию на персистентной ветке задачи/сессии и восстанавливает WIP."""

        wip_ref = await self._load_turn_wip_ref(ctx.turn_id)
        if self._git is None:
            if wip_ref and wip_ref.startswith(WIP_TARBALL_PREFIX):
                restore_wip_tarball(
                    state.workspace_path, sandbox_root=self.sandbox_root, wip_ref=wip_ref
                )
            return
        config = await self._load_repository(ctx)
        if config is None:
            if wip_ref and wip_ref.startswith(WIP_TARBALL_PREFIX):
                restore_wip_tarball(
                    state.workspace_path, sandbox_root=self.sandbox_root, wip_ref=wip_ref
                )
            return
        branch = await self._resolve_branch(ctx)
        worktree = await self._git.prepare_worktree(
            config=config, workspace=state.workspace_path, branch=branch
        )
        state.branch = worktree.branch
        state.base_commit = worktree.base_commit
        state.mirror_path = worktree.mirror_path
        if wip_ref and wip_ref.startswith(WIP_REF_PREFIX):
            await self._git.restore_wip(
                workspace=state.workspace_path,
                mirror_path=worktree.mirror_path,
                wip_ref=wip_ref,
            )
        if config.token:
            self._secrets.append(config.token)

    async def _load_environment(self, project_id: uuid.UUID) -> Any | None:
        """Читает одобренную конфигурацию среды проекта (если настроена)."""

        from app.tools.environments import get_project_environment

        async with self._session_factory() as session:
            env_row = await get_project_environment(session, project_id=project_id)
            if env_row is None or env_row.approved_by is None:
                return None
            session.expunge(env_row)
            return env_row

    async def _start_container(
        self, state: SandboxState, ctx: ToolRunContext | None = None
    ) -> None:
        """Запускает усиленный контейнер песочницы (+ Phase 2 sidecars в `--internal` сети)."""

        env_cfg = await self._load_environment(ctx.project_id) if ctx is not None else None
        image = state.image or self._settings.sandbox_image
        memory = self._settings.sandbox_memory
        cpus = self._settings.sandbox_cpus
        pids_limit = self._settings.sandbox_pids_limit
        disk_quota_mb = self._settings.sandbox_disk_quota_mb
        if env_cfg is not None:
            image = env_cfg.built_image_tag or env_cfg.base_image
            state.image = image
            memory = f"{env_cfg.memory_mb}m"
            cpus = env_cfg.cpu_limit
            pids_limit = env_cfg.pids_limit
            disk_quota_mb = env_cfg.disk_quota_mb
            if env_cfg.sidecars and hasattr(self._driver, "create_internal_network"):
                from app.tools.environments import start_environment_sidecars

                net_name, sidecar_names = await start_environment_sidecars(
                    self._driver,  # type: ignore[arg-type]
                    sidecars=list(env_cfg.sidecars),
                    run_id=state.id,
                )
                state.internal_network = net_name
                state.sidecar_containers = sidecar_names
                state.network_mode = "internal"

        if state.mount_mode == "bind":
            self._check_workspace_owner(state)
        elif hasattr(self._driver, "create_volume"):
            vol_name = f"berry-ws-{state.id.hex}"
            state.workspace_volume = await self._driver.create_volume(
                vol_name,
                run_id=state.id.hex,
                disk_quota_mb=disk_quota_mb,
            )
        state.agent_volume = await self._prepare_agent_volume()
        spec = SandboxSpec(
            image=image,
            workspace_path=str(state.workspace_path),
            mirror_path=str(state.mirror_path) if state.mirror_path else None,
            memory=memory,
            cpus=cpus,
            pids_limit=pids_limit,
            user=self._sandbox_user(),
            timeout_seconds=float(self._settings.sandbox_exec_timeout_seconds),
            network=state.internal_network or state.network_mode,
            run_id=state.id,
            mcp_uid=self._settings.sandbox_mcp_uid,
            read_only_rootfs=True,
            ipc_mode="private",
            nofile_limit=self._settings.sandbox_nofile_limit,
            tmpfs_size_mb=self._settings.sandbox_tmpfs_size_mb,
            disk_quota_mb=disk_quota_mb,
            mount_mode=state.mount_mode,
            workspace_volume=state.workspace_volume,
            agent_volume=state.agent_volume,
        )
        container = await self._driver.start(spec)
        state.container_name = container
        state.started_at = datetime.now(UTC)
        await self._start_record(state)

    async def _prepare_agent_volume(self) -> str | None:
        """Готовит read-only том `berry-sandbox-agent` для реального Docker-драйвера."""

        if not isinstance(self._driver, DockerSandboxDriver):
            return None
        if not isinstance(self._driver._runner, SubprocessCommandRunner):
            return None
        try:
            arch = await detect_daemon_arch(
                self._driver._runner,
                daemon=self._driver._daemon,
                docker_binary=self._driver._docker,
            )
            binary = agent_binary_path(arch, allow_build=True)
            return await ensure_agent_volume(
                self._driver._runner,
                daemon=self._driver._daemon,
                arch=arch,
                binary_path=binary,
                docker_binary=self._driver._docker,
            )
        except Exception as exc:
            log.warning("sandbox.agent_volume_unavailable", error=type(exc).__name__)
            return None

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
                image=state.image or self._settings.sandbox_image,
                workspace_path=str(state.workspace_path),
                branch=state.branch,
                base_commit=state.base_commit,
                docker_mode=self._docker_mode(),
                network_mode=state.network_mode,
                mount_mode=state.mount_mode,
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
            run.network_mode = state.network_mode
            run.mount_mode = state.mount_mode
            run.started_at = state.started_at
            await session.flush()
            await publish(
                session,
                event_type=SANDBOX_RUN_STARTED,
                payload={
                    "entity_id": str(state.id),
                    "session_id": str(state.session_id),
                    "turn_id": str(state.turn_id),
                    "image": state.image or self._settings.sandbox_image,
                    "branch": state.branch,
                    "docker_mode": self._docker_mode(),
                    "container_id": state.container_name,
                    "network_mode": state.network_mode,
                    "mount_mode": state.mount_mode,
                },
                idempotency_key=f"sandbox_run:{state.id}:started",
                workspace_id=state.workspace_id,
                schema_version=2,
            )

    async def _stop_record(self, state: SandboxState, reason: str) -> None:
        """Переход в stopped и событие остановки в одной транзакции."""

        async with self._write() as session:
            run = await session.get(SandboxRun, state.id)
            if run is None:
                return
            now = datetime.now(UTC)
            run.status = SANDBOX_STOPPED
            run.reason = reason
            run.finished_at = now
            run.workspace_cleaned_at = now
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


async def cleanup_turn_wip_snapshot(
    *,
    sandbox_root: Path,
    project_id: uuid.UUID,
    wip_ref: str | None,
    git: HostGitService | None = None,
) -> None:
    """Удаляет WIP-снимок (detached git ref или tarball) после финализации или отмены хода."""

    if not wip_ref:
        return
    resolved_root = await asyncio.to_thread(sandbox_root.resolve)
    if wip_ref.startswith(WIP_TARBALL_PREFIX):
        await asyncio.to_thread(delete_wip_tarball, sandbox_root=resolved_root, wip_ref=wip_ref)
        return
    if wip_ref.startswith(WIP_REF_PREFIX):
        mirror = resolved_root / "mirrors" / f"{project_id}.git"
        if not await asyncio.to_thread(mirror.is_dir):
            return
        service = git or HostGitService(sandbox_root=resolved_root)
        await service.delete_wip_ref(mirror_path=mirror, wip_ref=wip_ref, project_id=project_id)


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
