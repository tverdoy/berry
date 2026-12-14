"""Unit-тесты SessionStart-инжектора сводки (scripts/ai/session_brief.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
AI_SCRIPTS_DIR = REPO_ROOT / "scripts" / "ai"
SCRIPT_PATH = AI_SCRIPTS_DIR / "session_brief.py"


def _load_module(name: str, path: Path) -> ModuleType:
    if str(AI_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(AI_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_session_brief_emits_valid_protojson_under_token_budget(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SessionStart-хук возвращает строго валидный protojson injectSteps и <= 350 токенов."""
    mod = _load_module("session_brief", SCRIPT_PATH)
    budgets_mod = _load_module("budgets_mod", AI_SCRIPTS_DIR / "ai_budgets.py")

    repo = tmp_path / "repo"
    (repo / "memory-bank" / "streams").mkdir(parents=True)
    (repo / "openspec" / "changes" / "demo-change").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (repo / "memory-bank" / "streams" / "_TEMPLATE.md").write_text("# tpl\n", encoding="utf-8")
    (repo / "memory-bank" / "streams" / "demo-change.md").write_text("# stream\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "demo-change" / "tasks.md").write_text(
        "- [x] 1.1 Done\n- [ ] 1.2 Pending\n",
        encoding="utf-8",
    )
    # Имитируем превышение лимита activeContext.md (> 8 КБ).
    (repo / "memory-bank" / "activeContext.md").write_text("x" * 9000, encoding="utf-8")

    stdin_payload = json.dumps({"workspacePaths": [str(repo)], "cwd": str(repo)})
    rc = mod.main(["--hook-agy"], stdin_text=stdin_payload)
    raw_out = capsys.readouterr().out
    parsed = json.loads(raw_out)

    assert rc == 0
    assert set(parsed.keys()) == {"injectSteps"}
    steps = parsed["injectSteps"]
    assert len(steps) == 1
    assert set(steps[0].keys()) == {"systemMessage"}
    msg = steps[0]["systemMessage"]["systemMessage"]
    assert "demo-change (1/2)" in msg
    assert "memory-bank/streams/demo-change.md" in msg
    assert "Превышен бюджет контекста" in msg
    assert budgets_mod.estimate_tokens(msg, len(msg.encode("utf-8"))) <= 350


def test_session_brief_shows_worktree_ports_without_secrets_and_primary_lock(
    tmp_path: Path,
) -> None:
    """В worktree выводятся порты и Compose без секретов, в корне — статус блокировки/worktree."""
    import subprocess

    mod = _load_module("session_brief", SCRIPT_PATH)
    budgets_mod = _load_module("budgets_mod", AI_SCRIPTS_DIR / "ai_budgets.py")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "trunk"], check=True)  # noqa: S603,S607
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "config", "user.email", "test@berry.local"],  # noqa: S607
        check=True,
    )
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "config", "user.name", "Berry Test"],  # noqa: S607
        check=True,
    )
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True)  # noqa: S603,S607
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)  # noqa: S603,S607

    wt_dir = repo / ".worktrees" / "wt-alpha"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "worktree", "add", "-b", "feat/wt-alpha", str(wt_dir), "trunk"],  # noqa: S607
        check=True,
    )
    secret_key = "SUPER_SECRET_HEX_KEY_DO_NOT_SHOW"
    (wt_dir / ".env").write_text(
        "COMPOSE_PROJECT_NAME=berry-wt-alpha\n"
        "BERRY_API_PORT=8010\n"
        "BERRY_FRONTEND_PORT=5183\n"
        "BERRY_POSTGRES_PORT=5443\n"
        f"BERRY_MASTER_KEY={secret_key}\n"
        f"BERRY_DATABASE_URL=postgresql+asyncpg://berry:{secret_key}@localhost:5443/berry_wt_alpha\n",
        encoding="utf-8",
    )

    wt_brief = mod.build_brief_text(wt_dir)
    assert "(linked-worktree)" in wt_brief
    assert "Ports: api=8010 ui=5183 pg=5443 compose=berry-wt-alpha" in wt_brief
    assert secret_key not in wt_brief
    assert budgets_mod.estimate_tokens(wt_brief, len(wt_brief.encode("utf-8"))) <= 350

    # В корне без lock, но с живым worktree -> предупреждение об активных worktree.
    primary_brief = mod.build_brief_text(repo)
    assert "(primary-tree)" in primary_brief
    assert "Активны worktree (1)" in primary_brief
    assert budgets_mod.estimate_tokens(primary_brief, len(primary_brief.encode("utf-8"))) <= 350

    # В корне с lock -> предупреждение о блокировке корня.
    (repo / ".git" / "berry-primary-tree.lock").write_text(
        json.dumps({"owner": "session-main", "reason": "release"}),
        encoding="utf-8",
    )
    locked_brief = mod.build_brief_text(repo)
    assert "Primary-tree lock: owner=session-main (release)" in locked_brief
    assert budgets_mod.estimate_tokens(locked_brief, len(locked_brief.encode("utf-8"))) <= 350
