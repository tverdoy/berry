"""Драйвер песочницы и канал процесса: аргументы `docker`, потоки, обрезка, таймаут.

Канал менеджера песочницы проверяется на подменённом драйвере: процесс запускается
локально, строки идут через настоящие потоки процесса (D5, D8).
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.core.config import ConfigurationError, Settings
from app.tools.contracts import (
    ExecResult,
    SandboxProcess,
    SandboxRunInfo,
    SandboxSpec,
    ToolRunContext,
)
from app.tools.sandbox.daemon import SandboxDaemon
from app.tools.sandbox.driver import (
    CommandResult,
    DockerSandboxDriver,
    SandboxExecTimeoutError,
    SandboxUnavailableError,
    SpawnedProcess,
)
from app.tools.sandbox.manager import SandboxManagerImpl, SandboxState
from sqlalchemy.ext.asyncio import AsyncSession

# Путь к `docker` на Windows содержит расширение, а маппинг `/worker` ↔ `/host`
# рассчитан на POSIX-пути.
requires_posix_paths = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-пути и имя исполняемого файла docker на Windows отличаются",
)

# Канал проверяется на настоящем процессе `cat`, которого в Windows нет.
requires_posix_process = pytest.mark.skipif(
    sys.platform == "win32",
    reason="процесс cat недоступен на Windows",
)

CONTAINER_PREFIX = "berry-sandbox-"


class FakeProcess:
    """Подменённый долгоживущий процесс контейнера."""

    def __init__(self, pid: int = 4242) -> None:
        self._pid = pid
        self.terminated = False

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        return None

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return None

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return None

    async def wait(self) -> int:
        return 0

    def terminate(self) -> None:
        self.terminated = True


class FakeRunner:
    """Запуск процесса подменён: аргументы, ввод и окружение фиксируются."""

    def __init__(self, *results: CommandResult) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []
        self.stdins: list[bytes | None] = []
        self.timeouts: list[float | None] = []
        self.envs: list[dict[str, str] | None] = []
        self.spawned: list[list[str]] = []
        self.process = FakeProcess()

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(list(args))
        self.stdins.append(stdin)
        self.timeouts.append(timeout_seconds)
        self.envs.append(dict(env) if env is not None else None)
        if self.results:
            return self.results.pop(0)
        return CommandResult(returncode=0)

    async def spawn(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> SpawnedProcess:
        self.spawned.append(list(args))
        return self.process


class FakeClock:
    """Часы с заданными отсчётами: длительность команды задаётся тестом."""

    def __init__(self, values: list[float]) -> None:
        self._values = list(values)
        self._index = 0

    def __call__(self) -> float:
        value = self._values[min(self._index, len(self._values) - 1)]
        self._index += 1
        return value


def _spec(root: Path, run_id: uuid.UUID, *, mcp_uid: int | None = None) -> SandboxSpec:
    """Спецификация песочницы для проверки состава аргументов."""

    workspace = root / "runs" / str(run_id) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    mirror = root / "repos" / "project.git"
    mirror.mkdir(parents=True, exist_ok=True)
    return SandboxSpec(
        image="alpine:3.20",
        workspace_path=str(workspace),
        mirror_path=str(mirror),
        memory="512m",
        cpus="2",
        pids_limit=128,
        user="1000:1000",
        run_id=run_id,
        mcp_uid=mcp_uid,
    )


def _driver(runner: FakeRunner, *, output_max_bytes: int = 65536) -> DockerSandboxDriver:
    return DockerSandboxDriver(runner=runner, output_max_bytes=output_max_bytes)


def _workspace_entries(workspace_path: str) -> list[str]:
    """Содержимое рабочей копии: проверка, что метка не осталась в каталоге."""

    return sorted(entry.name for entry in Path(workspace_path).iterdir())


@requires_posix_paths
async def test_start_contains_isolation_flags_and_labels(tmp_path: Path) -> None:
    """Команда запуска содержит флаги изоляции, лимиты, метки и точки монтирования."""

    runner = FakeRunner()
    driver = _driver(runner)
    run_id = uuid.uuid4()
    spec = _spec(tmp_path, run_id)

    name = await driver.start(spec)

    assert name == f"{CONTAINER_PREFIX}{run_id.hex}"
    args = runner.calls[0]
    assert args[0].endswith("docker")
    assert args[1:3] == ["run", "-d"]
    assert "--network" in args
    assert args[args.index("--network") + 1] == "none"
    assert "--cap-drop" in args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in args
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"
    assert args[args.index("--memory") + 1] == "512m"
    assert args[args.index("--cpus") + 1] == "2"
    assert args[args.index("--pids-limit") + 1] == "128"
    assert args[args.index("--user") + 1] == "1000:1000"
    assert "--read-only" in args
    assert args[args.index("--ipc") + 1] == "private"
    assert args.count("--tmpfs") == 2
    assert any(a.startswith("/tmp:rw,noexec,nosuid,size=") for a in args)  # noqa: S108 - tmpfs контейнера
    assert any(a.startswith("/run/berry:rw,noexec,nosuid,size=") for a in args)
    assert "GIT_OPTIONAL_LOCKS=0" in args
    assert "berry.managed=true" in args
    assert "berry.sandbox=true" in args
    assert f"berry.run_id={run_id.hex}" in args
    assert f"{spec.workspace_path}:/workspace" in args
    assert f"{spec.mirror_path}:{spec.mirror_path}:ro" in args
    assert args[-4:] == ["alpine:3.20", "sh", "-c", "while true; do sleep 3600; done"]


async def test_start_sets_run_dir_owner_for_mcp_uid(tmp_path: Path) -> None:
    """Tmpfs каталога секретов принадлежит uid MCP-сервера и закрыт от остальных (D8)."""

    runner = FakeRunner()
    driver = _driver(runner)
    spec = _spec(tmp_path, uuid.uuid4(), mcp_uid=65534)

    await driver.start(spec)

    args = runner.calls[0]
    assert args.count("--tmpfs") == 2
    assert "/run/berry:uid=65534,gid=65534,mode=0700,noexec,nosuid,size=16m" in args


async def test_start_without_mcp_uid_uses_plain_run_dir(tmp_path: Path) -> None:
    """Без заданного uid каталог секретов остаётся ограниченным tmpfs без uid=."""

    runner = FakeRunner()
    driver = _driver(runner)

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    args = runner.calls[0]
    assert "/run/berry:rw,noexec,nosuid,size=16m" in args
    assert not any("uid=" in argument and argument.startswith("/run/berry:") for argument in args)


async def test_no_docker_call_uses_privileged(tmp_path: Path) -> None:
    """Расширенных прав нет ни у одного вызова docker (D5, D8)."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4(), mcp_uid=65534))

    await driver.exec(name, "echo привет", timeout_seconds=10.0, user="0:0")
    await driver.spawn_process(name, "server", user="65534:65534")
    await driver.stop(name)

    assert runner.calls
    for args in [*runner.calls, *runner.spawned]:
        assert "--privileged" not in args


