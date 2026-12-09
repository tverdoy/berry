"""Интеграционные тесты Group 4: Sandbox v2, Git Delivery v2, Environments и MCP v2 (D4, D5, D6)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent.models import SESSION_ACTIVE, TURN_RUNNING, AgentSession, AgentTurn
from app.core.config import SANDBOX_DOCKER_MODE_ROOTLESS, get_settings
from app.events.models import Event
from app.office.contracts import TASK_IN_PROGRESS
from app.office.models import Task
from app.tools.contracts import (
    GIT_PROVIDER_GITHUB,
    MCP_TRANSPORT_HTTP,
    MCP_TRANSPORT_STDIO,
    SANDBOX_FAILED,
    SANDBOX_RUNNING,
    SANDBOX_STOPPED,
    SandboxSpec,
    ToolRunContext,
    ToolServices,
)
from app.tools.environments import (
    build_environment_detached,
    start_environment_sidecars,
)
from app.tools.events import GIT_PULL_REQUEST_UPDATED, SANDBOX_RUN_STARTED
from app.tools.git.providers import (
    GiteaProvider,
    GitHubProvider,
    GitLabProvider,
    ProviderError,
    repository_slug,
)
from app.tools.git.pull_requests import record_pull_request
from app.tools.mcp.client import (
    PROTOCOL_VERSION,
    SESSION_HEADER,
    HttpMcpTransport,
    McpClient,
    McpTool,
)
from app.tools.mcp.service import (
    IsolatedStdioContainerChannel,
    McpToolService,
    create_server,
    tool_binding,
    update_server,
)
from app.tools.models import ProjectEnvironment, PullRequest, SandboxRun
from app.tools.sandbox.cleanup import cleanup_orphaned_sandboxes_detached
from app.tools.sandbox.daemon import SandboxDaemon
from app.tools.sandbox.driver import (
    RESOURCE_KIND_AGENT_BINARY,
    RESOURCE_KIND_WORKSPACE_VOLUME,
    CommandResult,
    DockerSandboxDriver,
)
from app.tools.sandbox.git import (
    GitCommandError,
    GitMetadataTamperedError,
    HostGitService,
    PushRejectedError,
    RepositoryConfig,
    task_branch,
)
from app.tools.sandbox.manager import SandboxManagerImpl
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import ClientFactory, create_team, csrf_headers


def _docker_available() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    res = subprocess.run([docker, "info"], capture_output=True, check=False)  # noqa: S603 - тест
    return res.returncode == 0


def _git_cmd(args: list[str], *, env: dict[str, str] | None = None) -> None:
    git = shutil.which("git") or "git"
    subprocess.run([git, *args], check=True, capture_output=True, env=env)  # noqa: S603 - тест


def _init_bare_remote(tmp_path: Path, name: str = "remote.git", *, empty: bool = False) -> Path:
    """Создаёт локальный bare git-репозиторий (пустой или с начальным коммитом в trunk)."""

    remote = tmp_path / name
    _git_cmd(["init", "--bare", "--initial-branch=trunk", str(remote)])
    if empty:
        return remote
    seed = tmp_path / f"seed-{uuid.uuid4().hex[:6]}"
    _git_cmd(["clone", str(remote), str(seed)])
    (seed / "README.md").write_text("# Berry Test Repo\n", encoding="utf-8")
    env = {
        "GIT_AUTHOR_NAME": "seed",
        "GIT_AUTHOR_EMAIL": "seed@localhost",
        "GIT_COMMITTER_NAME": "seed",
        "GIT_COMMITTER_EMAIL": "seed@localhost",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    _git_cmd(["-C", str(seed), "add", "-A"])
    _git_cmd(["-C", str(seed), "commit", "-m", "init"], env=env)
    _git_cmd(["-C", str(seed), "push", "origin", "HEAD:refs/heads/trunk"])
    return remote


# ---------------------------------------------------------------------------
# Task 4.4: Контейнерная изоляция, partial unique index, rootless, unified GC
# ---------------------------------------------------------------------------


async def test_partial_unique_sandbox_runs_allows_restart_after_failure_or_stop(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Индекс uq_sandbox_runs_active_turn допускает перезапуск хода после failed/stopped (4.1)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Restart sandbox",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()

    first = SandboxRun(
        session_id=agent_session.id,
        turn_id=turn.id,
        status=SANDBOX_FAILED,
        image="alpine:3.20",
        workspace_path="/ws/1",
    )
    second = SandboxRun(
        session_id=agent_session.id,
        turn_id=turn.id,
        status=SANDBOX_STOPPED,
        image="alpine:3.20",
        workspace_path="/ws/2",
    )
    third = SandboxRun(
        session_id=agent_session.id,
        turn_id=turn.id,
        status=SANDBOX_RUNNING,
        image="alpine:3.20",
        workspace_path="/ws/3",
    )
    db_session.add_all([first, second, third])
    await db_session.flush()

    # Второй одновременный активный запуск для того же хода блокируется уникальным индексом.
    duplicate_active = SandboxRun(
        session_id=agent_session.id,
        turn_id=turn.id,
        status=SANDBOX_RUNNING,
        image="alpine:3.20",
        workspace_path="/ws/4",
    )

    async def _insert_dup() -> None:
        async with db_session.begin_nested():
            db_session.add(duplicate_active)
            await db_session.flush()

    with pytest.raises(IntegrityError):
        await _insert_dup()


async def test_ensure_lock_serializes_concurrent_starts_and_emits_v2_event(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """asyncio.Lock исключает гонку запуска; sandbox.run_started v2 без путей хоста (4.4)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Concurrent ensure",
        status=SESSION_ACTIVE,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.commit()

    start_calls = 0

    class SlowFakeDriver:
        async def start(self, spec: SandboxSpec) -> str:
            nonlocal start_calls
            start_calls += 1
            await asyncio.sleep(0.05)
            return f"berry-sandbox-{spec.run_id.hex if spec.run_id else 'x'}"

        async def exec(self, *_a: Any, **_kw: Any) -> Any:
            raise NotImplementedError

        async def spawn(self, *_a: Any, **_kw: Any) -> Any:
            raise NotImplementedError

        async def stop(self, _container_name: str) -> None:
            return None

    settings = get_settings().model_copy(
        update={"sandbox_root": str(tmp_path / "sb"), "sandbox_uid": 1000, "sandbox_gid": 1000}
    )
    manager = SandboxManagerImpl(
        session_factory=session_factory,
        driver=SlowFakeDriver(),  # type: ignore[arg-type]
        settings=settings,
    )
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )

    infos = await asyncio.gather(*(manager.ensure(ctx) for _ in range(5)))
    assert start_calls == 1
    assert len({info.id for info in infos}) == 1
    await manager.stop("turn_completed")

    async with session_factory() as check:
        ev = (
            await check.execute(select(Event).where(Event.type == SANDBOX_RUN_STARTED))
        ).scalar_one()
        stored = await check.get(SandboxRun, infos[0].id)

    assert ev.schema_version == 2
    assert ev.payload["container_id"] == infos[0].container_name
    assert ev.payload["network_mode"] == "none"
    assert ev.payload["mount_mode"] == "bind"
    assert "workspace_path" not in ev.payload
    assert stored is not None
    assert stored.workspace_cleaned_at is not None


