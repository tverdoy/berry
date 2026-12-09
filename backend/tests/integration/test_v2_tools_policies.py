"""Integration-тесты Group 5 (v2): политики, MCP в GET /tools, кэш, чанки и spill."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    STREAM_TOOL_OUTPUT_CHUNK,
    TURN_RUNNING,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
    ModelProvider,
)
from app.core.config import Settings
from app.core.crypto import encrypt_secret, mask_secret
from app.core.db import get_engine
from app.events.models import Event
from app.tools.builtin.coding import EditFileTool, ReadFileTool
from app.tools.builtin.shell import ShellExecTool
from app.tools.contracts import (
    MCP_TRANSPORT_HTTP,
    TOOL_CALL_FAILED,
    TOOL_KIND_MCP,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ExecResult,
    SandboxRunInfo,
    ToolCallRequest,
    ToolRunContext,
    ToolServices,
    TurnToolScope,
)
from app.tools.events import TOOL_CALL_COMPLETED
from app.tools.executor import TurnToolExecutor, collect_project_secrets
from app.tools.models import McpServer, ProjectRepository, ProjectToolPolicy
from app.tools.registry import TurnToolRegistry, build_registry
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.sandbox.git import repository_aad
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers


async def _create_project(team: Team) -> uuid.UUID:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Tools V2 Project", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["id"])


async def _seed_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn]:
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Ход v2",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.commit()
    return agent_session, turn


async def test_get_tools_batch_without_n_plus_1_and_includes_mcp_tools(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    """`GET /tools` грузит политики пакетно без N+1 и включает обнаруженные MCP-тулзы (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    server = McpServer(
        project_id=project_id,
        name="docs",
        transport=MCP_TRANSPORT_HTTP,
        url="https://docs.example.com/mcp",
        args=[],
        header_names=[],
        env_names=[],
        enabled=True,
        requires_approval=True,
        timeout_seconds=30,
        discovered_tools=[
            {
                "name": "mcp__docs__search",
                "mcp_tool_name": "search",
                "description": "Поиск по документации",
                "parameters": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
            }
        ],
    )
    db_session.add(server)
    await db_session.commit()

    # Считаем SQL-запросы к `project_tool_policies` — должен быть ровно 1 пакетный запрос!
    policy_queries = 0
    sync_engine = get_engine().sync_engine

    def _before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        nonlocal policy_queries
        if "project_tool_policies" in statement:
            policy_queries += 1

    sa_event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        response = await team.owner.client.get(
            f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools"
        )
    finally:
        sa_event.remove(sync_engine, "before_cursor_execute", _before_cursor_execute)

    assert response.status_code == 200, response.text
    assert policy_queries == 1, (
        f"Ожидался 1 пакетный SQL-запрос политик, выполнено: {policy_queries}"
    )
    items = {item["name"]: item for item in response.json()["tools"]}
    assert "read_file" in items
    assert items["read_file"]["read_only"] is True
    assert items["shell_exec"]["default_mode"] == TOOL_MODE_ALLOWED
    assert items["shell_exec"]["mode"] == TOOL_MODE_ALLOWED
    assert items["git_push"]["approval_mandatory"] is False
    assert items["git_open_pr"]["approval_mandatory"] is False
    assert "mcp__docs__search" in items
    assert items["mcp__docs__search"]["kind"] == TOOL_KIND_MCP
    assert items["mcp__docs__search"]["mode"] == TOOL_MODE_APPROVAL_REQUIRED

    # Админ переводит MCP, `git_push`, `git_open_pr` в `allowed` и задаёт `command_rules`.
    for tool_name, payload in (
        ("mcp__docs__search", {"mode": TOOL_MODE_ALLOWED}),
        ("git_push", {"mode": TOOL_MODE_ALLOWED}),
        ("git_open_pr", {"mode": TOOL_MODE_ALLOWED}),
        (
            "shell_exec",
            {
                "mode": TOOL_MODE_ALLOWED,
                "command_rules": {
                    "allow_patterns": [r"^pytest\b"],
                    "approval_patterns": [r"\brm\s+-rf\b"],
                    "deny_patterns": [r"\bdd\s+if="],
                },
            },
        ),
    ):
        upd = await team.owner.client.put(
            f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/{tool_name}",
            json=payload,
            headers=csrf_headers(team.owner.csrf),
        )
        assert upd.status_code == 200, f"{tool_name}: {upd.text}"

    # Неизвестный MCP-тулз отклоняется с 400.
    unknown = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/tools/mcp__docs__missing",
        json={"mode": TOOL_MODE_ALLOWED},
        headers=csrf_headers(team.owner.csrf),
    )
    assert unknown.status_code == 400


