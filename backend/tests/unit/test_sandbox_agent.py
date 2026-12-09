"""Unit-тесты Python-обёртки агента песочницы, протокола RPC, head+tail и безопасности путей."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from app.tools.sandbox.agent_client import (
    AGENT_BINARY_NAME,
    AGENT_CONTAINER_PATH,
    AGENT_VOLUME_PREFIX,
    MANAGED_LABEL,
    RESOURCE_KIND_AGENT_BINARY,
    RESOURCE_KIND_LABEL,
    SandboxAgentClient,
    SandboxAgentError,
    agent_binary_path,
    agent_volume_name,
    build_agent_tar,
    clear_agent_volume_cache,
    ensure_agent_volume,
    normalize_agent_arch,
    truncate_head_tail,
    validate_workspace_relative_path,
)
from app.tools.sandbox.daemon import (
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SANDBOX_DOCKER_MODE_REMOTE,
    SandboxDaemon,
)
from app.tools.sandbox.driver import (
    CommandResult,
    CommandTimeoutError,
    SandboxExecTimeoutError,
    SandboxUnavailableError,
    SpawnedProcess,
)
from app.tools.sandbox.paths import (
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
)


@dataclass
class _RecordedCall:
    args: tuple[str, ...]
    stdin: bytes | None
    timeout_seconds: float | None
    env: dict[str, str] | None


class _FakeStreamWriter:
    """Минимальная имитация `asyncio.StreamWriter` для тестов потокового RPC."""

    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class _FakeSpawnedProcess:
    """Имитация долгоживущего процесса `docker exec -i` с предопределёнными строками stdout."""

    def __init__(self, stdout_lines: Sequence[bytes], *, stderr: bytes = b"") -> None:
        self._stdin = _FakeStreamWriter()
        self._stdout = asyncio.StreamReader()
        for line in stdout_lines:
            self._stdout.feed_data(line)
        self._stdout.feed_eof()
        self._stderr = asyncio.StreamReader()
        if stderr:
            self._stderr.feed_data(stderr)
        self._stderr.feed_eof()
        self.terminated = False

    @property
    def pid(self) -> int | None:
        return 4242

    @property
    def stdin(self) -> Any:
        return self._stdin

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return self._stdout

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return self._stderr

    async def wait(self) -> int:
        return 0

    def terminate(self) -> None:
        self.terminated = True


@dataclass
class _FakeRunner:
    """Фиктивный `CommandRunner`, фиксирующий вызовы и отдающий заранее заданные ответы."""

    responses: list[CommandResult | Exception] = field(default_factory=list)
    spawned: list[SpawnedProcess] = field(default_factory=list)
    calls: list[_RecordedCall] = field(default_factory=list)
    spawn_calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = field(default_factory=list)

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(
            _RecordedCall(
                args=tuple(args),
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                env=dict(env) if env is not None else None,
            )
        )
        if not self.responses:
            return CommandResult(returncode=0)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def spawn(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> SpawnedProcess:
        self.spawn_calls.append((tuple(args), dict(env) if env is not None else None))
        assert self.spawned, "Ожидался подготовленный SpawnedProcess"
        return self.spawned.pop(0)


def _rpc_ok(result: dict[str, Any]) -> CommandResult:
    line = json.dumps({"type": "result", "ok": True, "result": result}).encode("utf-8") + b"\n"
    return CommandResult(returncode=0, stdout=line)


def _rpc_err(code: str, message: str) -> CommandResult:
    line = (
        json.dumps({"type": "result", "ok": False, "error_code": code, "error": message}).encode(
            "utf-8"
        )
        + b"\n"
    )
    return CommandResult(returncode=0, stdout=line)


def test_normalize_agent_arch() -> None:
    assert normalize_agent_arch("x86_64") == "amd64"
    assert normalize_agent_arch("AMD64") == "amd64"
    assert normalize_agent_arch("aarch64") == "arm64"
    assert normalize_agent_arch("arm64") == "arm64"
    with pytest.raises(SandboxAgentError) as exc_info:
        normalize_agent_arch("riscv64")
    assert exc_info.value.code == "unsupported_architecture"


def test_agent_volume_name_and_tar(tmp_path: Path) -> None:
    binary = tmp_path / "berry-sandbox-agent-linux-arm64"
    payload = b"\x7fELFfake-static-binary-payload"
    binary.write_bytes(payload)

    expected_sha = hashlib.sha256(payload).hexdigest()[:12]
    assert agent_volume_name(binary, "aarch64") == f"{AGENT_VOLUME_PREFIX}-{expected_sha}-arm64"

    # Изменение содержимого бинарника меняет имя тома (content-addressed).
    binary2 = tmp_path / "berry-sandbox-agent-linux-amd64"
    binary2.write_bytes(payload + b"-v2")
    assert agent_volume_name(binary2, "x86_64") != agent_volume_name(binary, "x86_64")

    # Проверка tar-архива: USTAR, файл berry-sandbox-agent, права 0555.
    raw_tar = build_agent_tar(binary)
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
        members = archive.getmembers()
        assert len(members) == 1
        assert members[0].name == AGENT_BINARY_NAME
        assert members[0].mode == 0o555
        extracted = archive.extractfile(members[0])
        assert extracted is not None
        assert extracted.read() == payload


def test_agent_binary_path_lookup(tmp_path: Path) -> None:
    binary = tmp_path / "berry-sandbox-agent-linux-amd64"
    binary.write_bytes(b"binary-bytes")

    found = agent_binary_path("x86_64", bin_dir=tmp_path, allow_build=False)
    assert found == binary.resolve()

    with pytest.raises(SandboxUnavailableError):
        agent_binary_path("arm64", bin_dir=tmp_path, allow_build=False)


async def test_ensure_agent_volume_creates_uploads_tar_and_caches(tmp_path: Path) -> None:
    clear_agent_volume_cache()
    binary = tmp_path / "berry-sandbox-agent-linux-arm64"
    binary.write_bytes(b"\x7fELFbinary-content")
    daemon = SandboxDaemon(
        mode=SANDBOX_DOCKER_MODE_REMOTE,
        host="tcp://sandbox-host:2376",
        cert_path="/etc/berry/certs",
    )
    runner = _FakeRunner(
        responses=[
            # volume inspect -> отсутствует
            CommandResult(returncode=1, stderr=b"Error: No such volume"),
            # volume create -> ok
            CommandResult(returncode=0),
            # docker run --rm -i tar load -> ok
            CommandResult(returncode=0),
        ]
    )

    vol = await ensure_agent_volume(
        runner, daemon=daemon, arch="aarch64", binary_path=binary, docker_binary="docker"
    )
    assert vol == agent_volume_name(binary, "arm64")
    assert len(runner.calls) == 3

    create_call = runner.calls[1]
    assert create_call.args[:3] == ("docker", "volume", "create")
    assert f"{MANAGED_LABEL}=true" in create_call.args
    assert f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_BINARY}" in create_call.args
    assert create_call.env is not None
    assert create_call.env["DOCKER_HOST"] == "tcp://sandbox-host:2376"
    assert create_call.env["DOCKER_TLS_VERIFY"] == "1"

    load_call = runner.calls[2]
    assert "run" in load_call.args
    assert "-i" in load_call.args
    assert f"{vol}:/agent" in load_call.args
    assert load_call.stdin is not None
    with tarfile.open(fileobj=io.BytesIO(load_call.stdin), mode="r:") as archive:
        assert archive.getnames() == [AGENT_BINARY_NAME]

    # Повторный вызов берётся из кэша без обращений к Docker.
    vol2 = await ensure_agent_volume(
        runner, daemon=daemon, arch="arm64", binary_path=binary, docker_binary="docker"
    )
    assert vol2 == vol
    assert len(runner.calls) == 3


async def test_ensure_agent_volume_reuses_existing_nonempty_volume(tmp_path: Path) -> None:
    clear_agent_volume_cache()
    binary = tmp_path / "berry-sandbox-agent-linux-amd64"
    binary.write_bytes(b"payload-123")
    daemon = SandboxDaemon(mode=SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL)
    runner = _FakeRunner(
        responses=[
            CommandResult(returncode=0),  # volume inspect -> существует
            CommandResult(returncode=0),  # verify non-empty -> ok
        ]
    )

    vol = await ensure_agent_volume(
        runner, daemon=daemon, arch="amd64", binary_path=binary, docker_binary="docker"
    )
    assert vol == agent_volume_name(binary, "amd64")
    assert len(runner.calls) == 2
    assert runner.calls[1].stdin is None


async def test_client_protocol_operations_and_error_mapping() -> None:
    runner = _FakeRunner(
        responses=[
            _rpc_ok(
                {
                    "path": "src/main.py",
                    "content": "1: print('hi')",
                    "total_lines": 1,
                    "start_line": 1,
                    "end_line": 1,
                    "truncated": False,
                }
            ),
            _rpc_ok({"path": "src/main.py", "replacements": 1, "bytes_written": 20}),
            _rpc_ok(
                {
                    "files": ["a.py"],
                    "created": [],
                    "modified": ["a.py"],
                    "deleted": [],
                }
            ),
            _rpc_ok({"path": "new.txt", "bytes_written": 5}),
            _rpc_ok({"path": "new.txt", "deleted": True}),
            _rpc_ok({"src": "a.py", "dst": "b.py", "moved": True}),
            _rpc_ok({"files": ["b.py"], "total_matched": 1, "truncated": False}),
            _rpc_ok(
                {
                    "matches": [{"path": "b.py", "line": 3, "text": "hello"}],
                    "total_matches": 1,
                    "truncated": False,
                }
            ),
            _rpc_ok(
                {
                    "branch": "main",
                    "clean": False,
                    "staged": ["b.py"],
                    "unstaged": [],
                    "untracked": [],
                    "output": "## main\nA  b.py\n",
                }
            ),
            _rpc_ok({"diff": "+hello\n", "truncated": False}),
            _rpc_ok(
                {
                    "commits": [
                        {
                            "sha": "1234567890",
                            "short_sha": "1234567",
                            "author": "berry",
                            "date": "2026-12-09T00:00:00Z",
                            "subject": "feat: init",
                        }
                    ],
                    "output": "1234567 feat: init",
                }
            ),
            _rpc_ok({"commit_sha": "abcdef1", "message": "feat: ok", "paths": ["b.py"]}),
            _rpc_ok(
                {
                    "exit_code": 0,
                    "stdout": "Bearer supersecret12345678",
                    "stderr": "",
                    "truncated": False,
                    "omitted_bytes": 0,
                    "timed_out": False,
                    "duration_ms": 12,
                }
            ),
        ]
    )
    client = SandboxAgentClient(
        "berry-sandbox-1",
        runner=runner,
        docker_binary="docker",
        user="1000:1000",
        secrets=("my-custom-token-999",),
    )

    read_res = await client.read_file("src/main.py", offset_line=1, limit_lines=50)
    assert read_res.content == "1: print('hi')"
    assert runner.calls[0].args == (
        "docker",
        "exec",
        "-i",
        "--user",
        "1000:1000",
        "berry-sandbox-1",
        AGENT_CONTAINER_PATH,
        "--root",
        "/workspace",
    )

    edit_res = await client.edit_file("src/main.py", old_text="hi", new_text="bye")
    assert edit_res.replacements == 1

    patch_res = await client.apply_patch("--- a/a.py\n+++ b/a.py\n")
    assert patch_res.modified == ("a.py",)

    write_res = await client.write_file("new.txt", content="hello")
    assert write_res.bytes_written == 5

    del_res = await client.delete_file("new.txt")
    assert del_res.deleted is True

    mv_res = await client.move_file("a.py", "b.py")
    assert mv_res.moved is True

    glob_res = await client.glob_files("**/*.py")
    assert glob_res.files == ("b.py",)

    grep_res = await client.grep_search("hello", case_insensitive=True)
    assert len(grep_res.matches) == 1
    assert grep_res.matches[0].line == 3

    status_res = await client.git_status()
    assert status_res.branch == "main"
    assert status_res.staged == ("b.py",)

    diff_res = await client.git_diff(staged=True, path="b.py")
    assert "+hello" in diff_res.diff

    log_res = await client.git_log(limit=5)
    assert log_res.commits[0].short_sha == "1234567"

    commit_res = await client.git_commit(message="feat: ok", paths=["b.py"])
    assert commit_res.commit_sha == "abcdef1"

    exec_res = await client.shell_exec("echo token")
    assert "supersecret12345678" not in exec_res.stdout


async def test_client_streaming_shell_exec_and_redaction() -> None:
    proc = _FakeSpawnedProcess(
        stdout_lines=[
            (
                json.dumps(
                    {
                        "type": "chunk",
                        "stream": "stdout",
                        "data": "Authorization: Bearer tok_secret_value_12345\n",
                    }
                ).encode("utf-8")
                + b"\n"
            ),
            (
                json.dumps(
                    {
                        "type": "chunk",
                        "stream": "stderr",
                        "data": "leak=CUSTOM_SECRET_XYZ\n",
                    }
                ).encode("utf-8")
                + b"\n"
            ),
            (
                json.dumps(
                    {
                        "type": "result",
                        "ok": True,
                        "result": {
                            "exit_code": 0,
                            "stdout": "Authorization: Bearer tok_secret_value_12345\n",
                            "stderr": "leak=CUSTOM_SECRET_XYZ\n",
                            "truncated": False,
                            "omitted_bytes": 0,
                            "timed_out": False,
                            "duration_ms": 25,
                        },
                    }
                ).encode("utf-8")
                + b"\n"
            ),
        ]
    )
    runner = _FakeRunner(spawned=[proc])
    client = SandboxAgentClient(
        "berry-sandbox-stream",
        runner=runner,
        docker_binary="docker",
        secrets=("CUSTOM_SECRET_XYZ",),
    )

    received: list[tuple[str, str]] = []

    async def on_chunk(stream: str, text: str) -> None:
        received.append((stream, text))

    result = await client.shell_exec("echo test", on_chunk=on_chunk)
    assert result.exit_code == 0
    assert len(received) == 2
    assert received[0][0] == "stdout"
    assert "tok_secret_value_12345" not in received[0][1]
    assert received[1][0] == "stderr"
    assert "CUSTOM_SECRET_XYZ" not in received[1][1]
    assert "tok_secret_value_12345" not in result.stdout
    assert "CUSTOM_SECRET_XYZ" not in result.stderr
    assert "--cancel-on-eof" in runner.spawn_calls[0][0]


async def test_client_error_codes_and_timeouts() -> None:
    runner = _FakeRunner(
        responses=[
            _rpc_err("path_outside_workspace", "escaped"),
            _rpc_err("file_too_large", "too big"),
            _rpc_err("not_a_regular_file", "fifo"),
            _rpc_err("edit_ambiguous", "matched 3 times"),
            CommandTimeoutError("timed out"),
            CommandResult(returncode=1, stderr=b"Cannot connect to the Docker daemon"),
        ]
    )
    client = SandboxAgentClient("c1", runner=runner, docker_binary="docker")

    with pytest.raises(PathOutsideWorkspaceError):
        await client.read_file("../etc/passwd")
    with pytest.raises(FileTooLargeError):
        await client.read_file("huge.log")
    with pytest.raises(NotARegularFileError):
        await client.read_file("pipe.fifo")
    with pytest.raises(SandboxAgentError) as ambig:
        await client.edit_file("a.py", old_text="x", new_text="y")
    assert ambig.value.code == "edit_ambiguous"
    with pytest.raises(SandboxExecTimeoutError):
        await client.shell_exec("sleep 100", timeout_seconds=5)
    with pytest.raises(SandboxUnavailableError):
        await client.git_status()

    # Валидация диапазона таймаута на стороне клиента.
    with pytest.raises(SandboxAgentError) as bad_to:
        await client.shell_exec("echo hi", timeout_seconds=601)
    assert bad_to.value.code == "invalid_arguments"


def test_truncate_head_tail_40_60_and_utf8() -> None:
    small = b"short output"
    text, trunc, omitted = truncate_head_tail(small, 100)
    assert text == "short output"
    assert trunc is False
    assert omitted == 0

    payload = (b"H" * 40) + (b"M" * 500) + (b"T" * 60)
    text, trunc, omitted = truncate_head_tail(payload, 100)
    assert trunc is True
    assert omitted == 500
    assert text.startswith("H" * 40)
    assert text.endswith("T" * 60)
    assert "[... omitted 500 bytes ...]" in text

    # Многобайтовый UTF-8 (кириллица, 2 байта на символ) не ломается на границе среза.
    cyrillic = ("Ж" * 200).encode("utf-8")
    text_u, trunc_u, omitted_u = truncate_head_tail(cyrillic, 25)
    assert trunc_u is True
    assert omitted_u > 0
    assert "\ufffd" not in text_u


def test_validate_workspace_relative_path_security() -> None:
    assert validate_workspace_relative_path("src/app.py") == "src/app.py"
    assert validate_workspace_relative_path("/workspace/src/app.py") == "src/app.py"
    assert validate_workspace_relative_path(".gitignore") == ".gitignore"
    assert validate_workspace_relative_path(".", allow_root=True) == "."

    for bad in (
        "../secret.txt",
        "a/../../secret.txt",
        "/etc/passwd",
        ".git",
        ".git/config",
        "sub/.git/HEAD",
        ".GIT/hooks/pre-commit",
        "a\x00b",
    ):
        with pytest.raises(PathOutsideWorkspaceError):
            validate_workspace_relative_path(bad)
