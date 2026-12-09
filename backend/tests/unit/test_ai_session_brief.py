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