async def test_exec_as_root_keeps_user_without_privileged(tmp_path: Path) -> None:
    """Служебная команда от root выполняется без расширенных прав."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    await driver.exec(name, "id", timeout_seconds=10.0, user="0:0")

    args = runner.calls[-1]
    assert args[args.index("--user") + 1] == "0:0"
    assert "--privileged" not in args


async def test_start_without_mirror_has_no_readonly_mount(tmp_path: Path) -> None:
    """Без репозитория зеркало не монтируется."""

    runner = FakeRunner()
    driver = _driver(runner)
    spec = _spec(tmp_path, uuid.uuid4())
    spec = SandboxSpec(
        image=spec.image,
        workspace_path=spec.workspace_path,
        mirror_path=None,
    )

    await driver.start(spec)

    args = runner.calls[0]
    assert not any(argument.endswith(":ro") for argument in args)


async def test_container_name_is_deterministic_and_unique(tmp_path: Path) -> None:
    """Имя контейнера детерминировано записью песочницы и уникально для неё."""

    runner = FakeRunner()
    driver = _driver(runner)
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()

    first = await driver.start(_spec(tmp_path, first_id))
    second = await driver.start(_spec(tmp_path, first_id))
    other = await driver.start(_spec(tmp_path, second_id))

    assert first == second
    assert first != other
    assert first.startswith(CONTAINER_PREFIX)


async def test_exec_command_shape(tmp_path: Path) -> None:
    """Команда исполняется как `docker exec -i … timeout -k 5 <секунды> sh -c <команда>`."""

    runner = FakeRunner()
    driver = _driver(runner)
    spec = _spec(tmp_path, uuid.uuid4())
    name = await driver.start(spec)

    await driver.exec(name, "echo привет", timeout_seconds=60.0, user="1000:1000")

    args = runner.calls[-1]
    assert args[1:3] == ["exec", "-i"]
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[args.index(name)] == name
    assert args[args.index("timeout") + 1 : args.index("timeout") + 4] == ["-k", "5", "60"]
    assert args[-3:] == ["sh", "-c", "echo привет"]


async def test_exec_passes_stdin_to_the_command(tmp_path: Path) -> None:
    """Ввод команды передаётся в контейнер."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    await driver.exec(name, "cat", timeout_seconds=10.0, stdin=b"payload\n")

    assert runner.stdins[-1] == b"payload\n"


