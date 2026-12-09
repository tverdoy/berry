"""Unit-тесты менеджера изолированных git worktree (scripts/ai/worktree.py)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ai" / "worktree.py"


def _load_worktree_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("worktree_mgr", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["worktree_mgr"] = module
    spec.loader.exec_module(module)
    return module


def test_slug_normalization_and_isolated_dotenv_generation(tmp_path: Path) -> None:
    """Проверяет нормализацию slug и подстановку персональных баз berry_wt_* и портов в .env."""
    mod = _load_worktree_module()

    kebab, snake = mod.normalize_slug("feat/Auth_Hardening 2026!")
    assert kebab == "auth-hardening-2026"
    assert snake == "auth_hardening_2026"

    spec = mod.build_worktree_spec(tmp_path, "auth-hardening")
    assert spec.branch == "feat/auth-hardening"
    assert spec.main_db == "berry_wt_auth_hardening"
    assert spec.eval_db == "berry_eval_wt_auth_hardening"

    base_env = (
        "BERRY_ENVIRONMENT=development\n"
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry\n"
        "BERRY_MASTER_KEY=00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff\n"
    )
    rendered = mod.render_isolated_dotenv(base_env, spec, port_offset=15)
    assert (
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry_wt_auth_hardening"
        in rendered
    )
    assert (
        "EVAL_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry_eval_wt_auth_hardening"
        in rendered
    )
    assert "BERRY_API_PORT=8015" in rendered
    assert "BERRY_FRONTEND_PORT=5188" in rendered


def test_full_git_worktree_lifecycle_without_db(tmp_path: Path) -> None:
    """Проверяет полный цикл new -> list -> rm на временном git-репозитории с веткой trunk."""
    mod = _load_worktree_module()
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

    (repo / "memory-bank" / "streams").mkdir(parents=True)
    (repo / "memory-bank" / "streams" / "_TEMPLATE.md").write_text(
        "# Stream: <slug>\nDB: berry_wt_<snake_slug>\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text(
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:berry@localhost:5433/berry\n"
        "BERRY_MASTER_KEY=00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# berry\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md", "memory-bank"], check=True)  # noqa: S603,S607
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)  # noqa: S603,S607

    assert mod.main(["--repo-root", str(repo), "new", "auth-hardening", "--no-db"]) == 0
    wt_dir = repo / ".worktrees" / "auth-hardening"
    assert wt_dir.is_dir()
    assert "berry_wt_auth_hardening" in (wt_dir / ".env").read_text(encoding="utf-8")
    assert (repo / "memory-bank" / "streams" / "auth-hardening.md").is_file()

    assert mod.main(["--repo-root", str(repo), "list"]) == 0
    assert mod.main(["--repo-root", str(repo), "rm", "auth-hardening", "--no-db", "--force"]) == 0
    assert not wt_dir.exists()
    assert not (repo / "memory-bank" / "streams" / "auth-hardening.md").exists()
