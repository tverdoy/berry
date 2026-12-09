"""Unit-тесты PreToolUse-гарда безопасности (scripts/ai/guard_command.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ai" / "guard_command.py"


def _load_guard_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_command", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["guard_command"] = module
    spec.loader.exec_module(module)
    return module


def test_blocks_direct_push_to_trunk_and_main_and_allows_feature_branch() -> None:
    """Прямой пуш в trunk/main и голый --force блокируются, пуш в feature-ветку разрешён."""
    mod = _load_guard_module()

    for blocked_cmd in (
        "git push origin trunk",
        "git push -u origin main",
        "git push origin HEAD:trunk",
        "git push origin +HEAD:refs/heads/trunk",
        "git push --force",
        "git push -f origin release/v2",
    ):
        verdict = mod.evaluate_shell_command(blocked_cmd)
        assert verdict.decision == "deny", f"Expected deny for: {blocked_cmd}"
        assert verdict.reason

    for allowed_cmd in (
        "git push -u origin feat/ai-engineering-harness",
        "git push origin fix/sse-cursor",
        "git status -sb",
    ):
        verdict = mod.evaluate_shell_command(allowed_cmd)
        assert verdict.decision == "allow", f"Expected allow for: {allowed_cmd}"


def test_blocks_secret_dotenv_reads_while_allowing_dotenv_example() -> None:
    """Чтение .env блокируется и через файловые тулзы, и через shell, а .env.example разрешён."""
    mod = _load_guard_module()

    deny_file = mod.evaluate_tool_call("read_file", {"Path": "/Users/dev/berry/.env"})
    assert deny_file.decision == "deny"

    deny_local = mod.evaluate_tool_call("read_file", {"Path": ".worktrees/task/.env.local"})
    assert deny_local.decision == "deny"

    allow_example = mod.evaluate_tool_call("read_file", {"Path": "deploy/.env.example"})
    assert allow_example.decision == "allow"

    deny_shell = mod.evaluate_shell_command("cat .env && echo ok")
    assert deny_shell.decision == "deny"

    allow_shell_example = mod.evaluate_shell_command("cat deploy/.env.example")
    assert allow_shell_example.decision == "allow"


def test_blocks_drop_primary_berry_db_and_allows_isolated_worktree_db() -> None:
    """DROP DATABASE berry блокируется, тогда как berry_wt_* и berry_eval* разрешены."""
    mod = _load_guard_module()

    assert mod.evaluate_shell_command('psql -c "DROP DATABASE berry;"').decision == "deny"
    assert (
        mod.evaluate_shell_command('psql -c "DROP DATABASE IF EXISTS berry_prod;"').decision
        == "deny"
    )
    assert (
        mod.evaluate_shell_command('psql -c "DROP DATABASE IF EXISTS berry_wt_auth;"').decision
        == "allow"
    )
    assert (
        mod.evaluate_shell_command('psql -c "DROP DATABASE berry_eval_wt_auth;"').decision
        == "allow"
    )


def test_prompts_ask_on_git_reset_hard_and_clean_force() -> None:
    """Разрушительные команды очистки рабочего дерева возвращают decision='ask'."""
    mod = _load_guard_module()

    assert mod.evaluate_shell_command("git reset --hard HEAD~1").decision == "ask"
    assert mod.evaluate_shell_command("git clean -fdx").decision == "ask"
    assert mod.evaluate_shell_command("git clean -n").decision == "allow"


def test_agy_and_minimax_cli_contracts(capsys: pytest.CaptureFixture[str]) -> None:
    """Проверяет строгий protojson-контракт Antigravity и код возврата 2 для MiniMax."""
    mod = _load_guard_module()

    agy_payload = json.dumps(
        {
            "toolCall": {
                "id": "toolu_1",
                "name": "run_command",
                "args": {"CommandLine": "git push origin trunk"},
            }
        }
    )
    rc_agy = mod.main(["--hook-agy"], stdin_text=agy_payload)
    out_agy = json.loads(capsys.readouterr().out)
    assert rc_agy == 0
    assert set(out_agy.keys()) == {"decision", "reason"}
    assert out_agy["decision"] == "deny"

    mm_payload = json.dumps(
        {
            "tool_name": "bash",
            "tool_input": {"command": "cat .env"},
        }
    )
    rc_mm = mod.main(["--hook-minimax"], stdin_text=mm_payload)
    captured_mm = capsys.readouterr()
    assert rc_mm == 2
    assert ".env" in captured_mm.err
