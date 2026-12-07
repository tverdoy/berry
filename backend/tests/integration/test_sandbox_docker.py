"""Песочница на реальном Docker: запуск, команда, сеть, git-метаданные, остановка.

Тест выполняется только при `BERRY_TEST_DOCKER=1` и доступном демоне Docker: образ
`alpine:3.20` поднимается без лишних зависимостей (D5, D18).
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from app.tools.contracts import SandboxSpec
from app.tools.sandbox.daemon import SandboxDaemon
from app.tools.sandbox.driver import (
    DockerSandboxDriver,
    SandboxUnavailableError,
)

IMAGE = "alpine:3.20"


def _docker_binary() -> str | None:
    """Путь к CLI docker: без него тест пропускается."""

    return shutil.which("docker")


@pytest_asyncio.fixture
async def docker_driver() -> DockerSandboxDriver:
    """Драйвер песочницы на реальном Docker: демон должен быть доступен."""

    if os.environ.get("BERRY_TEST_DOCKER") != "1":
        pytest.skip("BERRY_TEST_DOCKER=1 не выставлен: тест на реальном Docker пропущен")
    if _docker_binary() is None:
        pytest.skip("CLI docker не найден в PATH")
    driver = DockerSandboxDriver(output_max_bytes=65536)
    try:
        await driver.list_sandbox_containers()
    except SandboxUnavailableError as exc:
        pytest.skip(f"демон Docker недоступен: {exc}")
    return driver


@pytest.fixture
def sandbox_paths(tmp_path: Path) -> tuple[Path, Path]:
    """Рабочая копия и каталог зеркала: пути приведены к реальным."""

    workspace = (tmp_path / "workspace").resolve()
    mirror = (tmp_path / "mirror.git").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    mirror.mkdir(parents=True, exist_ok=True)
    (mirror / "config").write_text("secret", encoding="utf-8")
    return workspace, mirror


def _spec(workspace: Path, mirror: Path, run_id: uuid.UUID) -> SandboxSpec:
    """Спецификация песочницы для теста на реальном Docker."""

    stat = workspace.stat()
    return SandboxSpec(
        image=IMAGE,
        workspace_path=str(workspace),
        mirror_path=str(mirror),
        memory="256m",
        cpus="1",
        pids_limit=64,
        user=f"{stat.st_uid}:{stat.st_gid}",
        timeout_seconds=30.0,
        run_id=run_id,
    )


async def test_container_runs_command_without_network(
    docker_driver: DockerSandboxDriver, sandbox_paths: tuple[Path, Path]
) -> None:
    """Контейнер исполняет команду, сети нет, а зеркало доступно только на чтение."""

    workspace, mirror = sandbox_paths
    spec = _spec(workspace, mirror, uuid.uuid4())
    name = await docker_driver.start(spec)
    try:
        assert await docker_driver.is_running(name) is True

        result = await docker_driver.exec(
            name,
            "echo привет",
            timeout_seconds=30.0,
            user=spec.user,
        )
        assert result.exit_code == 0
        assert "привет" in result.stdout

        network = await docker_driver.exec(
            name,
            "wget -q -T 5 -O- http://example.com >/dev/null 2>&1; echo exit=$?",
            timeout_seconds=30.0,
        )
        assert "exit=0" not in network.stdout

        write_workspace = await docker_driver.exec(
            name, "echo данные > /workspace/file.txt; echo exit=$?", timeout_seconds=30.0
        )
        assert "exit=0" in write_workspace.stdout
        assert (workspace / "file.txt").read_text(encoding="utf-8").strip() == "данные"

        write_mirror = await docker_driver.exec(
            name, f"echo подмена > {mirror}/config 2>/dev/null; echo exit=$?", timeout_seconds=30.0
        )
        assert "exit=0" not in write_mirror.stdout
        assert (mirror / "config").read_text(encoding="utf-8") == "secret"
    finally:
        await docker_driver.stop(name)


async def test_stop_removes_container(
    docker_driver: DockerSandboxDriver, sandbox_paths: tuple[Path, Path]
) -> None:
    """Остановка удаляет контейнер песочницы."""

    workspace, mirror = sandbox_paths
    spec = _spec(workspace, mirror, uuid.uuid4())
    name = await docker_driver.start(spec)
    try:
        assert await docker_driver.is_running(name) is True
    finally:
        await docker_driver.stop(name)

    assert await docker_driver.is_running(name) is False


@pytest_asyncio.fixture
async def rootless_driver() -> DockerSandboxDriver:
    """Драйвер в профиле rootless: демон пользователя без прав root (D5)."""

    if os.environ.get("BERRY_TEST_ROOTLESS_DOCKER") != "1":
        pytest.skip(
            "BERRY_TEST_ROOTLESS_DOCKER=1 не выставлен: проверка профиля rootless пропущена"
        )
    if _docker_binary() is None:
        pytest.skip("CLI docker не найден в PATH")
    host = os.environ.get("BERRY_TEST_ROOTLESS_DOCKER_HOST")
    if host is None:
        pytest.skip("BERRY_TEST_ROOTLESS_DOCKER_HOST не задан: адрес rootless-демона неизвестен")
    driver = DockerSandboxDriver(
        output_max_bytes=65536,
        daemon=SandboxDaemon(mode="rootless", host=host),
    )
    try:
        await driver.list_sandbox_containers()
    except SandboxUnavailableError as exc:
        pytest.skip(f"rootless-демон недоступен: {exc}")
    return driver


async def test_rootless_container_runs_as_worker_user(
    rootless_driver: DockerSandboxDriver, sandbox_paths: tuple[Path, Path]
) -> None:
    """В профиле rootless контейнер работает от пользователя воркера, а не от root (D5)."""

    workspace, _ = sandbox_paths
    stat = workspace.stat()
    spec = SandboxSpec(
        image=IMAGE,
        workspace_path=str(workspace),
        memory="256m",
        cpus="1",
        pids_limit=64,
        user=f"{stat.st_uid}:{stat.st_gid}",
        timeout_seconds=30.0,
        run_id=uuid.uuid4(),
    )
    name = await rootless_driver.start(spec)
    try:
        whoami = await rootless_driver.exec(name, "id -u", timeout_seconds=30.0)
        assert whoami.stdout.strip() != "0"

        write = await rootless_driver.exec(
            name, "echo данные > /workspace/file.txt; echo exit=$?", timeout_seconds=30.0
        )
        assert "exit=0" in write.stdout
        assert (workspace / "file.txt").read_text(encoding="utf-8").strip() == "данные"
    finally:
        await rootless_driver.stop(name)


async def test_command_timeout_stops_command(
    docker_driver: DockerSandboxDriver, sandbox_paths: tuple[Path, Path]
) -> None:
    """Команда, не уложившаяся в срок, прерывается."""

    from app.tools.sandbox.driver import SandboxExecTimeoutError

    workspace, mirror = sandbox_paths
    spec = _spec(workspace, mirror, uuid.uuid4())
    name = await docker_driver.start(spec)
    try:
        with pytest.raises(SandboxExecTimeoutError) as error:
            await docker_driver.exec(name, "sleep 30", timeout_seconds=2.0)
        assert error.value.code == "sandbox_exec_timeout"
    finally:
        await docker_driver.stop(name)
