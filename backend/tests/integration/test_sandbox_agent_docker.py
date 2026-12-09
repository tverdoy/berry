"""Интеграционные Docker-тесты статического `berry-sandbox-agent` на `alpine` и `debian`.

Проверяют работу статического бинарника в контейнерах без Python и ripgrep (`alpine:3.20` на
musl и `debian:bookworm-slim` на glibc) с доставкой через read-only daemon-local именованный
том `berry-agent-<sha>-<arch>` (D4). Все тестовые контейнеры и тома удаляются в `finally`.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.tools.sandbox.agent_client import (
    AGENT_MOUNT_DIR,
    SandboxAgentClient,
    SandboxAgentError,
    agent_binary_path,
    clear_agent_volume_cache,
    detect_daemon_arch,
    ensure_agent_volume,
)
from app.tools.sandbox.daemon import SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL, SandboxDaemon
from app.tools.sandbox.driver import (
    KEEPALIVE_COMMAND,
    SandboxUnavailableError,
    SubprocessCommandRunner,
)
from app.tools.sandbox.paths import (
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
)

TEST_IMAGES = ("alpine:3.20", "debian:bookworm-slim")


async def _ensure_docker_ready(runner: SubprocessCommandRunner, daemon: SandboxDaemon) -> str:
    """Проверяет доступность Docker CLI и демона и возвращает архитектуру демона."""

    if os.environ.get("BERRY_TEST_DOCKER") == "0":
        pytest.skip("BERRY_TEST_DOCKER=0: Docker-тест агента пропущен")
    if shutil.which("docker") is None:
        pytest.skip("CLI docker не найден в PATH")
    try:
        return await detect_daemon_arch(runner, daemon=daemon)
    except SandboxUnavailableError as exc:
        pytest.skip(f"демон Docker недоступен: {exc}")


async def _image_available(
    runner: SubprocessCommandRunner, daemon: SandboxDaemon, image: str
) -> bool:
    res = await runner.run(
        ["docker", "image", "inspect", image], timeout_seconds=15.0, env=daemon.env()
    )
    return res.returncode == 0


@pytest_asyncio.fixture
async def docker_agent_env() -> AsyncIterator[
    tuple[SubprocessCommandRunner, SandboxDaemon, str, str]
]:
    """Подготавливает тестовый том `berry-agent-<sha>-<arch>` и убирает его в finally."""

    runner = SubprocessCommandRunner()
    daemon = SandboxDaemon(mode=SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL)
    arch = await _ensure_docker_ready(runner, daemon)

    binary = agent_binary_path(arch)
    clear_agent_volume_cache()
    volume_name = await ensure_agent_volume(
        runner,
        daemon=daemon,
        arch=arch,
        binary_path=binary,
        helper_image="alpine:3.20",
    )
    try:
        yield runner, daemon, arch, volume_name
    finally:
        clear_agent_volume_cache()
        await runner.run(
            ["docker", "volume", "rm", "-f", volume_name],
            timeout_seconds=30.0,
            env=daemon.env(),
        )


@pytest.mark.parametrize("image", TEST_IMAGES)
async def test_sandbox_agent_full_suite_in_container(
    image: str,
    docker_agent_env: tuple[SubprocessCommandRunner, SandboxDaemon, str, str],
) -> None:
    """Полная проверка файловых операций, защиты и shell_exec в `alpine` и `debian`."""

    runner, daemon, _arch, agent_volume = docker_agent_env
    if not await _image_available(runner, daemon, image):
        pytest.skip(f"Образ {image} отсутствует локально")

    suffix = uuid.uuid4().hex[:10]
    container_name = f"berry-agent-test-{suffix}"
    workspace_volume = f"berry-agent-test-ws-{suffix}"

    create_ws = await runner.run(
        [
            "docker",
            "volume",
            "create",
            "--label",
            "berry.managed=true",
            "--label",
            "berry.resource_kind=test_workspace",
            workspace_volume,
        ],
        timeout_seconds=30.0,
        env=daemon.env(),
    )
    assert create_ws.returncode == 0, create_ws.stderr.decode("utf-8", errors="replace")

    try:
        # Стартуем изолированный read-only контейнер с :ro томом агента и отдельным рабочим томом.
        start_res = await runner.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--ipc",
                "private",
                "--network",
                "none",
                "--memory",
                "256m",
                "--cpus",
                "1",
                "--pids-limit",
                "128",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",  # noqa: S108 - tmpfs контейнера песочницы
                "-v",
                f"{agent_volume}:{AGENT_MOUNT_DIR}:ro",
                "-v",
                f"{workspace_volume}:/workspace",
                "--workdir",
                "/workspace",
                image,
                *KEEPALIVE_COMMAND,
            ],
            timeout_seconds=30.0,
            env=daemon.env(),
        )
        assert start_res.returncode == 0, start_res.stderr.decode("utf-8", errors="replace")

        # Делаем /workspace доступным UID 1000:1000 (при --cap-drop ALL) и работаем от него.
        chmod_res = await runner.run(
            ["docker", "exec", container_name, "chmod", "0777", "/workspace"],
            timeout_seconds=15.0,
            env=daemon.env(),
        )
        assert chmod_res.returncode == 0, chmod_res.stderr.decode("utf-8", errors="replace")

        client = SandboxAgentClient(
            container_name,
            runner=runner,
            daemon=daemon,
            user="1000:1000",
            secrets=("SUPER_SECRET_TEST_TOKEN",),
        )

        # 0. Убеждаемся, что внутри образа нет python3/rg, UID ненулевой и том агента read-only.
        env_check = await client.shell_exec(
            "id -u; "
            "command -v python3 >/dev/null 2>&1 && echo has_python || echo no_python; "
            "command -v rg >/dev/null 2>&1 && echo has_rg || echo no_rg; "
            "touch /opt/berry/pwn 2>/dev/null && echo writable || echo readonly"
        )
        assert env_check.exit_code == 0
        assert env_check.stdout.splitlines()[0].strip() == "1000"
        assert "no_python" in env_check.stdout
        assert "no_rg" in env_check.stdout
        assert "readonly" in env_check.stdout

        # 1. write_file + read_file (нумерация строк, диапазоны, file_too_large с подсказкой).
        lines_payload = "".join(f"line_{i:03d}_payload_text\n" for i in range(1, 61))
        w_res = await client.write_file("src/module.py", content=lines_payload)
        assert w_res.path == "src/module.py"
        assert w_res.bytes_written == len(lines_payload.encode("utf-8"))

        r_slice = await client.read_file("src/module.py", offset_line=10, limit_lines=5)
        assert r_slice.total_lines == 60
        assert r_slice.start_line == 10
        assert r_slice.end_line == 14
        assert r_slice.truncated is True
        assert "10: line_010_payload_text" in r_slice.content
        assert "14: line_014_payload_text" in r_slice.content

        with pytest.raises(FileTooLargeError) as too_big:
            await client.read_file("src/module.py", max_bytes=120)
        assert "offset_line" in too_big.value.message
        assert "limit_lines" in too_big.value.message

        r_large_range = await client.read_file(
            "src/module.py", offset_line=1, limit_lines=2, max_bytes=120
        )
        assert r_large_range.start_line == 1
        assert r_large_range.end_line == 2

        # 2. edit_file: not_found, ambiguous, exact, replace_all.
        await client.write_file("edit_me.txt", content="alpha\nbeta\nalpha\n")
        with pytest.raises(SandboxAgentError) as nf:
            await client.edit_file("edit_me.txt", old_text="nope", new_text="x")
        assert nf.value.code == "edit_not_found"

        with pytest.raises(SandboxAgentError) as amb:
            await client.edit_file("edit_me.txt", old_text="alpha", new_text="ALPHA")
        assert amb.value.code == "edit_ambiguous"

        e_one = await client.edit_file("edit_me.txt", old_text="beta", new_text="BETA")
        assert e_one.replacements == 1
        e_all = await client.edit_file(
            "edit_me.txt", old_text="alpha", new_text="OMEGA", replace_all=True
        )
        assert e_all.replacements == 2
        e_check = await client.read_file("edit_me.txt")
        assert "1: OMEGA\n2: BETA\n3: OMEGA" == e_check.content

        # 3. apply_patch: изменение + создание + удаление.
        await client.write_file("old.txt", content="remove me\n")
        patch_text = "\n".join(
            [
                "diff --git a/edit_me.txt b/edit_me.txt",
                "--- a/edit_me.txt",
                "+++ b/edit_me.txt",
                "@@ -1,3 +1,3 @@",
                " OMEGA",
                "-BETA",
                "+GAMMA",
                " OMEGA",
                "diff --git a/created/new.txt b/created/new.txt",
                "--- /dev/null",
                "+++ b/created/new.txt",
                "@@ -0,0 +1,2 @@",
                "+hello",
                "+world",
                "diff --git a/old.txt b/old.txt",
                "--- a/old.txt",
                "+++ /dev/null",
                "@@ -1 +0,0 @@",
                "-remove me",
                "",
            ]
        )
        p_res = await client.apply_patch(patch_text)
        assert "edit_me.txt" in p_res.modified
        assert "created/new.txt" in p_res.created
        assert "old.txt" in p_res.deleted
        assert "2: GAMMA" in (await client.read_file("edit_me.txt")).content
        assert "1: hello\n2: world" == (await client.read_file("created/new.txt")).content

        # 4. move_file и delete_file.
        mv = await client.move_file("created/new.txt", "moved/final.txt")
        assert mv.moved is True
        assert "1: hello" in (await client.read_file("moved/final.txt")).content
        dl = await client.delete_file("moved/final.txt")
        assert dl.deleted is True
        with pytest.raises(SandboxAgentError) as gone:
            await client.read_file("moved/final.txt")
        assert gone.value.code == "file_not_found"

        # 5. glob_files с корневым и вложенным .gitignore + пропуск .git.
        await client.write_file(".gitignore", content="*.log\n!keep.log\nbuild/\n")
        await client.write_file("keep.log", content="keep me\n")
        await client.write_file("drop.log", content="drop me\n")
        await client.write_file("build/gen.py", content="ignored\n")
        await client.write_file("pkg/.gitignore", content="secret.py\n")
        await client.write_file("pkg/good.py", content="def greet(): return 'Hello Berry'\n")
        await client.write_file("pkg/secret.py", content="def greet(): return 'hidden'\n")
        # Создаём .git/config, бинарник, симлинк за предел и FIFO внутри контейнера.
        setup_traps = await client.shell_exec(
            "mkdir -p /workspace/.git && echo '[core]' > /workspace/.git/config && "
            "printf 'hello\\000binary\\n' > /workspace/bin.dat && "
            "ln -s /etc/passwd /workspace/escape.link && "
            "ln -s /etc /workspace/etc.link && "
            "mkfifo /workspace/trap.fifo"
        )
        assert setup_traps.exit_code == 0, setup_traps.stderr

        glob_py = await client.glob_files("**/*.py")
        assert glob_py.files == ("pkg/good.py", "src/module.py")
        glob_logs = await client.glob_files("**/*.log")
        assert glob_logs.files == ("keep.log",)

        # 6. grep_search с ReDoS-паттерном, case_insensitive и пропуском бинарников.
        await client.write_file("redos.txt", content=("a" * 10000) + "b\n")
        grep_ok = await client.grep_search("hello berry", case_insensitive=True, glob="*.py")
        assert grep_ok.total_matches == 1
        assert grep_ok.matches[0].path == "pkg/good.py"

        grep_bin = await client.grep_search("binary", glob="*.dat")
        assert grep_bin.total_matches == 0

        t0 = time.monotonic()
        grep_redos = await client.grep_search(r"(a+)+$", path="redos.txt")
        elapsed_redos = time.monotonic() - t0
        assert grep_redos.total_matches == 0
        assert elapsed_redos < 2.0

        # 7. Жёсткая защита: .git, .., /etc/passwd, симлинки и FIFO без зависания.
        for bad_path in (
            ".git/config",
            "../etc/passwd",
            "/etc/passwd",
            "escape.link",
            "etc.link/passwd",
        ):
            with pytest.raises(PathOutsideWorkspaceError):
                await client.read_file(bad_path)
            with pytest.raises(PathOutsideWorkspaceError):
                await client.write_file(bad_path, content="x")

        t_fifo = time.monotonic()
        with pytest.raises(NotARegularFileError):
            await client.read_file("trap.fifo")
        with pytest.raises(NotARegularFileError):
            await client.write_file("trap.fifo", content="x")
        with pytest.raises(NotARegularFileError):
            await client.delete_file("trap.fifo")
        assert (time.monotonic() - t_fifo) < 3.0

        # 8. shell_exec: стриминг, редакция секретов, head+tail усечение и таймаут process group.
        chunks: list[tuple[str, str]] = []

        async def collect_chunk(stream_name: str, text: str) -> None:
            chunks.append((stream_name, text))

        stream_res = await client.shell_exec(
            "echo 'stdout_marker SUPER_SECRET_TEST_TOKEN'; "
            "echo 'stderr_marker Bearer secret_bearer_token_9999' >&2",
            on_chunk=collect_chunk,
        )
        assert stream_res.exit_code == 0
        assert stream_res.timed_out is False
        assert "stdout_marker" in stream_res.stdout
        assert "stderr_marker" in stream_res.stderr
        assert "SUPER_SECRET_TEST_TOKEN" not in stream_res.stdout
        assert "secret_bearer_token_9999" not in stream_res.stderr
        assert any(s == "stdout" and "stdout_marker" in d for s, d in chunks)
        assert any(s == "stderr" and "stderr_marker" in d for s, d in chunks)
        assert all("SUPER_SECRET_TEST_TOKEN" not in d for _, d in chunks)
        assert all("secret_bearer_token_9999" not in d for _, d in chunks)

        # Head+tail усечение большого вывода.
        ht_cmd = (
            "printf 'HEAD_START_'; "
            "i=0; while [ $i -lt 300 ]; do printf 'MMMMMMMMMM'; i=$((i+1)); done; "
            "printf '_TAIL_END'"
        )
        ht_res = await client.shell_exec(ht_cmd, max_output_bytes=200)
        assert ht_res.exit_code == 0
        assert ht_res.truncated is True
        assert ht_res.omitted_bytes > 2000
        assert ht_res.stdout.startswith("HEAD_START_")
        assert ht_res.stdout.endswith("_TAIL_END")
        assert f"[... omitted {ht_res.omitted_bytes} bytes ...]" in ht_res.stdout

        # Таймаут убивает всю группу процессов (-pgid SIGKILL) без утечки фонового sleep.
        to_res = await client.shell_exec(
            "sleep 30 & wait",
            timeout_seconds=1.0,
        )
        assert to_res.timed_out is True
        assert to_res.exit_code != 0
        await asyncio.sleep(0.1)
        ps_check = await client.shell_exec("ps aux 2>/dev/null || ps -ef 2>/dev/null || ps")
        assert "sleep 30" not in ps_check.stdout
    finally:
        await runner.run(
            ["docker", "rm", "-f", container_name], timeout_seconds=30.0, env=daemon.env()
        )
        await runner.run(
            ["docker", "volume", "rm", "-f", workspace_volume],
            timeout_seconds=30.0,
            env=daemon.env(),
        )


async def test_sandbox_agent_git_operations_in_container(
    docker_agent_env: tuple[SubprocessCommandRunner, SandboxDaemon, str, str],
) -> None:
    """Проверка git_status, git_diff, git_log, git_commit и блокировки хуков внутри контейнера."""

    runner, daemon, _arch, agent_volume = docker_agent_env
    git_image = "berry-worker:latest"
    if not await _image_available(runner, daemon, git_image):
        pytest.skip(f"Образ с git ({git_image}) отсутствует локально")

    suffix = uuid.uuid4().hex[:10]
    container_name = f"berry-agent-test-git-{suffix}"
    workspace_volume = f"berry-agent-test-git-ws-{suffix}"

    create_ws = await runner.run(
        ["docker", "volume", "create", workspace_volume],
        timeout_seconds=30.0,
        env=daemon.env(),
    )
    assert create_ws.returncode == 0
    try:
        start_res = await runner.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--network",
                "none",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",  # noqa: S108 - tmpfs контейнера
                "-v",
                f"{agent_volume}:{AGENT_MOUNT_DIR}:ro",
                "-v",
                f"{workspace_volume}:/workspace",
                "--workdir",
                "/workspace",
                git_image,
                *KEEPALIVE_COMMAND,
            ],
            timeout_seconds=30.0,
            env=daemon.env(),
        )
        assert start_res.returncode == 0, start_res.stderr.decode("utf-8", errors="replace")

        chmod_res = await runner.run(
            ["docker", "exec", "--user", "0:0", container_name, "chmod", "0777", "/workspace"],
            timeout_seconds=15.0,
            env=daemon.env(),
        )
        assert chmod_res.returncode == 0, chmod_res.stderr.decode("utf-8", errors="replace")

        client = SandboxAgentClient(container_name, runner=runner, daemon=daemon)
        init_res = await client.shell_exec(
            "git init -b main && "
            "mkdir -p .git/hooks && "
            "printf '#!/bin/sh\\necho pwned > /workspace/hook_ran\\nexit 1\\n' "
            "> .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit"
        )
        assert init_res.exit_code == 0, init_res.stderr

        await client.write_file("a.txt", content="one\n")
        await client.write_file("b.txt", content="two\n")

        with pytest.raises(SandboxAgentError) as dash_err:
            await client.git_commit(message="bad", paths=["--amend"])
        assert dash_err.value.code == "invalid_arguments"

        with pytest.raises(PathOutsideWorkspaceError):
            await client.git_commit(message="bad", paths=["../escape.txt"])

        c_res = await client.git_commit(message="feat: add a", paths=["a.txt"])
        assert len(c_res.commit_sha) >= 7
        assert c_res.paths == ("a.txt",)

        # Хук pre-commit не должен был запуститься.
        with pytest.raises(SandboxAgentError) as no_hook:
            await client.read_file("hook_ran")
        assert no_hook.value.code == "file_not_found"

        st = await client.git_status()
        assert st.branch == "main"
        assert st.untracked == ("b.txt",)

        await client.write_file("a.txt", content="one\nchanged\n")
        diff = await client.git_diff(path="a.txt")
        assert "+changed" in diff.diff

        log = await client.git_log(limit=5)
        assert len(log.commits) == 1
        assert log.commits[0].subject == "feat: add a"
    finally:
        await runner.run(
            ["docker", "rm", "-f", container_name], timeout_seconds=30.0, env=daemon.env()
        )
        await runner.run(
            ["docker", "volume", "rm", "-f", workspace_volume],
            timeout_seconds=30.0,
            env=daemon.env(),
        )
