"""Unit-тесты валидатора ИИ-контура (scripts/ai/check_harness.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[3]
AI_SCRIPTS_DIR = REPO_ROOT / "scripts" / "ai"
SCRIPT_PATH = AI_SCRIPTS_DIR / "check_harness.py"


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


def _load_check_harness() -> ModuleType:
    return _load_module("check_harness", SCRIPT_PATH)


def _scaffold_valid_harness(repo: Path) -> None:
    mod = _load_check_harness()
    budgets_mod = _load_module("budgets_mod", AI_SCRIPTS_DIR / "ai_budgets.py")

    for b in budgets_mod.STATIC_BUDGETS:
        p = repo / b.rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Valid compact file\n", encoding="utf-8")

    agents_dir = repo / ".agents" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    for name in mod.REQUIRED_AGENTS:
        tools = (
            "  - read_file\n  - run_command\n"
            if name in mod.READONLY_AGENTS
            else "  - read_file\n  - write_file\n  - edit_file\n  - run_command\n"
        )
        (agents_dir / f"{name}.md").write_text(
            f'---\nname: {name}\ndescription: "Role {name}"\nsubagent: true\ntools:\n{tools}---\n\n'
            "# Role\nWork off `trunk`.\n",
            encoding="utf-8",
        )

    skills_dir = repo / ".agents" / "skills"
    for sname in mod.REQUIRED_OFFICE_SKILLS:
        sdir = skills_dir / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f'---\nname: {sname}\ndescription: "Skill {sname}"\n---\n\n# {sname}\n',
            encoding="utf-8",
        )

    hook_body = {
        "h": {
            "SessionStart": [
                {"command": "python3 ../scripts/sync_harnesses.py --hook-agy --project-only"},
                {"command": "python3 ../scripts/ai/session_brief.py --hook-agy"},
            ],
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [{"command": "python3 ../scripts/ai/guard_command.py --hook-agy"}],
                }
            ],
        }
    }
    (repo / ".agents").mkdir(parents=True, exist_ok=True)
    (repo / ".minimax").mkdir(parents=True, exist_ok=True)
    (repo / ".agents" / "hooks.json").write_text(json.dumps(hook_body), encoding="utf-8")
    (repo / ".minimax" / "hooks.json").write_text(json.dumps(hook_body), encoding="utf-8")


def test_live_repository_passes_check_harness() -> None:
    """Текущий репозиторий berry проходит полную валидацию check_harness.py без ошибок."""
    mod = _load_check_harness()
    assert mod.main(["--repo-root", str(REPO_ROOT)]) == 0


def test_detects_budget_overflow_broken_links_home_paths_and_writable_reviewer(
    tmp_path: Path,
) -> None:
    """Ловит превышение бюджета, битый путь, /Users/..., ветку main и write_file у ревьюера."""
    mod = _load_check_harness()
    repo = tmp_path / "repo"
    _scaffold_valid_harness(repo)

    assert mod.main(["--repo-root", str(repo), "--skip-sync-check"]) == 0

    # 1. Превышаем лимит activeContext.md и добавляем битый путь и /Users/...
    (repo / "memory-bank" / "activeContext.md").write_text(
        "# Over\nSee `backend/nonexistent_file.py` in /Users/alice/berry\n" + ("line\n" * 130),
        encoding="utf-8",
    )
    # 2. Даём write_file read-only субагенту и пишем branch off main.
    (repo / ".agents" / "agents" / "office-security.md").write_text(
        '---\nname: office-security\ndescription: "Sec"\nsubagent: true\n'
        "tools:\n  - read_file\n  - write_file\n---\nWork in a branch off main.\n",
        encoding="utf-8",
    )

    results = mod.run_all_checks(repo, check_sync=False)
    assert any("memory-bank/activeContext.md" in e for e in results["budgets"])
    assert any("backend/nonexistent_file.py" in e for e in results["links_and_patterns"])
    assert any("/Users/alice/" in e for e in results["links_and_patterns"])
    assert any("main" in e for e in results["links_and_patterns"])
    assert any("write_file" in e for e in results["agents_and_skills"])