async def test_rootless_mode_rejects_rootful_daemon() -> None:
    """Режим rootless помечает rootful-демон недоступным (4.4)."""

    class RootfulRunner:
        async def run(self, *_args: Any, **_kwargs: Any) -> CommandResult:
            return CommandResult(returncode=0, stdout=b'28.5.1 ["name=seccomp"]', stderr=b"")

        async def spawn(self, *_args: Any, **_kwargs: Any) -> Any:
            raise NotImplementedError

    driver = DockerSandboxDriver(
        runner=RootfulRunner(),
        daemon=SandboxDaemon(mode=SANDBOX_DOCKER_MODE_ROOTLESS),
    )
    status = await driver.daemon_status()
    assert status.reachable is False
    assert status.rootless is False
    assert status.error is not None
    assert "rootless" in status.error.lower()


async def test_unified_cleanup_removes_containers_then_networks_then_ephemeral_volumes(
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
) -> None:
    """Уборка удаляет ресурсы строго containers -> networks -> ephemeral volumes (4.4)."""

    order: list[str] = []

    class OrderTrackingDriver:
        async def list_sandbox_containers(self) -> list[str]:
            return ["berry-sandbox-orphan1", "berry-sidecar-orphan1-pg"]

        async def stop(self, container_name: str) -> None:
            order.append(f"container:{container_name}")

        async def list_managed_networks(self) -> list[str]:
            return ["berry-net-orphan1"]

        async def remove_network(self, name: str) -> None:
            order.append(f"network:{name}")

        async def list_managed_ephemeral_volumes(self) -> list[str]:
            # agent_binary и cache не попадают сюда по фильтру resource_kind=workspace_volume.
            return ["berry-ws-orphan1"]

        async def remove_volume(self, name: str) -> None:
            order.append(f"volume:{name}")

    result = await cleanup_orphaned_sandboxes_detached(
        session_factory=session_factory,
        driver=OrderTrackingDriver(),
    )
    assert result.containers_removed == 2
    assert result.networks_removed == 1
    assert result.volumes_removed == 1
    assert order == [
        "container:berry-sandbox-orphan1",
        "container:berry-sidecar-orphan1-pg",
        "network:berry-net-orphan1",
        "volume:berry-ws-orphan1",
    ]


