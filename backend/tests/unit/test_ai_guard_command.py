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


def _init_repo_with_optional_worktree(
    tmp_path: Path, *, with_worktree: bool
) -> tuple[Path, Path | None]:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "trunk"], check=True)  # noqa: S603,S607
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "config", "user.email", "test@berry.local"],  # noqa: S607
        check=True,
    )
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "config", "user.name", "Berry Test"],  # noqa: S607
        check=True,
    )
    (repo / "README.md").write_text("# berry\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)  # noqa: S603,S607
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)  # noqa: S603,S607

    wt_dir: Path | None = None
    if with_worktree:
        wt_dir = repo / ".worktrees" / "feature-a"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "git",
            "-C",
            str(repo),
            "worktree",
            "add",
            "-b",
            "feat/feature-a",
            str(wt_dir),
            "trunk",
        ]
        subprocess.run(cmd, check=True)  # noqa: S603
    return repo, wt_dir


def test_primary_tree_guard_allows_solo_mode_and_warns_or_blocks_parallel(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Одиночный режим -> allow; при worktree -> ask; при lock -> deny; в worktree -> allow."""
    mod = _load_guard_module()

    # 1. Одиночный режим без worktree и без блокировки -> allow.
    solo_repo, _ = _init_repo_with_optional_worktree(tmp_path / "solo", with_worktree=False)
    assert (
        mod.evaluate_tool_call(
            "edit_file",
            {"Path": str(solo_repo / "README.md")},
            repo_root=solo_repo,
            env={},
        ).decision
        == "allow"
    )

    # 2. Есть дочерний worktree без lock -> правка корня даёт ask, правка внутри worktree -> allow.
    par_repo, wt_dir = _init_repo_with_optional_worktree(tmp_path / "par", with_worktree=True)
    assert wt_dir is not None
    assert (
        mod.evaluate_tool_call(
            "edit_file",
            {"Path": str(par_repo / "README.md")},
            repo_root=par_repo,
            env={},
        ).decision
        == "ask"
    )
    assert (
        mod.evaluate_tool_call(
            "edit_file",
            {"Path": str(wt_dir / "README.md")},
            repo_root=par_repo,
            env={},
        ).decision
        == "allow"
    )
    assert (
        mod.evaluate_tool_call(
            "read_file",
            {"Path": str(par_repo / "README.md")},
            repo_root=par_repo,
            env={},
        ).decision
        == "allow"
    )
    # Строгий режим и override.
    assert (
        mod.evaluate_tool_call(
            "write_file",
            {"Path": str(par_repo / "README.md")},
            repo_root=par_repo,
            env={"BERRY_PRIMARY_TREE_GUARD": "strict"},
        ).decision
        == "deny"
    )
    assert (
        mod.evaluate_tool_call(
            "write_file",
            {"Path": str(par_repo / "README.md")},
            repo_root=par_repo,
            env={"BERRY_ALLOW_PRIMARY_TREE_EDIT": "1"},
        ).decision
        == "allow"
    )

    # Мутирующий git в корне -> ask, в worktree через cd -> allow, git status -> allow.
    assert (
        mod.evaluate_shell_command(
            "git commit -m 'test'", repo_root=par_repo, cwd=par_repo, env={}
        ).decision
        == "ask"
    )
    assert (
        mod.evaluate_shell_command(
            f"cd {wt_dir} && git commit -m 'test'", repo_root=par_repo, cwd=par_repo, env={}
        ).decision
        == "allow"
    )
    assert (
        mod.evaluate_shell_command(
            "git status --short", repo_root=par_repo, cwd=par_repo, env={}
        ).decision
        == "allow"
    )

    # 3. Установлена блокировка корня -> чужая правка и git commit получают deny, владелец -> allow.
    lock_file = par_repo / ".git" / "berry-primary-tree.lock"
    lock_file.write_text(
        json.dumps({"owner": "session-main", "reason": "PR review"}),
        encoding="utf-8",
    )
    locked_verdict = mod.evaluate_tool_call(
        "edit_file",
        {"Path": str(par_repo / "README.md")},
        repo_root=par_repo,
        env={},
    )
    assert locked_verdict.decision == "deny"
    assert "session-main" in locked_verdict.reason

    assert (
        mod.evaluate_tool_call(
            "edit_file",
            {"Path": str(par_repo / "README.md")},
            repo_root=par_repo,
            env={"BERRY_PRIMARY_LOCK_OWNER": "session-main"},
        ).decision
        == "allow"
    )
    assert (
        mod.evaluate_tool_call(
            "edit_file",
            {"Path": str(wt_dir / "README.md")},
            repo_root=par_repo,
            env={},
        ).decision
        == "allow"
    )

    # Проверяем CLI-контракт Antigravity и MiniMax для заблокированного корня.
    agy_lock_payload = json.dumps(
        {
            "workspacePaths": [str(par_repo)],
            "cwd": str(par_repo),
            "toolCall": {
                "id": "toolu_lock",
                "name": "write_file",
                "args": {"Path": str(par_repo / "README.md")},
            },
        }
    )
    capsys.readouterr()
    assert mod.main(["--hook-agy"], stdin_text=agy_lock_payload) == 0
    agy_out = json.loads(capsys.readouterr().out)
    assert agy_out["decision"] == "deny"

    mm_lock_payload = json.dumps(
        {
            "cwd": str(par_repo),
            "tool_name": "edit",
            "tool_input": {"path": str(par_repo / "README.md")},
        }
    )
    assert (
        mod.main(["--hook-minimax", "--repo-root", str(par_repo)], stdin_text=mm_lock_payload) == 2
    )
    assert "session-main" in capsys.readouterr().err


def test_guard_blocks_symlinks_nested_agents_md_git_make_and_lock_bypasses(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Закрывает обходы через симлинки, вложенный AGENTS.md, git/make-флаги, subshell и unlock."""
    mod = _load_guard_module()
    repo, wt_dir = _init_repo_with_optional_worktree(tmp_path / "sec", with_worktree=True)
    assert wt_dir is not None

    # Создаём .env, симлинк на него, симлинк на корень, симлинк-побег из worktree
    # и вложенный backend/AGENTS.md.
    (repo / ".env").write_text("BERRY_MASTER_KEY=secret\n", encoding="utf-8")
    env_link = repo / "public.txt"
    env_link.symlink_to(repo / ".env")
    sym_repo = tmp_path / "sym_repo"
    sym_repo.symlink_to(repo)
    wt_escape = wt_dir / "escape.md"
    wt_escape.symlink_to(repo / "README.md")
    (repo / "backend").mkdir()
    (repo / "backend" / "AGENTS.md").write_text("# Backend\n", encoding="utf-8")

    # Блокируем корневое дерево от имени session-main.
    (repo / ".git" / "berry-primary-tree.lock").write_text(
        json.dumps({"owner": "session-main", "reason": "audit"}),
        encoding="utf-8",
    )

    # 1. Симлинк на .env блокируется.
    assert (
        mod.evaluate_tool_call(
            "read_file", {"Path": str(env_link)}, repo_root=repo, cwd=repo, env={}
        ).decision
        == "deny"
    )
    assert (
        mod.evaluate_shell_command("cat public.txt", repo_root=repo, cwd=repo, env={}).decision
        == "deny"
    )

    # 2. Симлинк на корень и симлинк-побег из worktree блокируются.
    assert (
        mod.evaluate_tool_call(
            "edit_file", {"Path": str(sym_repo / "README.md")}, repo_root=sym_repo, env={}
        ).decision
        == "deny"
    )
    assert (
        mod.evaluate_tool_call(
            "write_to_file", {"Path": str(wt_escape)}, repo_root=repo, env={}
        ).decision
        == "deny"
    )

    # 3. Вложенный backend/AGENTS.md не приводит к fail-open через _resolve_hook_context.
    nested_payload = json.dumps(
        {
            "cwd": str(repo / "backend"),
            "toolCall": {
                "id": "toolu_nested",
                "name": "edit_file",
                "args": {"Path": str(repo / "README.md")},
            },
        }
    )
    capsys.readouterr()
    assert mod.main(["--hook-agy"], stdin_text=nested_payload) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "deny"

    # 4. Обходы git, subshell, cd --, make -C, shell-запись и снятие чужого lock блокируются.
    for blocked_cmd in (
        "(git push --force origin trunk)",
        "git --namespace ns push --force origin trunk",
        "git -c alias.ci=commit ci -m evil",
        f"git --git-dir={repo / '.git'} --work-tree={repo} commit -m evil",
        f"GIT_DIR={repo / '.git'} GIT_WORK_TREE={repo} git commit -m evil",
        f"git -C{repo} rm README.md",
        f"cd -- {repo} && git commit -m evil",
        f"(cd {repo} && git commit -m evil)",
        f"make -C {repo} e2e-reset",
        f"make --directory={repo} up",
        "make worktree-unlock",
        "make worktree-lock FORCE=1 OWNER=attacker",
        f"python3 {repo / 'scripts' / 'ai' / 'worktree.py'} unlock",
        f"python3 {repo / 'scripts' / 'ai' / 'worktree.py'} lock --force --owner attacker",
        f"python3 {repo / 'scripts' / 'ai' / 'worktree.py'} list > {repo / 'README.md'}",
        f"python3 {repo / 'scripts' / 'ai' / 'worktree.py'} list > {repo / '.env'}",
        f"cd /tmp > {repo / 'README.md'}",
        f"echo pwn>{repo / 'README.md'}",
        f"rm -f {repo / '.git' / 'berry-primary-tree.lock'}",
        f"echo hi > {repo / 'README.md'}",
        f"sed -i 's/a/b/' {repo / 'README.md'}",
    ):
        verdict = mod.evaluate_shell_command(blocked_cmd, repo_root=repo, cwd=wt_dir, env={})
        assert verdict.decision == "deny", f"Ожидался deny для: {blocked_cmd} (получено: {verdict})"

    # 5. python3 -c с подстрокой worktree.py не попадает в allowlist worktree.py.
    assert (
        mod._match_worktree_cli_subcommand(
            ["python3", "-c", "import os", "scripts/ai/worktree.py"], wt_dir, None
        )
        is None
    )
    assert (
        mod.evaluate_shell_command(
            "python3 -c 'print(1)' scripts/ai/worktree.py && git push origin trunk",
            repo_root=repo,
            cwd=wt_dir,
            env={},
        ).decision
        == "deny"
    )

    # 6. Легитимная команда `make -C <wt> up` из корня разрешена (цель — дочерний worktree).
    assert (
        mod.evaluate_shell_command(
            f"make -C {wt_dir} up", repo_root=repo, cwd=repo, env={}
        ).decision
        == "allow"
    )