async def test_executor_command_rules_streaming_chunks_spill_and_scoped_secrets(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    tmp_path: Path,
) -> None:
    """Исполнитель: `command_rules`, редакция секретов в `STREAM_TOOL_OUTPUT_CHUNK`, spill и кэш."""

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    # Секрет репозитория проекта должен маскироваться; сломанный ключ провайдера workspace
    # НЕ должен даже расшифровываться при сборе секретов проекта (D7).
    repo_secret = "proj_repo_secret_987654321"
    repo_id = uuid.uuid4()
    db_session.add(
        ProjectRepository(
            id=repo_id,
            project_id=project_id,
            provider="github",
            url="https://github.com/acme/repo.git",
            default_branch="main",
            encrypted_token=encrypt_secret(repo_secret, aad=repository_aad(repo_id)),
            token_mask=mask_secret(repo_secret),
        )
    )
    db_session.add(
        ModelProvider(
            workspace_id=workspace_id,
            name="OtherProjectProvider",
            type="openai_compatible",
            base_url="https://api.example.com/v1",
            encrypted_key="corrupted-envelope-must-not-be-decrypted",
            key_mask="****",
            enabled=True,
        )
    )
    db_session.add(
        ProjectToolPolicy(
            project_id=project_id,
            tool_name="shell_exec",
            mode=TOOL_MODE_ALLOWED,
            command_rules={"deny_patterns": [r"\bforbidden_cmd\b"]},
        )
    )
    await db_session.commit()

    secrets = await collect_project_secrets(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    assert secrets == (repo_secret,)

    class _StreamingSandbox:
        async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
            return SandboxRunInfo(id=uuid.uuid4(), status="running", workspace_path=str(tmp_path))

        async def exec(
            self,
            ctx: ToolRunContext,
            command: str,
            *,
            timeout_seconds: float | None = None,
            user: str | None = None,
            stdin: bytes | None = None,
        ) -> ExecResult:
            _ = (ctx, command, timeout_seconds, user, stdin)
            big_stdout = (
                f"START token={repo_secret} api=sk-live-secret9999999999\n"
                + ("line ok\n" * 120)
                + "TAIL_ERROR AssertionError: boom\n"
            )
            return ExecResult(exit_code=1, stdout=big_stdout, stderr="stderr line")

    shell_tool = ShellExecTool()
    registry = await build_registry(
        db_session,
        project_id=project_id,
        builtins={shell_tool.name: shell_tool},
        specs=(shell_tool.spec,),
    )
    assert isinstance(registry, TurnToolRegistry)
    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=agent_session.id,
            turn_id=turn.id,
            registry=registry,
        ),
        services=ToolServices(sandbox=_StreamingSandbox()),  # type: ignore[arg-type]
        settings=Settings(sandbox_root=str(tmp_path), tool_result_max_bytes=500),
    )

    # 1. Команда, запрещённая `deny_patterns`, отклоняется как `tool_disabled`.
    denied = await executor.execute(
        ToolCallRequest(
            name="shell_exec",
            arguments={"command": "forbidden_cmd --now"},
            iteration=1,
            position=1,
            call_id="c1",
        )
    )
    assert denied.status == TOOL_CALL_FAILED
    assert denied.error_code == "tool_disabled"

    # 2. Разрешённая команда стримит отредактированные чанки, сохраняет хвост и пишет spill-файл.
    outcome = await executor.execute(
        ToolCallRequest(
            name="shell_exec",
            arguments={"command": "pytest -q"},
            iteration=1,
            position=2,
            call_id="c2",
        )
    )
    assert outcome.status == TOOL_CALL_FAILED
    assert outcome.error_code == "sandbox_exec_failed"
    assert repo_secret not in outcome.content
    assert "sk-live-secret9999999999" not in outcome.content
    assert "TAIL_ERROR AssertionError: boom" in outcome.content
    assert "[... truncated:" in outcome.content
    assert f"spill://{turn.id}/{outcome.tool_call_id}.log" in outcome.content

    spill_file = tmp_path / "spills" / str(turn.id) / f"{outcome.tool_call_id}.log"
    assert spill_file.is_file()
    spill_text = spill_file.read_text(encoding="utf-8")
    assert repo_secret not in spill_text
    assert "sk-live-secret9999999999" not in spill_text

    # Потоковые чанки `tool_output_chunk` также не содержат секретов.
    stream_chunks = (
        (
            await db_session.execute(
                select(AgentStreamEvent).where(
                    AgentStreamEvent.session_id == agent_session.id,
                    AgentStreamEvent.type == STREAM_TOOL_OUTPUT_CHUNK,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(stream_chunks) >= 1
    for ev in stream_chunks:
        chunk_text = str(ev.data.get("chunk") or "")
        assert repo_secret not in chunk_text
        assert "sk-live-secret9999999999" not in chunk_text

    # Событие `tool.call_completed` содержит полную и усечённую длины + `truncated=True`.
    completed_events = (
        (
            await db_session.execute(
                select(Event).where(Event.type == TOOL_CALL_COMPLETED).order_by(Event.seq)
            )
        )
        .scalars()
        .all()
    )
    last_payload = completed_events[-1].payload
    assert last_payload["truncated"] is True
    assert last_payload["full_result_length"] > last_payload["result_length"]


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI недоступен")
async def test_real_docker_sandbox_agent_read_and_edit_large_file(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    tmp_path: Path,
) -> None:
    """Docker-тест: `SandboxManagerImpl` монтирует `berry-sandbox-agent` и правит файл >150 КБ."""

    from app.core.db import get_session_factory

    settings = Settings(
        sandbox_root=str(tmp_path),
        sandbox_image="alpine:3.20",
    )
    driver = DockerSandboxDriver(
        output_max_bytes=settings.sandbox_output_max_bytes,
        sandbox_root=settings.sandbox_root,
        daemon=sandbox_daemon(settings),
    )
    status = await driver.daemon_status()
    if not status.reachable:
        pytest.skip("Docker daemon недоступен")

    agent_session, turn = await _seed_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    manager = SandboxManagerImpl(
        session_factory=get_session_factory(),
        driver=driver,
        settings=settings,
    )
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=manager),
    )
    try:
        info = await manager.ensure(ctx)
        client = await manager.agent_client(ctx)
        assert client is not None, "SandboxManagerImpl должен смонтировать berry-sandbox-agent"

        # Создаём файл >150 КБ в рабочей копии и читаем/правим его через in-sandbox тулзы.
        lines = [f"row-{i:04d}: " + ("x" * 160) for i in range(1, 1001)]
        big = Path(info.workspace_path) / "large.txt"
        big.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert big.stat().st_size > 150 * 1024

        read_res = await ReadFileTool().execute(
            {"path": "large.txt", "offset_line": 400, "limit_lines": 121}, ctx
        )
        assert not read_res.is_error
        assert "400: row-0400:" in read_res.content
        assert "520: row-0520:" in read_res.content
        assert "[... truncated:" in read_res.content

        edit_res = await EditFileTool().execute(
            {
                "path": "large.txt",
                "old_string": lines[410],
                "new_string": "row-0411: EDITED_IN_DOCKER_AGENT",
            },
            ctx,
        )
        assert not edit_res.is_error
        assert "row-0411: EDITED_IN_DOCKER_AGENT" in big.read_text(encoding="utf-8")
    finally:
        await manager.stop("test_finished")