@pytest.mark.skipif(not _docker_available(), reason="Docker недоступен")
async def test_hardened_docker_container_and_internal_sidecar_network(tmp_path: Path) -> None:
    """Реальный Docker: --read-only, noexec /tmp, --internal sidecar без интернета (4.4, 4.6)."""

    driver = DockerSandboxDriver()
    run_id = uuid.uuid4()
    ws_vol = f"berry-ws-{run_id.hex}"
    agent_vol = f"berry-agent-keep-{run_id.hex[:8]}"
    net_name = "none"
    sidecars: tuple[str, ...] = ()
    container: str | None = None
    try:
        # Создаём эфемерный рабочий том и том agent_binary (чтобы проверить что GC его не трогает).
        await driver.create_volume(
            ws_vol, run_id=run_id.hex, resource_kind=RESOURCE_KIND_WORKSPACE_VOLUME
        )
        await driver.create_volume(agent_vol, resource_kind=RESOURCE_KIND_AGENT_BINARY)

        # Запускаем sidecar (HTTP-ответчик на порту 8080) в --internal сети.
        net_name, sidecars = await start_environment_sidecars(
            driver,
            sidecars=[
                {
                    "name": "db",
                    "image": "alpine:3.20",
                    "env": {},
                    "command": [
                        "sh",
                        "-c",
                        (
                            "while true; do printf 'HTTP/1.1 200 OK\\r\\n"
                            "Content-Length: 2\\r\\n\\r\\nok' | nc -l -p 8080; done"
                        ),
                    ],
                    "ready_cmd": "true",
                }
            ],
            run_id=run_id,
        )

        spec = SandboxSpec(
            image="alpine:3.20",
            workspace_path=str(tmp_path),
            user="1000:1000",
            network=net_name,
            run_id=run_id,
            read_only_rootfs=True,
            ipc_mode="private",
            nofile_limit=512,
            tmpfs_size_mb=64,
            workspace_volume=ws_vol,
        )
        container = await driver.start(spec)

        # 1. --read-only rootfs запрещает запись в /etc.
        ro = await driver.exec(container, "touch /etc/pwn 2>&1", timeout_seconds=10.0)
        assert ro.exit_code != 0

        # 2. /tmp смонтирован с noexec: запуск скрипта из /tmp запрещён.
        noexec = await driver.exec(
            container,
            "printf '#!/bin/sh\\necho bad\\n' > /tmp/x.sh && chmod +x /tmp/x.sh && /tmp/x.sh",
            timeout_seconds=10.0,
        )
        assert noexec.exit_code != 0

        # 3. Sidecar `db:8080` доступен по DNS в --internal сети!
        sidecar_res = await driver.exec(
            container, "wget -qO- -T 3 http://db:8080/", timeout_seconds=10.0
        )
        assert sidecar_res.exit_code == 0
        assert "ok" in sidecar_res.stdout

        # 4. Внешний интернет недоступен из --internal сети!
        ext_res = await driver.exec(
            container, "wget -qO- -T 2 http://1.1.1.1/", timeout_seconds=10.0
        )
        assert ext_res.exit_code != 0

        # 5. list_managed_ephemeral_volumes содержит ws_vol, но НЕ содержит agent_vol!
        ephemeral = await driver.list_managed_ephemeral_volumes()
        assert ws_vol in ephemeral
        assert agent_vol not in ephemeral
    finally:
        if container:
            await driver.stop(container)
        for sc in sidecars:
            await driver.stop(sc)
        if net_name != "none":
            await driver.remove_network(net_name)
        await driver.remove_volume(ws_vol)
        await driver.remove_volume(agent_vol)


# ---------------------------------------------------------------------------
# Task 4.5: Персистентная ветка, bundle, advisory lock, мульти-провайдер, webhook
# ---------------------------------------------------------------------------


