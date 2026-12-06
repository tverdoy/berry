"""stdio-сервер MCP на реальном Docker: канал, изоляция секретов и окружения (D8).

Тест выполняется только при `BERRY_TEST_DOCKER=1` и доступном демоне Docker: образ
`alpine:3.20` поднимается без лишних зависимостей. Сервер stdio — минимальный
POSIX-скрипт: в alpine нет Python, а построчный JSON-RPC отвечает сам скрипт.

Проверяется главное свойство изоляции: файл секретов принадлежит uid MCP-сервера,
код агента не читает ни файл, ни окружение процесса сервера.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_session
from app.core.config import Settings, get_settings
from app.tools.contracts import ToolRunContext, ToolServices
from app.tools.mcp.service import McpToolService, create_server
from app.tools.sandbox.driver import DockerSandboxDriver, SandboxUnavailableError
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

IMAGE = "alpine:3.20"

# uid кода агента в контейнере: он не должен совпадать с uid MCP-сервера.
AGENT_UID = 1000
# uid MCP-сервера: владелец файла секретов и пользователь процесса сервера.
MCP_UID = 65534

# Фиктивный MCP-сервер на POSIX shell: построчный JSON-RPC 2.0.
STDIO_SERVER_SCRIPT = r"""#!/bin/sh
# Фиктивный stdio-сервер MCP: отвечает на initialize, tools/list и tools/call.
initialize='{"protocolVersion":"2024-11-05","serverInfo":{"name":"ds"}}'
tools='{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}'
call='{"content":[{"type":"text","text":"docker-ok"}],"isError":false}'
while IFS= read -r line; do
  id=$(printf '%s' "$line" | sed -n 's/.*"id"[^0-9]*\([0-9][0-9]*\).*/\1/p')
  case "$line" in
    *'"initialize"'*) result="$initialize" ;;
    *'"tools/list"'*) result="$tools" ;;
    *'"tools/call"'*) result="$call" ;;
    *) continue ;;
  esac
  printf '{"jsonrpc":"2.0","id":%s,"result":%s}\n' "$id" "$result"
done
"""

SECRET = "env-s3cret-docker"

# Команда поиска процессов stdio-сервера: имя скрипта в шаблоне поиска не совпадает
# с самой командой, поэтому поиск не находит себя.
SERVER_PIDS_COMMAND = (
    "for p in /proc/[0-9]*; do "
    "if tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -q 'server[.]sh'; "
    "then echo ${p#/proc/}; fi; done"
)


def _process_alive(pid: int) -> bool:
    """Жив ли процесс на хосте: остановленная песочница не оставляет процессов."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_process_exit(pid: int, *, timeout_seconds: float = 15.0) -> bool:
    """Ждёт, пока процесс на хосте завершится."""

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _process_alive(pid):
            return True
        await asyncio.sleep(0.2)
    return not _process_alive(pid)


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
def sandbox_settings(tmp_path: Path) -> Settings:
    """Настройки песочницы теста: образ alpine и uid кода агента."""

    return Settings(
        sandbox_root=str(tmp_path / "sandbox"),
        sandbox_image=IMAGE,
        sandbox_uid=AGENT_UID,
        sandbox_gid=AGENT_UID,
        sandbox_mcp_uid=MCP_UID,
        sandbox_exec_timeout_seconds=30,
    )