async def test_exec_truncates_output(tmp_path: Path) -> None:
    """Вывод обрезается до лимита, а признак обрезки попадает в результат."""

    runner = FakeRunner()
    driver = _driver(runner, output_max_bytes=10)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(CommandResult(returncode=0, stdout=b"x" * 100, stderr=b"y" * 50))

    result = await driver.exec(name, "cat big", timeout_seconds=10.0)

    assert result.stdout == "x" * 10
    assert result.stderr == "y" * 10
    assert result.truncated is True
    assert result.exit_code == 0


async def test_exec_reports_timeout(tmp_path: Path) -> None:
    """Превышение срока команды прерывает её и даёт ошибку таймаута."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(CommandResult(returncode=124))

    with pytest.raises(SandboxExecTimeoutError) as error:
        await driver.exec(name, "sleep 100", timeout_seconds=1.0)

    assert error.value.code == "sandbox_exec_timeout"


async def test_exec_reports_busybox_timeout(tmp_path: Path) -> None:
    """Busybox timeout возвращает 143: таймаут засчитывается по длительности команды."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(runner=runner, clock=FakeClock([0.0, 5.0]))
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(CommandResult(returncode=143))

    with pytest.raises(SandboxExecTimeoutError) as error:
        await driver.exec(name, "sleep 100", timeout_seconds=2.0)

    assert error.value.code == "sandbox_exec_timeout"


async def test_signal_exit_before_deadline_is_not_timeout(tmp_path: Path) -> None:
    """Команда, убитая сигналом до истечения срока, таймаутом не считается."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(runner=runner, clock=FakeClock([0.0, 0.1]))
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(CommandResult(returncode=143))

    result = await driver.exec(name, "kill -TERM $$", timeout_seconds=30.0)

    assert result.exit_code == 143


async def test_exec_reports_daemon_error(tmp_path: Path) -> None:
    """Ошибка демона Docker оформляется как недоступность песочницы."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(
        CommandResult(
            returncode=1,
            stderr=b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
        )
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.exec(name, "echo", timeout_seconds=10.0)

    assert error.value.code == "sandbox_unavailable"


async def test_start_failure_is_unavailable(tmp_path: Path) -> None:
    """Отказ демона при запуске контейнера — недоступность песочницы."""

    runner = FakeRunner(
        CommandResult(returncode=125, stderr=b"docker: Error response from daemon: no such image")
    )
    driver = _driver(runner)

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"


async def test_spawn_has_no_timeout_and_keeps_process(tmp_path: Path) -> None:
    """Долгоживущий процесс запускается без таймаута."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    process = await driver.spawn(name, "python -m server", user="1000:1000")

    args = runner.spawned[-1]
    assert args[1:3] == ["exec", "-i"]
    assert "timeout" not in args
    assert args[-3:] == ["sh", "-c", "python -m server"]
    assert process.container_name == name
    assert process.pid == 4242


async def test_stop_removes_container(tmp_path: Path) -> None:
    """Остановка удаляет контейнер."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    await driver.stop(name)

    assert runner.calls[-1][1:] == ["rm", "-f", name]


async def test_stop_of_missing_container_is_not_an_error(tmp_path: Path) -> None:
    """Остановка уже удалённого контейнера не считается ошибкой."""

    runner = FakeRunner(CommandResult(returncode=1, stderr=b"Error: No such container: berry"))
    driver = _driver(runner)

    await driver.stop("berry-sandbox-missing")

    assert runner.calls[-1][1:] == ["rm", "-f", "berry-sandbox-missing"]


async def test_is_running_uses_inspect(tmp_path: Path) -> None:
    """Проверка живости контейнера идёт через `docker inspect`."""

    runner = FakeRunner(CommandResult(returncode=0, stdout=b"true\n"))
    driver = _driver(runner)

    assert await driver.is_running("berry-sandbox-x") is True
    assert runner.calls[-1][1:] == ["inspect", "-f", "{{.State.Running}}", "berry-sandbox-x"]