async def test_persistent_task_branch_developer_tester_rework_and_bundles(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    request_context: None,
) -> None:
    """Передача developer -> tester -> rework на ветке berry/task-* + bundle + fsck (4.5)."""

    remote = _init_bare_remote(tmp_path)
    git_service = HostGitService(
        sandbox_root=tmp_path / "sandbox",
        allow_local_repos=True,
        session_factory=session_factory,
        max_bundle_bytes=10 * 1024 * 1024,
    )
    cfg = RepositoryConfig(
        id=uuid.uuid4(),
        project_id=project_id,
        provider=GIT_PROVIDER_GITHUB,
        url=str(remote),
        default_branch="trunk",
    )

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Feature X",
        description="desc",
        status=TASK_IN_PROGRESS,
    )
    db_session.add(task)
    await db_session.commit()
    branch = task_branch(task.id)
    assert branch.startswith("berry/task-")

    # Шаг 1 (developer): коммитит app.py на ветке задачи.
    dev_ws = tmp_path / "ws-dev"
    wt_dev = await git_service.prepare_worktree(config=cfg, workspace=dev_ws, branch=branch)
    (dev_ws / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (dev_ws / "ignored.tmp").write_text("do not stage\n", encoding="utf-8")
    dev_sha = await git_service.commit_changes(
        workdir=dev_ws, mirror=wt_dev.mirror_path, message="feat: add app", paths=["app.py"]
    )
    assert len(dev_sha) == 40
    # Выборочный коммит не включил ignored.tmp.
    st = await git_service.run_git(["-C", str(dev_ws), "status", "--porcelain"], cwd=dev_ws)
    assert "ignored.tmp" in st.stdout.decode()

    # Шаг 2 (tester): открывает ту же ветку задачи в новой рабочей копии и видит app.py!
    shutil.rmtree(dev_ws)
    test_ws = tmp_path / "ws-tester"
    wt_test = await git_service.prepare_worktree(config=cfg, workspace=test_ws, branch=branch)
    assert (test_ws / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    (test_ws / "test_app.py").write_text("assert True\n", encoding="utf-8")
    test_sha = await git_service.commit_changes(
        workdir=test_ws, mirror=wt_test.mirror_path, message="test: add test_app"
    )

    # Шаг 3 (rework): получает оба коммита (developer + tester) на той же ветке.
    shutil.rmtree(test_ws)
    rework_ws = tmp_path / "ws-rework"
    await git_service.prepare_worktree(config=cfg, workspace=rework_ws, branch=branch)
    assert (rework_ws / "app.py").is_file()
    assert (rework_ws / "test_app.py").is_file()
    assert await git_service.rev_parse(rework_ws, "HEAD") == test_sha

    # Экспорт и импорт git bundle с fsck и проверкой предка.
    bundle_file = tmp_path / "branch.bundle"
    exported = await git_service.export_branch_bundle(
        project_id=project_id, branch=branch, dest_path=bundle_file
    )
    assert exported == bundle_file
    imported_sha = await git_service.import_branch_bundle(
        project_id=project_id,
        bundle_path=bundle_file,
        branch=branch,
        expected_base_commit=wt_dev.base_commit,
    )
    assert imported_sha == test_sha

    # Подменённый/битый bundle отклоняется с GitMetadataTamperedError.
    bad_bundle = tmp_path / "bad.bundle"
    bad_bundle.write_bytes(b"not a real git bundle")
    with pytest.raises(GitMetadataTamperedError):
        await git_service.import_branch_bundle(
            project_id=project_id,
            bundle_path=bad_bundle,
            branch=branch,
            expected_base_commit=wt_dev.base_commit,
        )

    # Превышение лимита размера bundle отклоняется.
    with pytest.raises(GitCommandError):
        await git_service.import_branch_bundle(
            project_id=project_id,
            bundle_path=bundle_file,
            branch=branch,
            max_bytes=10,
        )

    # Пустой репозиторий обрабатывается без падения.
    empty_remote = _init_bare_remote(tmp_path, name="empty.git", empty=True)
    empty_pid = uuid.uuid4()
    empty_cfg = RepositoryConfig(
        id=uuid.uuid4(),
        project_id=empty_pid,
        provider=GIT_PROVIDER_GITHUB,
        url=str(empty_remote),
        default_branch="trunk",
    )
    empty_wt = await git_service.prepare_worktree(
        config=empty_cfg, workspace=tmp_path / "ws-empty", branch="berry/task-empty001"
    )
    assert empty_wt.base_commit == ""
    assert (
        await git_service.export_branch_bundle(
            project_id=empty_pid, branch="berry/task-empty001", dest_path=tmp_path / "empty.bundle"
        )
        is None
    )

    # Параллельная подготовка 4 worktree в одном проекте под pg_advisory_lock без коллизий.
    parallel_wts = await asyncio.gather(
        *(
            git_service.prepare_worktree(
                config=cfg,
                workspace=tmp_path / f"ws-par-{i}",
                branch=f"berry/task-par/node-{i}",
            )
            for i in range(4)
        )
    )
    assert len(parallel_wts) == 4


async def test_git_security_validations_auth_scope_and_protected_branches(tmp_path: Path) -> None:
    """CLI-инъекции, SSRF, http.<origin>.extraHeader, followRedirects=false, запрет trunk (4.5)."""

    git_service = HostGitService(
        sandbox_root=tmp_path / "sb",
        allow_local_repos=False,
        egress_proxy_url="http://egress-proxy:3128",
    )
    cfg = RepositoryConfig(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        provider=GIT_PROVIDER_GITHUB,
        url="https://github.com/org/repo.git",
        default_branch="trunk",
        token="ghp_super_secret_token_1234567890",
    )
    env = git_service._auth_env(cfg)
    keys = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert keys["http.followRedirects"] == "false"
    assert "http.https://github.com.extraHeader" in keys
    assert "http.extraHeader" not in keys
    assert keys["http.proxy"] == "http://egress-proxy:3128"

    # Запрет CLI-инъекций и path traversal в slug.
    with pytest.raises(ProviderError):
        repository_slug("https://github.com/org/../evil.git")
    with pytest.raises(PushRejectedError):
        await git_service.publish_branch(
            mirror=tmp_path, branch="trunk", base_commit="a" * 40, config=cfg
        )
    with pytest.raises(PushRejectedError):
        await git_service.publish_branch(
            mirror=tmp_path, branch="main", base_commit="a" * 40, config=cfg
        )


async def test_multi_provider_upsert_check_and_hmac_webhook(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Мульти-провайдер upsert PR (GitHub/GitLab/Gitea), /repository/check и HMAC webhook (4.5)."""

    # 1. Проверка idempotent upsert на GitHub, GitLab, Gitea через MockTransport.
    gh_calls: list[tuple[str, str]] = []

    def gh_handler(req: httpx.Request) -> httpx.Response:
        gh_calls.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path.endswith("/pulls"):
            if len([c for c in gh_calls if c[0] == "POST"]) == 0:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200, json=[{"number": 7, "html_url": "https://github.com/o/r/pull/7"}]
            )
        if req.method == "POST":
            return httpx.Response(
                201,
                json={
                    "number": 7,
                    "html_url": "https://github.com/o/r/pull/7",
                    "title": "PR v1",
                    "state": "open",
                    "head": {"ref": "berry/task-12345678"},
                    "base": {"ref": "trunk"},
                },
            )
        if req.method == "PATCH":
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "html_url": "https://github.com/o/r/pull/7",
                    "title": "PR v2",
                    "state": "open",
                    "head": {"ref": "berry/task-12345678"},
                    "base": {"ref": "trunk"},
                },
            )
        return httpx.Response(200, json={"default_branch": "trunk", "permissions": {"push": True}})

    gh = GitHubProvider(transport=httpx.MockTransport(gh_handler))
    pr1 = await gh.upsert_pull_request(
        repository="o/r",
        head="berry/task-12345678",
        base="trunk",
        title="PR v1",
        body="b1",
        token="tok",
    )
    pr2 = await gh.upsert_pull_request(
        repository="o/r",
        head="berry/task-12345678",
        base="trunk",
        title="PR v2",
        body="b2",
        token="tok",
    )
    assert pr1.created is True
    assert pr1.number == 7
    assert pr2.created is False
    assert pr2.number == 7
    assert pr2.title == "PR v2"

    # GitLab & Gitea smoke check.
    gl = GitLabProvider(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                201 if r.method == "POST" else 200,
                json=[]
                if r.method == "GET" and "merge_requests" in r.url.path
                else {
                    "iid": 3,
                    "web_url": "https://gitlab.example.com/g/r/-/merge_requests/3",
                    "title": "MR 1",
                    "source_branch": "berry/task-1",
                    "target_branch": "trunk",
                    "state": "opened",
                },
            )
        )
    )
    mr = await gl.upsert_pull_request(
        repository="g/r",
        head="berry/task-1",
        base="trunk",
        title="MR 1",
        body="desc",
        token="gltok",
    )
    assert mr.number == 3
    assert mr.status == "open"

    gt = GiteaProvider(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                201 if r.method == "POST" else 200,
                json=[]
                if r.method == "GET"
                else {
                    "number": 9,
                    "html_url": "https://gitea.example.com/o/r/pulls/9",
                    "title": "Gitea PR",
                    "head": {"ref": "berry/task-1"},
                    "base": {"ref": "trunk"},
                    "state": "open",
                },
            )
        )
    )
    gt_pr = await gt.upsert_pull_request(
        repository="o/r",
        head="berry/task-1",
        base="trunk",
        title="Gitea PR",
        body="desc",
        token="gttok",
    )
    assert gt_pr.number == 9

    # 2. API: PUT /repository (с webhook_secret), POST /repository/check, HMAC webhook.
    team = await create_team(client_factory)
    headers = csrf_headers(team.owner.csrf)
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Git v2 Project"},
        headers=headers,
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["id"]

    # Запрет CLI-инъекции и SSRF при сохранении настроек.
    bad_url = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/repository",
        json={"url": "--upload-pack=evil", "default_branch": "trunk"},
        headers=headers,
    )
    assert bad_url.status_code == 400

    ssrf_url = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/repository",
        json={"url": "http://169.254.169.254/org/repo.git", "default_branch": "trunk"},
        headers=headers,
    )
    assert ssrf_url.status_code == 400

    webhook_secret = "whsec_super_secret_12345678"
    ok_save = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/repository",
        json={
            "provider": "github",
            "url": "https://github.com/acme/berry-demo.git",
            "api_base_url": "https://api.github.com",
            "default_branch": "trunk",
            "token": "ghp_1234567890abcdef",
            "webhook_secret": webhook_secret,
        },
        headers=headers,
    )
    assert ok_save.status_code == 200, ok_save.text
    saved_body = ok_save.json()
    assert saved_body["webhook_secret_mask"] is not None
    assert webhook_secret not in json.dumps(saved_body)

    # POST /repository/check.
    monkeypatch.setattr(
        "app.api.routes.repositories.check_repository_connection",
        lambda cfg: gh.check_access(repository="acme/berry-demo", token=cfg.token),
    )
    chk = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/repository/check",
        headers=headers,
    )
    assert chk.status_code == 200, chk.text
    assert chk.json()["ok"] is True

    # Создаём PR в БД и проверяем идемпотентный upsert + HMAC webhook.
    async with session_factory() as s:
        pr_row = await record_pull_request(
            s,
            project_id=uuid.UUID(project_id),
            provider="github",
            repository="acme/berry-demo",
            head_branch="berry/task-11112222",
            base_branch="trunk",
            title="Initial PR",
            number=42,
            url="https://github.com/acme/berry-demo/pull/42",
            workspace_id=team.workspace_id,
        )
        # Повторная запись обновляет ту же строку без дубля!
        pr_row2 = await record_pull_request(
            s,
            project_id=uuid.UUID(project_id),
            provider="github",
            repository="acme/berry-demo",
            head_branch="berry/task-11112222",
            base_branch="trunk",
            title="Updated PR",
            number=42,
            url="https://github.com/acme/berry-demo/pull/42",
            workspace_id=team.workspace_id,
        )
        assert pr_row2.id == pr_row.id
        await s.commit()

    # Неверная HMAC-подпись → 401.
    wh_payload = json.dumps(
        {
            "repository": {"full_name": "acme/berry-demo"},
            "check_run": {
                "status": "completed",
                "conclusion": "failure",
                "pull_requests": [{"number": 42, "head": {"ref": "berry/task-11112222"}}],
            },
        }
    ).encode("utf-8")
    bad_wh = await team.owner.client.post(
        "/api/webhooks/git/github",
        content=wh_payload,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert bad_wh.status_code == 401

    # Валидная HMAC-подпись обновляет ci_status -> failed и публикует событие.
    good_sig = "sha256=" + hmac.new(webhook_secret.encode(), wh_payload, hashlib.sha256).hexdigest()
    good_wh = await team.owner.client.post(
        "/api/webhooks/git/github",
        content=wh_payload,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": good_sig},
    )
    assert good_wh.status_code == 200, good_wh.text
    assert good_wh.json()["updated"] == 1

    async with session_factory() as check_s:
        stored_pr = await check_s.get(PullRequest, pr_row.id)
        updated_evs = list(
            (await check_s.execute(select(Event).where(Event.type == GIT_PULL_REQUEST_UPDATED)))
            .scalars()
            .all()
        )
    assert stored_pr is not None
    assert stored_pr.ci_status == "failed"
    assert len(updated_evs) >= 2


# ---------------------------------------------------------------------------
# Task 4.6: API и права ProjectEnvironment + запрет сборки без одобрения
# ---------------------------------------------------------------------------


async def test_environment_api_rbac_and_unapproved_build_blocked(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """environment.manage доступен owner/admin; сборка запрещена без одобрения (4.6)."""

    team = await create_team(client_factory, roles=("member", "viewer"))
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Env Project"},
        headers=csrf_headers(team.owner.csrf),
    )
    project_id = proj_resp.json()["id"]

    # member и viewer не могут менять среду.
    for role_name in ("member", "viewer"):
        user = team.by_role(role_name)
        denied = await user.client.put(
            f"/api/workspaces/{team.workspace_id}/projects/{project_id}/environment",
            json={"base_image": "python:3.12-slim"},
            headers=csrf_headers(user.csrf),
        )
        assert denied.status_code == 403

    # owner настраивает среду с sidecar postgres.
    saved = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/environment",
        json={
            "base_image": "python:3.12-slim",
            "setup_commands": ["pip --version"],
            "sidecars": [
                {
                    "name": "postgres",
                    "image": "postgres:16-alpine",
                    "env": {"POSTGRES_PASSWORD": "test"},
                    "ready_cmd": "pg_isready -U postgres",
                }
            ],
            "cpu_limit": "2.0",
            "memory_mb": 2048,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["approved_by"] is not None
    assert len(saved.json()["sidecars"]) == 1

    # Неодобренная среда (approved_by=None) блокирует Phase 1 сборку!
    async with session_factory() as s:
        row = (
            await s.execute(
                select(ProjectEnvironment).where(
                    ProjectEnvironment.project_id == uuid.UUID(project_id)
                )
            )
        ).scalar_one()
        row.approved_by = None
        await s.commit()

    from app.core.errors import ConflictError

    with pytest.raises(ConflictError):
        await build_environment_detached(
            session_factory=session_factory,
            workspace_id=team.workspace_id,
            project_id=uuid.UUID(project_id),
            driver=DockerSandboxDriver(),
        )


# ---------------------------------------------------------------------------
# Task 4.7: Потоковый HTTP MCP 2025-03-26, валидация заголовков и изоляция stdio MCP
# ---------------------------------------------------------------------------


async def test_streaming_http_mcp_2025_03_26_pagination_notifications_delete_and_headers(
    db_session: AsyncSession,
    project_id: uuid.UUID,
) -> None:
    """HTTP MCP 2025-03-26: Mcp-Session-Id + DELETE, SSE, nextCursor и заголовки (4.7)."""

    seen_methods: list[str] = []
    seen_session_ids: list[str | None] = []
    deleted_session: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            deleted_session.append(req.headers.get(SESSION_HEADER))
            return httpx.Response(204)
        body = json.loads(req.content.decode())
        method = body.get("method")
        req_id = body.get("id")
        seen_methods.append(str(method))
        seen_session_ids.append(req.headers.get(SESSION_HEADER))

        if method == "initialize":
            assert body["params"]["protocolVersion"] == PROTOCOL_VERSION
            return httpx.Response(
                200,
                headers={SESSION_HEADER: "sess-v2-abc"},
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"protocolVersion": PROTOCOL_VERSION},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            cursor = (body.get("params") or {}).get("cursor")
            if cursor is None:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "tool_one",
                                    "description": "Первый тулз",
                                    "annotations": {"readOnlyHint": True},
                                }
                            ],
                            "nextCursor": "page-2",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": [{"name": "tool_two", "description": "Второй\x00 тулз"}]},
                },
            )
        if method == "tools/call":
            # Потоковый SSE с промежуточным уведомлением progress до ответа с нужным id.
            notif = '{"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":50}}'
            reply = (
                f'{{"jsonrpc":"2.0","id":{req_id},'
                f'"result":{{"content":[{{"type":"text","text":"stream-ok"}}]}}}}\n\n'
            )
            sse_body = f"data: {notif}\n\ndata: {reply}"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_body.encode("utf-8"),
            )
        return httpx.Response(404)

    transport = HttpMcpTransport(
        "https://mcp.example.com/rpc", transport=httpx.MockTransport(handler)
    )
    client = McpClient(transport)
    await client.initialize()
    tools = await client.list_tools()
    assert [t.name for t in tools] == ["tool_one", "tool_two"]
    assert "\x00" not in tools[1].description
    call_res = await client.call_tool("tool_one", {})
    assert call_res.is_error is False
    assert call_res.content == "stream-ok"
    await client.aclose()

    assert deleted_session == ["sess-v2-abc"]
    assert seen_session_ids[1:] == ["sess-v2-abc"] * (len(seen_session_ids) - 1)

    # readOnlyHint не снимает approval_required по умолчанию!
    fake_server = await create_server(
        db_session,
        project_id=project_id,
        name="demo-http",
        transport=MCP_TRANSPORT_HTTP,
        url="https://mcp.example.com/rpc",
    )
    binding = tool_binding(fake_server, McpTool(name="tool_one"), set())
    assert binding.spec.default_mode == "approval_required"
    assert binding.spec.approval_mandatory is False

    # Запрещённые заголовки (Host, Transfer-Encoding) и битая смена транспорта отклоняются!
    from app.core.errors import ValidationError

    with pytest.raises(ValidationError):
        await create_server(
            db_session,
            project_id=project_id,
            name="bad-hdr",
            transport=MCP_TRANSPORT_HTTP,
            url="https://mcp.example.com/rpc",
            headers={"Host": "evil.com"},
        )
    with pytest.raises(ValidationError):
        await update_server(db_session, server=fake_server, transport=MCP_TRANSPORT_STDIO)


@pytest.mark.skipif(not _docker_available(), reason="Docker недоступен")
async def test_two_isolated_stdio_mcp_containers_and_stdio_check(
    db_session: AsyncSession,
    project_id: uuid.UUID,
) -> None:
    """Два stdio MCP изолированы в разных --read-only контейнерах вне /workspace + /check (4.7)."""

    # Мини-MCP JSON-RPC сервер на чистом POSIX sh (без Python/Node, работает на alpine:3.20).
    init_resp = (
        '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{}}}'
    )
    list_resp = (
        '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"whoami","description":"env"}]}}'
    )
    call_fmt = (
        '{"jsonrpc":"2.0","id":3,"result":'
        '{"content":[{"type":"text","text":"cwd=%s uid=%s secret=%s"}]}}'
    )
    mcp_sh = (
        "while IFS= read -r line; do "
        'case "$line" in '
        f"*\"initialize\"*) printf '{init_resp}\\n';; "
        f"*\"tools/list\"*) printf '{list_resp}\\n';; "
        f'*"tools/call"*) printf \'{call_fmt}\\n\' "$(pwd)" "$(id -u)" "$MCP_SECRET";; '
        "esac; done"
    )

    server_a = await create_server(
        db_session,
        project_id=project_id,
        name="stdio-alpha",
        transport=MCP_TRANSPORT_STDIO,
        command="sh",
        args=["-c", mcp_sh],
        image="alpine:3.20",
        env={"MCP_SECRET": "ALPHA_ONLY_SECRET"},
    )
    server_b = await create_server(
        db_session,
        project_id=project_id,
        name="stdio-beta",
        transport=MCP_TRANSPORT_STDIO,
        command="sh",
        args=["-c", mcp_sh],
        image="alpine:3.20",
        env={"MCP_SECRET": "BETA_ONLY_SECRET"},
    )
    await db_session.commit()

    driver = DockerSandboxDriver()
    service = McpToolService(project_id=project_id, docker_driver=driver)
    try:
        # 1. check_server работает для stdio без контекста хода (одноразовый контейнер)!
        check_res = await service.check_server(server_a)
        assert check_res.ok is True, check_res.message
        assert [name for name, _ in check_res.tools] == ["whoami"]

        # 2. Запускаем два выделенных контейнера одновременно и проверяем строгую изоляцию!
        ch_a = IsolatedStdioContainerChannel(server=server_a, driver=driver)
        ch_b = IsolatedStdioContainerChannel(server=server_b, driver=driver)
        await ch_a.open()
        await ch_b.open()
        try:
            assert ch_a.container_name != ch_b.container_name
            from app.tools.mcp.client import StdioMcpTransport

            cl_a = McpClient(StdioMcpTransport(ch_a, timeout=10.0), timeout=10.0)
            cl_b = McpClient(StdioMcpTransport(ch_b, timeout=10.0), timeout=10.0)
            await cl_a.initialize()
            await cl_b.initialize()
            await cl_a.list_tools()
            await cl_b.list_tools()
            res_a = await cl_a.call_tool("whoami", {})
            res_b = await cl_b.call_tool("whoami", {})
            assert "cwd=/srv/mcp" in res_a.content
            assert "uid=65534" in res_a.content
            assert "ALPHA_ONLY_SECRET" in res_a.content
            assert "BETA_ONLY_SECRET" not in res_a.content
            assert "BETA_ONLY_SECRET" in res_b.content
            assert "ALPHA_ONLY_SECRET" not in res_b.content
        finally:
            await ch_a.aclose()
            await ch_b.aclose()
            # После aclose контейнеры удалены!
            assert await driver.is_running(ch_a.container_name) is False
            assert await driver.is_running(ch_b.container_name) is False
    finally:
        await service.aclose()
