"""Unit-тесты статического архитектурного линтера (scripts/ai/check_arch.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[3]
AI_SCRIPTS_DIR = REPO_ROOT / "scripts" / "ai"
SCRIPT_PATH = AI_SCRIPTS_DIR / "check_arch.py"


def _load_check_arch() -> ModuleType:
    if str(AI_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(AI_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location("check_arch", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_arch"] = module
    spec.loader.exec_module(module)
    return module


def test_live_repository_passes_check_arch() -> None:
    """Текущая кодовая база berry проходит статический архитектурный линтер check_arch.py."""
    mod = _load_check_arch()
    assert mod.main(["--repo-root", str(REPO_ROOT)]) == 0


def test_catches_backend_layer_violations_role_bypass_and_runtime_smells(
    tmp_path: Path,
) -> None:
    """Проверяет срабатывание ARCH-BE-001, ARCH-BE-002 и ARCH-BE-003 на нарушающих модулях."""
    mod = _load_check_arch()
    repo = tmp_path / "repo"
    (repo / "backend" / "app" / "core").mkdir(parents=True)
    (repo / "backend" / "app" / "office").mkdir(parents=True)
    (repo / "backend" / "app" / "api" / "routes").mkdir(parents=True)

    (repo / "backend" / "app" / "core" / "bad.py").write_text(
        "from app.office.tasks import list_tasks\n",
        encoding="utf-8",
    )
    (repo / "backend" / "app" / "office" / "bad_api_dep.py").write_text(
        "from datetime import datetime\n"
        "from app.api.routes import tasks\n"
        "now = datetime.utcnow()\n"
        "print(now)\n",
        encoding="utf-8",
    )
    (repo / "backend" / "app" / "api" / "routes" / "new_route.py").write_text(
        "def handler(auth, message):\n"
        "    if message.role == 'assistant':\n"
        "        pass\n"
        "    if auth.role == 'admin':\n"
        "        return True\n",
        encoding="utf-8",
    )

    violations = mod.check_backend_architecture(repo)
    rules = [(v.rule, v.rel_path) for v in violations]
    assert ("ARCH-BE-001", "backend/app/core/bad.py") in rules
    assert ("ARCH-BE-001", "backend/app/office/bad_api_dep.py") in rules
    assert ("ARCH-BE-003", "backend/app/office/bad_api_dep.py") in rules
    assert ("ARCH-BE-002", "backend/app/api/routes/new_route.py") in rules
    # Проверяем, что сравнение message.role (чат-сообщение) не дало дублирующего срабатывания.
    route_violations = [v for v in violations if v.rel_path.endswith("new_route.py")]
    assert len(route_violations) == 1


def test_catches_frontend_cross_surface_imports_and_secret_localstorage(
    tmp_path: Path,
) -> None:
    """Проверяет срабатывание ARCH-FE-001 (поверхности) и ARCH-FE-002 (localStorage)."""
    mod = _load_check_arch()
    repo = tmp_path / "repo"
    board_dir = repo / "frontend" / "src" / "surfaces" / "board"
    task_dir = repo / "frontend" / "src" / "surfaces" / "task"
    board_dir.mkdir(parents=True)
    task_dir.mkdir(parents=True)

    (repo / "frontend" / "src" / "surfaces" / "surface-state.tsx").write_text(
        "export const SurfaceLoading = () => null;\n",
        encoding="utf-8",
    )
    (task_dir / "labels.ts").write_text("export const X = 1;\n", encoding="utf-8")
    (board_dir / "BoardSurface.tsx").write_text(
        "import { SurfaceLoading } from '../surface-state';\n"
        "import { X } from '../task/labels';\n"
        "localStorage.setItem('berry:ui:theme', 'dark');\n"
        "localStorage.setItem('access_token', 'secret');\n",
        encoding="utf-8",
    )

    violations = mod.check_frontend_architecture(repo)
    by_rule = {v.rule: v for v in violations}
    assert "ARCH-FE-001" in by_rule
    assert "task" in by_rule["ARCH-FE-001"].message
    assert "ARCH-FE-002" in by_rule
    assert "access_token" in by_rule["ARCH-FE-002"].message
    assert len(violations) == 2
