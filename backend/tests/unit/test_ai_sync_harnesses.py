"""Unit-тесты безопасной синхронизации харнесов (scripts/sync_harnesses.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_harnesses.py"


def _load_sync_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_harnesses", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hook_modes_enforce_project_only_and_preserve_global_home(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Хуки --hook-agy и --hook-minimax не создают и не меняют глобальные симлинки в $HOME."""
    mod = _load_sync_module()
    repo = tmp_path / "repo"
    home = tmp_path / "home"

    (repo / ".agents" / "skills" / "office-backend").mkdir(parents=True)
    (repo / ".minimax").mkdir(parents=True)
    # Имитируем существующие глобальные каталоги пользователя в $HOME.
    (home / ".gemini" / "config" / "skills").mkdir(parents=True)
    user_skill = home / ".gemini" / "config" / "skills" / "personal-skill"
    user_skill.mkdir()

    rc = mod.main(["--hook-agy", "--repo-root", str(repo)], home=home)
    out = capsys.readouterr().out.strip()

    assert rc == 0
    assert out == "{}"
    assert (repo / ".minimax" / "skills").is_symlink()
    # Глобальный каталог скилов пользователя не превратился в симлинк и не был тронут.
    assert not (home / ".gemini" / "config" / "skills").is_symlink()
    assert user_skill.is_dir()
    assert not (home / ".agents").exists()


def test_readonly_agents_get_readonly_tools_without_write_or_edit() -> None:
    """Субагенты office-reviewer и office-security получают строго read-only набор тулзов."""
    mod = _load_sync_module()

    for readonly_name in ("office-reviewer", "office-security"):
        fm = mod.default_agy_frontmatter(readonly_name, "Read-only auditor")
        assert "write_file" not in fm
        assert "edit_file" not in fm
        assert "read_file" in fm
        assert "run_command" in fm

    writer_fm = mod.default_agy_frontmatter("office-backend", "Backend engineer")
    assert "write_file" in writer_fm
    assert "edit_file" in writer_fm


def test_check_mode_detects_drift_without_writing_and_noop_when_synced(
    tmp_path: Path,
) -> None:
    """Режим --check возвращает 1 без записи на диск при дрейфе и 0 после синхронизации."""
    mod = _load_sync_module()
    repo = tmp_path / "repo"
    home = tmp_path / "home"

    (repo / ".agents" / "skills").mkdir(parents=True)
    (repo / ".agents" / "agents").mkdir(parents=True)
    (repo / ".minimax").mkdir(parents=True)
    (home / ".minimax" / "agents").mkdir(parents=True)

    agy_agent = repo / ".agents" / "agents" / "office-security.md"
    agy_agent.write_text(
        mod.render_markdown(
            mod.default_agy_frontmatter("office-security", "Security auditor"),
            "# Office Security\n\nAudit instructions.",
        ),
        encoding="utf-8",
    )

    # Создаём заведомо битый проектный симлинк для проверки обнаружения дрейфа в --check.
    (repo / ".minimax" / "skills").symlink_to(repo)

    # В режиме --check ничего не перезаписывается, возвращается код 1.
    rc_check_before = mod.main(
        ["--project-only", "--check", "--quiet", "--repo-root", str(repo)],
        home=home,
    )
    assert rc_check_before == 1
    assert (repo / ".minimax" / "skills").resolve() == repo.resolve()
    assert not (home / ".minimax" / "agents" / "office-security" / "agent.md").exists()

    # Синхронизация создаёт проектный симлинк и профиль проектного агента.
    rc_sync = mod.main(
        ["--project-only", "--quiet", "--repo-root", str(repo)],
        home=home,
    )
    assert rc_sync == 0
    mm_agent = home / ".minimax" / "agents" / "office-security" / "agent.md"
    assert mm_agent.is_file()
    mtime_before = mm_agent.stat().st_mtime_ns

    # Повторный запуск — быстрый no-op без перезаписи файлов.
    changes = mod.run_sync(repo, project_only=True, check_only=False, home=home)
    assert changes == []
    assert mm_agent.stat().st_mtime_ns == mtime_before

    rc_check_after = mod.main(
        ["--project-only", "--check", "--quiet", "--repo-root", str(repo)],
        home=home,
    )
    assert rc_check_after == 0