async def test_is_running_is_false_for_missing_container(tmp_path: Path) -> None:
    """Отсутствующий контейнер считается неживым."""

    runner = FakeRunner(CommandResult(returncode=1, stderr=b"Error: No such object: berry"))
    driver = _driver(runner)

    assert await driver.is_running("berry-sandbox-x") is False


async def test_list_sandbox_containers_filters_by_label(tmp_path: Path) -> None:
    """Список контейнеров песочницы берётся по метке."""

    runner = FakeRunner(CommandResult(returncode=0, stdout=b"berry-sandbox-a\nberry-sandbox-b\n"))
    driver = _driver(runner)

    containers = await driver.list_sandbox_containers()

    assert containers == ["berry-sandbox-a", "berry-sandbox-b"]
    assert "label=berry.sandbox=true" in runner.calls[-1]


async def test_docker_env_carries_remote_daemon_address(tmp_path: Path) -> None:
    """Адрес демона и параметры TLS попадают в окружение процессов docker (D2)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(
            mode="remote",
            host="tcp://sandbox.example:2376",
            cert_path="/etc/berry/certs",
        ),
    )

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    env = runner.envs[0]
    assert env is not None
    assert env["DOCKER_HOST"] == "tcp://sandbox.example:2376"
    assert env["DOCKER_TLS_VERIFY"] == "1"
    assert env["DOCKER_CERT_PATH"] == "/etc/berry/certs"


async def test_local_rootful_mode_passes_no_daemon_address(tmp_path: Path) -> None:
    """Без заданного адреса демон выбирается по умолчанию — CLI (D2)."""

    runner = FakeRunner()
    driver = _driver(runner)

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    env = runner.envs[0]
    assert env is not None
    assert "DOCKER_HOST" not in env
    assert "DOCKER_TLS_VERIFY" not in env


async def test_rootless_mode_uses_user_socket(tmp_path: Path) -> None:
    """Профиль rootless обращается к пользовательскому сокету демона (D5)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(runner=runner, daemon=SandboxDaemon(mode="rootless"))

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    env = runner.envs[0]
    assert env is not None
    assert env["DOCKER_HOST"].startswith("unix:///run/user/")


async def test_proxy_mode_uses_configured_address(tmp_path: Path) -> None:
    """Режим прокси обращается к ограниченному прокси по его адресу (D2)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="proxy", host="tcp://127.0.0.1:2375"),
    )

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    env = runner.envs[0]
    assert env is not None
    assert env["DOCKER_HOST"] == "tcp://127.0.0.1:2375"


async def test_unknown_mode_is_rejected() -> None:
    """Режим вне перечня — отказ конфигурации с перечнем допустимых значений (D2)."""

    with pytest.raises(ConfigurationError, match="BERRY_SANDBOX_DOCKER_MODE"):
        SandboxDaemon(mode="dockerd")


async def test_container_gets_mode_and_not_the_address(tmp_path: Path) -> None:
    """В контейнер попадает режим, но не адрес демона с учётными данными (D3)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host="tcp://user:secret@sandbox.example:2376"),
    )

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    args = runner.calls[0]
    assert "BERRY_SANDBOX_DOCKER_MODE=remote" in args
    assert not any("secret" in argument for argument in args)


async def test_daemon_error_without_credentials(tmp_path: Path) -> None:
    """Текст отказа демона не содержит учётных данных адреса (D3)."""

    runner = FakeRunner(
        CommandResult(
            returncode=1,
            stderr=b"Cannot connect to the Docker daemon at tcp://user:secret@sandbox.example:2376",
        )
    )
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host="tcp://user:secret@sandbox.example:2376"),
    )

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"
    assert "secret" not in str(error.value)


