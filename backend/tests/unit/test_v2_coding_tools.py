"""Unit-тесты Group 5 (v2): тулзы кодирования 2026, политики доверия, jsonschema и границы слоёв."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.core.errors import ValidationError
from app.tools.builtin.coding import (
    ApplyPatchTool,
    DeleteFileTool,
    EditFileTool,
    GlobFilesTool,
    GrepSearchTool,
    MoveFileTool,
    ReadFileTool,
    WriteFileTool,
)
from app.tools.builtin.git import GitCommitTool
from app.tools.builtin.shell import ShellExecTool
from app.tools.contracts import (
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ExecResult,
    SandboxRunInfo,
    ToolResult,
    ToolRunContext,
    ToolServices,
)
from app.tools.executor import truncate_result_explicit, validate_arguments
from app.tools.policy import (
    CommandRuleSet,
    evaluate_command_mode,
    validate_command_rules,
)


class _LocalSandbox:
    """Минимальный фейк песочницы на временном каталоге для unit-тестов тулзов."""

    def __init__(self, root: Path, *, exec_result: ExecResult | None = None) -> None:
        self._root = root
        self._exec_result = exec_result or ExecResult(exit_code=0, stdout="ok", stderr="")
        self.commands: list[tuple[str, float | None]] = []

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        _ = ctx
        return SandboxRunInfo(
            id=uuid.uuid4(),
            status="running",
            workspace_path=str(self._root),
        )

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        _ = (ctx, user, stdin)
        self.commands.append((command, timeout_seconds))
        return self._exec_result


class _FakeGitService:
    """Фейк сервиса git для проверки выборочного `git_commit(paths, message)`."""

    def __init__(self) -> None:
        self.commits: list[tuple[str, list[str] | None]] = []

    async def commit(
        self,
        ctx: ToolRunContext,
        *,
        message: str,
        paths: list[str] | None = None,
    ) -> ToolResult:
        _ = ctx
        self.commits.append((message, list(paths) if paths is not None else None))
        return ToolResult(content="Коммит создан: abc1234")


def _ctx(
    *,
    sandbox: Any = None,
    git: Any = None,
    emit_output_chunk: Any = None,
) -> ToolRunContext:
    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=sandbox, git=git),
        emit_output_chunk=emit_output_chunk,
    )


async def test_read_and_edit_large_file_over_150kb(tmp_path: Path) -> None:
    """Чтение диапазона 400..520 файла >150 КБ и точечная правка ровно 5 строк (D7)."""

    lines = [f"line-{i:04d}: " + ("a" * 160) for i in range(1, 1001)]
    big_file = tmp_path / "src" / "big.py"
    big_file.parent.mkdir(parents=True)
    big_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert big_file.stat().st_size > 150 * 1024

    ctx = _ctx(sandbox=_LocalSandbox(tmp_path))
    read_res = await ReadFileTool().execute(
        {"path": "src/big.py", "offset_line": 400, "limit_lines": 121}, ctx
    )
    assert not read_res.is_error
    assert read_res.truncated is True
    assert "400: line-0400:" in read_res.content
    assert "520: line-0520:" in read_res.content
    assert "521: line-0521:" not in read_res.content
    assert "[... truncated:" in read_res.content
    assert "offset_line=521" in read_res.content

    old_block = "\n".join(lines[409:414])
    new_block = "\n".join(f"edited-{i:04d}: updated" for i in range(410, 415))
    edit_res = await EditFileTool().execute(
        {"path": "src/big.py", "old_string": old_block, "new_string": new_block}, ctx
    )
    assert not edit_res.is_error
    updated_lines = big_file.read_text(encoding="utf-8").splitlines()
    assert len(updated_lines) == 1000
    assert updated_lines[408] == lines[408]
    assert updated_lines[409] == "edited-0410: updated"
    assert updated_lines[413] == "edited-0414: updated"
    assert updated_lines[414] == lines[414]


async def test_edit_file_ambiguous_and_replace_all(tmp_path: Path) -> None:
    """`edit_file` требует уникальности при `replace_all=false` и заменяет все при `true`."""

    target = tmp_path / "app.py"
    target.write_text("foo = 1\nbar = foo + foo\n", encoding="utf-8")
    ctx = _ctx(sandbox=_LocalSandbox(tmp_path))

    ambiguous = await EditFileTool().execute(
        {"path": "app.py", "old_string": "foo", "new_string": "baz"}, ctx
    )
    assert ambiguous.is_error
    assert ambiguous.error_code == "ambiguous_match"

    ok = await EditFileTool().execute(
        {"path": "app.py", "old_string": "foo", "new_string": "baz", "replace_all": True}, ctx
    )
    assert not ok.is_error
    assert target.read_text(encoding="utf-8") == "baz = 1\nbar = baz + baz\n"


async def test_apply_patch_write_move_delete_and_git_protection(tmp_path: Path) -> None:
    """`apply_patch`, `write_file`, `move_file`, `delete_file` и запрет `.git`."""

    ctx = _ctx(sandbox=_LocalSandbox(tmp_path))
    write_res = await WriteFileTool().execute(
        {"path": "a.txt", "content": "one\ntwo\nthree\n"}, ctx
    )
    assert not write_res.is_error

    diff = (
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1,3 +1,3 @@\n"
        " one\n"
        "-two\n"
        "+TWO\n"
        " three\n"
        "--- /dev/null\n"
        "+++ b/created.txt\n"
        "@@ -0,0 +1,2 @@\n"
        "+hello\n"
        "+world\n"
    )
    patch_res = await ApplyPatchTool().execute({"diff": diff}, ctx)
    assert not patch_res.is_error
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\nTWO\nthree\n"
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "hello\nworld\n"

    move_res = await MoveFileTool().execute({"src": "created.txt", "dst": "nested/moved.txt"}, ctx)
    assert not move_res.is_error
    assert not (tmp_path / "created.txt").exists()
    assert (tmp_path / "nested" / "moved.txt").read_text(encoding="utf-8") == "hello\nworld\n"

    del_res = await DeleteFileTool().execute({"path": "nested/moved.txt"}, ctx)
    assert not del_res.is_error
    assert not (tmp_path / "nested" / "moved.txt").exists()

    git_res = await WriteFileTool().execute({"path": ".git/config", "content": "evil"}, ctx)
    assert git_res.is_error
    assert git_res.error_code == "path_outside_workspace"


async def test_glob_and_grep_respect_gitignore_and_redos_guard(tmp_path: Path) -> None:
    """`glob_files` и `grep_search` игнорируют `node_modules`/`.venv` из `.gitignore` и ReDoS."""

    (tmp_path / ".gitignore").write_text("node_modules/\n.venv/\n*.log\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("SECRET_TOKEN\n", encoding="utf-8")
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "mod.py").write_text("SECRET_TOKEN\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text(
        "def hello():\n    return 'SECRET_TOKEN'\n", encoding="utf-8"
    )
    (tmp_path / "debug.log").write_text("SECRET_TOKEN\n", encoding="utf-8")

    ctx = _ctx(sandbox=_LocalSandbox(tmp_path))
    glob_res = await GlobFilesTool().execute({"pattern": "**/*.py"}, ctx)
    assert not glob_res.is_error
    assert "src/main.py" in glob_res.content
    assert ".venv" not in glob_res.content

    grep_res = await GrepSearchTool().execute({"pattern": "SECRET_TOKEN"}, ctx)
    assert not grep_res.is_error
    assert "src/main.py:2:" in grep_res.content
    assert "node_modules" not in grep_res.content
    assert ".venv" not in grep_res.content
    assert "debug.log" not in grep_res.content

    redos_res = await GrepSearchTool().execute({"pattern": "(a+)+$"}, ctx)
    assert redos_res.is_error
    assert redos_res.error_code == "invalid_arguments"


async def test_shell_exec_cwd_streaming_and_timeout_bounds(tmp_path: Path) -> None:
    """`shell_exec` поддерживает `cwd`, диапазон таймаута 1..600, `stdout`/`stderr` и чанки."""

    chunks: list[tuple[str, str]] = []

    async def on_chunk(stream: str, data: str) -> None:
        chunks.append((stream, data))

    sandbox = _LocalSandbox(
        tmp_path, exec_result=ExecResult(exit_code=1, stdout="out line", stderr="err traceback")
    )
    ctx = _ctx(sandbox=sandbox, emit_output_chunk=on_chunk)
    res = await ShellExecTool().execute(
        {"command": "pytest -q", "cwd": "backend", "timeout_seconds": 120}, ctx
    )
    assert res.is_error
    assert res.error_code == "sandbox_exec_failed"
    assert res.preserve_tail is True
    assert "[stdout]" in res.content
    assert "[stderr]" in res.content
    assert "err traceback" in res.content
    assert sandbox.commands == [("cd -- backend && pytest -q", 120.0)]
    assert chunks == [("stdout", "out line"), ("stderr", "err traceback")]

    bad_timeout = await ShellExecTool().execute({"command": "echo hi", "timeout_seconds": 999}, ctx)
    assert bad_timeout.is_error
    assert bad_timeout.error_code == "invalid_arguments"


async def test_git_commit_selective_paths() -> None:
    """`git_commit` передаёт выборочный список `paths` в `GitService.commit`."""

    git = _FakeGitService()
    res = await GitCommitTool().execute(
        {"message": "feat: add module", "paths": ["src/a.py", "tests/test_a.py"]},
        _ctx(git=git),
    )
    assert not res.is_error
    assert git.commits == [("feat: add module", ["src/a.py", "tests/test_a.py"])]


def test_validate_arguments_reports_all_errors_with_draft202012() -> None:
    """`Draft202012Validator` возвращает ВСЕ ошибочные поля за один вызов."""

    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "limit_lines": {"type": "integer", "minimum": 1, "maximum": 2000},
            "offset_line": {"type": "integer", "minimum": 1},
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    err = validate_arguments({"limit_lines": 5000, "offset_line": "bad", "extra_field": 1}, schema)
    assert err is not None
    assert "path" in err
    assert "limit_lines" in err
    assert "offset_line" in err
    assert "extra_field" in err


def test_command_rules_validation_and_evaluation() -> None:
    """Regex-правила команд: валидация ReDoS и приоритет deny > approval > allow > base."""

    validated = validate_command_rules(
        {
            "allow_patterns": [r"^pytest\b"],
            "approval_patterns": [r"\brm\s+-rf\b"],
            "deny_patterns": [r"\bdd\s+if="],
        }
    )
    assert validated is not None
    rules = CommandRuleSet(
        allow_patterns=tuple(validated["allow_patterns"]),
        approval_patterns=tuple(validated["approval_patterns"]),
        deny_patterns=tuple(validated["deny_patterns"]),
    )
    assert evaluate_command_mode(TOOL_MODE_APPROVAL_REQUIRED, "pytest -q", rules) == (
        TOOL_MODE_ALLOWED
    )
    assert evaluate_command_mode(TOOL_MODE_ALLOWED, "rm -rf /tmp/x", rules) == (
        TOOL_MODE_APPROVAL_REQUIRED
    )
    assert evaluate_command_mode(TOOL_MODE_ALLOWED, "dd if=/dev/zero", rules) == (
        TOOL_MODE_DISABLED
    )
    assert evaluate_command_mode(TOOL_MODE_ALLOWED, "ls -la", rules) == TOOL_MODE_ALLOWED

    with pytest.raises(ValidationError):
        validate_command_rules({"deny_patterns": ["(a+)+$"]})
    with pytest.raises(ValidationError):
        validate_command_rules({"allow_patterns": ["[unclosed"]})


def test_head_tail_truncation_preserves_traceback_and_spill_ref() -> None:
    """Усечение команд сохраняет начало и хвост вывода с трейсбеком и ссылкой на spill."""

    header = "=== pytest session starts ===\n"
    middle = "PASSED tests/test_ok.py::test_item\n" * 400
    tail = "\nFAILED tests/test_fail.py::test_boom - AssertionError: expected 42\n"
    full = header + middle + tail

    rendered, cut = truncate_result_explicit(
        full,
        600,
        preserve_tail=True,
        spill_ref="spill://turn-1/call-1.log",
    )
    assert cut is True
    assert "pytest session starts" in rendered
    assert "AssertionError: expected 42" in rendered
    assert "[... truncated:" in rendered
    assert "spill://turn-1/call-1.log" in rendered


def test_tools_layer_has_zero_domain_imports_ast() -> None:
    """Архитектурный тест: `app/tools/**` не импортирует office, workflow, coo, bootstrap."""

    tools_dir = Path(__file__).resolve().parents[2] / "app" / "tools"
    forbidden_prefixes = (
        "app.office",
        "app.workflow",
        "app.coo",
        "app.bootstrap",
    )
    violations: list[str] = []
    for py_file in sorted(tools_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(forbidden_prefixes):
                        rel = py_file.relative_to(tools_dir)
                        violations.append(f"{rel}:{node.lineno}: {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(forbidden_prefixes):
                    violations.append(
                        f"{py_file.relative_to(tools_dir)}:{node.lineno}: {node.module}"
                    )
    assert violations == [], f"Запрещённые импорты в app/tools/: {violations}"