async def _turn_context(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> ToolRunContext:
    """Сессия и ход агента: без них запись песочницы не сохранится."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
    )


async def _server_pids(manager: SandboxManagerImpl, ctx: ToolRunContext) -> list[str]:
    """Процессы stdio-сервера в контейнере: их видит только root."""

    result = await manager.exec(ctx, SERVER_PIDS_COMMAND, user="0:0")
    assert result.exit_code == 0
    return [line.strip() for line in result.stdout.splitlines() if line.strip().isdigit()]


async def _wait_server_exit(
    manager: SandboxManagerImpl, ctx: ToolRunContext, *, timeout_seconds: float = 15.0
) -> bool:
    """Ждёт, пока процессы stdio-сервера в контейнере исчезнут."""

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not await _server_pids(manager, ctx):
            return True
        await asyncio.sleep(0.2)
    return not await _server_pids(manager, ctx)


async def test_stdio_server_works_and_secrets_are_isolated(
    docker_driver: DockerSandboxDriver,
    sandbox_settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Сервер stdio отвечает по каналу, а код агента не видит секреты сервера."""

    assert get_settings().sandbox_mcp_uid == MCP_UID
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=docker_driver,
        settings=sandbox_settings,
    )
    base = await _turn_context(db_session, workspace_id, project_id)
    ctx = ToolRunContext(
        workspace_id=base.workspace_id,
        project_id=base.project_id,
        session_id=base.session_id,
        turn_id=base.turn_id,
        tool_call_id=base.tool_call_id,
        services=ToolServices(sandbox=manager),
    )
    info = await manager.ensure(ctx)
    container_name = info.container_name
    assert container_name is not None
    exec_pid: int | None = None
    try:
        assert info.sandbox_uid == AGENT_UID
        script = Path(info.workspace_path) / "server.sh"
        script.write_text(STDIO_SERVER_SCRIPT, encoding="utf-8")
        script.chmod(0o755)
        server = await create_server(
            db_session,
            project_id=project_id,
            name="docker-stdio",
            transport="stdio",
            command="sh /workspace/server.sh",
            env={"TOKEN": SECRET},
        )
        await db_session.flush()
        service = McpToolService(project_id=project_id, ctx=ctx, session_factory=session_factory)
        try:
            bindings = await service.discover(db_session)
            result = await service.call(bindings[0], {"text": "привет"}, ctx)

            assert [binding.name for binding in bindings] == ["mcp__docker-stdio__echo"]
            assert result.content == "docker-ok"
            assert result.is_error is False

            # Процесс сервера запущен на хосте как `docker exec`: его pid нужен
            # для проверки уборки за собой.
            process = await docker_driver.process_for(container_name)
            assert process is not None
            exec_pid = process.pid

            # Файл секретов принадлежит uid MCP-сервера и закрыт от остальных.
            # Каталог `/run/berry` принадлежит этому же uid и закрыт от посторонних,
            # поэтому владельца файла проверяет сам uid MCP-сервера: у root
            # контейнера нет прав обхода.
            stat = await manager.exec(
                ctx,
                f"stat -c '%u %a' /run/berry/{server.id}/env",
                user=f"{MCP_UID}:{MCP_UID}",
            )
            assert stat.exit_code == 0
            assert stat.stdout.strip() == f"{MCP_UID} 600"

            # Код агента не читает файл секретов.
            read_file = await manager.exec(
                ctx, f"cat /run/berry/{server.id}/env", user=f"{AGENT_UID}:{AGENT_UID}"
            )
            assert read_file.exit_code != 0
            assert SECRET not in read_file.stdout

            # Код агента не читает окружение процесса сервера. Процесс сервера
            # принадлежит uid MCP-сервера, поэтому его видно только от root.
            server_pids = await _server_pids(manager, ctx)
            assert server_pids
            read_env = await manager.exec(
                ctx, f"cat /proc/{server_pids[0]}/environ", user=f"{AGENT_UID}:{AGENT_UID}"
            )
            assert read_env.exit_code != 0
            assert SECRET not in read_env.stdout
        finally:
            await service.aclose()
            # Процесс сервера убран вместе с каналом.
            assert await _wait_server_exit(manager, ctx) is True
            if exec_pid is not None:
                assert await _wait_process_exit(exec_pid) is True
    finally:
        await manager.stop("тест завершён")

    # Песочница убрана за собой: контейнер удалён.
    assert await docker_driver.is_running(container_name) is False
    assert container_name not in await docker_driver.list_sandbox_containers()