async def test_remote_mode_requires_workspace_path_on_daemon(tmp_path: Path) -> None:
    """Путь рабочей копии на хосте демона проверяется: расхождение — отказ (D6)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host="tcp://sandbox.example:2376"),
    )
    # Запуск контейнера проходит, проверка рабочей копии — нет.
    runner.results.append(CommandResult(returncode=0))
    runner.results.append(CommandResult(returncode=1))

    with pytest.raises(SandboxUnavailableError) as error:
        await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert error.value.code == "sandbox_unavailable"
    assert runner.calls[-1][1:3] == ["rm", "-f"]


async def test_remote_mode_leaves_no_marker_in_the_workspace(tmp_path: Path) -> None:
    """Метка рабочей копии удаляется после проверки: код агента её не видит (D6)."""

    runner = FakeRunner()
    driver = DockerSandboxDriver(
        runner=runner,
        daemon=SandboxDaemon(mode="remote", host="tcp://sandbox.example:2376"),
    )
    spec = _spec(tmp_path, uuid.uuid4())

    await driver.start(spec)

    assert _workspace_entries(spec.workspace_path) == []


async def test_local_mode_does_not_check_workspace_path(tmp_path: Path) -> None:
    """Проверка пути рабочей копии относится к отдельному хосту демона (D6)."""

    runner = FakeRunner()
    driver = _driver(runner)

    await driver.start(_spec(tmp_path, uuid.uuid4()))

    assert len(runner.calls) == 1


async def test_rootless_mode_requires_workspace_owner(tmp_path: Path) -> None:
    """Рабочая копия другого пользователя: песочница недоступна (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    driver = FakeChannelDriver(FakeProcess())
    settings = Settings(
        sandbox_root=str(tmp_path),
        sandbox_docker_mode="rootless",
        sandbox_uid=65534,
        sandbox_gid=65534,
    )
    manager = ManagerWithWorkspace(driver, settings, workspace)

    with pytest.raises(SandboxUnavailableError) as error:
        await manager.ensure(_ctx())

    assert error.value.code == "sandbox_unavailable"


async def test_local_mode_does_not_check_workspace_owner(tmp_path: Path) -> None:
    """Проверка владельца каталога относится к профилю rootless (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    driver = FakeChannelDriver(FakeProcess())
    settings = Settings(sandbox_root=str(tmp_path), sandbox_docker_mode="local_rootful")
    manager = ManagerWithWorkspace(driver, settings, workspace)

    info = await manager.ensure(_ctx())

    assert info.container_name == "berry-sandbox-test"


async def test_daemon_status_reports_rootless() -> None:
    """Проверка демона определяет доступность и признак rootless (D7)."""

    runner = FakeRunner(CommandResult(returncode=0, stdout=b'27.1.0 ["name=rootless"]'))
    driver = _driver(runner)

    status = await driver.daemon_status()

    assert status.reachable is True
    assert status.rootless is True
    assert status.version == "27.1.0"
    assert runner.calls[-1][1:3] == ["info", "--format"]


async def test_daemon_status_reports_unreachable_daemon() -> None:
    """Недоступный демон не поднимает исключение: результат проверки (D7)."""

    runner = FakeRunner(CommandResult(returncode=1, stderr=b"Cannot connect to the Docker daemon"))
    driver = _driver(runner)

    status = await driver.daemon_status()

    assert status.reachable is False
    assert status.rootless is False
    assert status.error


async def test_secret_like_output_is_masked(tmp_path: Path) -> None:
    """Значение секрета в выводе команды не попадает в результат."""

    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123"
    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))
    runner.results.append(CommandResult(returncode=0, stdout=secret.encode()))

    result = await driver.exec(name, "cat token", timeout_seconds=10.0)

    assert secret not in result.stdout
    assert result.stdout == "[REDACTED]"


@requires_posix_paths
async def test_host_path_maps_worker_root_to_host_root() -> None:
    """Путь песочницы в воркере отображается в путь на хосте."""

    driver = DockerSandboxDriver(
        runner=FakeRunner(),
        sandbox_root="/worker/sandbox",
        host_root="/host/sandbox",
    )

    assert driver.host_path("/worker/sandbox/runs/1/workspace") == "/host/sandbox/runs/1/workspace"
    assert driver.host_path("/worker/sandbox") == "/host/sandbox"
    assert driver.host_path("/other/path") == "/other/path"


class FakeSpawnedProcess:
    """Долгоживущий процесс с настоящими потоками: ввод и вывод проверяются."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self.terminated = False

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
        self.terminated = True
        if self._process.returncode is None:
            self._process.terminate()


class FakeChannelDriver:
    """Драйвер песочницы подменён: контейнер и процесс задаёт тест."""

    def __init__(self, process: SpawnedProcess) -> None:
        self._process = process
        self.started: list[SandboxSpec] = []
        self.spawned: list[tuple[str, str, str | None]] = []

    async def start(self, spec: SandboxSpec) -> str:
        self.started.append(spec)
        return "berry-sandbox-test"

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
        self.spawned.append((container_name, command, user))
        return SandboxProcess(
            container_name=container_name,
            command=command,
            started_at=datetime.now(UTC),
        )

    async def spawn_process(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SpawnedProcess:
        self.spawned.append((container_name, command, user))
        return self._process

    async def stop(self, container_name: str) -> None:
        return None

    async def is_running(self, container_name: str) -> bool:
        return True


def _no_session() -> AsyncSession:
    """Сессия БД не нужна: состояние песочницы задаёт тест."""

    raise AssertionError("менеджер без БД не должен открывать сессию")


class ManagerWithoutDb(SandboxManagerImpl):
    """Менеджер песочницы без БД: контейнер и состояние заданы тестом."""

    def __init__(self, driver: FakeChannelDriver, settings: Settings | None = None) -> None:
        super().__init__(session_factory=_no_session, driver=driver, settings=settings)

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        self._state = SandboxState(
            id=uuid.uuid4(),
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
            workspace_path=Path("/workspace"),
            container_name="berry-sandbox-test",
        )
        return self._info(self._state)


class ManagerStartingContainer(ManagerWithoutDb):
    """Менеджер песочницы: контейнер запускается, запись состояния не нужна."""

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        state = SandboxState(
            id=uuid.uuid4(),
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
            workspace_path=Path("/workspace"),
        )
        await self._start_container(state)
        self._state = state
        return self._info(state)

    async def _start_record(self, state: SandboxState) -> None:
        return None


class ManagerWithWorkspace(ManagerStartingContainer):
    """Менеджер песочницы с заданным путём рабочей копии."""

    def __init__(self, driver: FakeChannelDriver, settings: Settings, workspace: Path) -> None:
        super().__init__(driver, settings)
        self._workspace = workspace

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        state = SandboxState(
            id=uuid.uuid4(),
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
            workspace_path=self._workspace,
        )
        await self._start_container(state)
        self._state = state
        return self._info(state)


def _ctx() -> ToolRunContext:
    """Контекст хода для вызовов менеджера."""

    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
    )


async def test_spawn_process_returns_process_with_streams(tmp_path: Path) -> None:
    """Долгоживущий процесс отдаёт потоки: их читает MCP-сервер stdio (D8)."""

    runner = FakeRunner()
    driver = _driver(runner)
    name = await driver.start(_spec(tmp_path, uuid.uuid4()))

    process = await driver.spawn_process(name, "python -m server", user="65534:65534")

    args = runner.spawned[-1]
    assert args[args.index("--user") + 1] == "65534:65534"
    assert args[-3:] == ["sh", "-c", "python -m server"]
    assert process is runner.process
    assert await driver.process_for(name) is process


async def test_manager_spec_carries_mcp_uid(tmp_path: Path) -> None:
    """Владелец tmpfs каталога секретов берётся из настроек (D8)."""

    driver = FakeChannelDriver(FakeProcess())
    settings = Settings(sandbox_root=str(tmp_path), sandbox_mcp_uid=65534)
    manager = ManagerStartingContainer(driver, settings)

    await manager.ensure(_ctx())

    assert driver.started[0].mcp_uid == 65534


@requires_posix_process
async def test_open_channel_spawns_process_and_forwards_lines() -> None:
    """Канал менеджера запускает процесс и передаёт строки через его потоки."""

    process = await asyncio.create_subprocess_exec(
        "cat",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    driver = FakeChannelDriver(FakeSpawnedProcess(process))
    manager = ManagerWithoutDb(driver)

    channel = await manager.open_channel(_ctx(), "server --flag", user="65534:65534")
    await channel.write_line("привет")
    line = await channel.read_line()
    await channel.aclose()

    assert driver.spawned == [("berry-sandbox-test", "server --flag", "65534:65534")]
    assert line == "привет"


@requires_posix_process
async def test_open_channel_closes_process_on_aclose() -> None:
    """Закрытие канала останавливает процесс песочницы."""

    process = await asyncio.create_subprocess_exec(
        "cat",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    spawned = FakeSpawnedProcess(process)
    driver = FakeChannelDriver(spawned)
    manager = ManagerWithoutDb(driver)

    channel = await manager.open_channel(_ctx(), "server")
    await channel.aclose()

    assert spawned.terminated is True
