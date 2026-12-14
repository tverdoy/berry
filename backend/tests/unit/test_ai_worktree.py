"""Unit-тесты менеджера изолированных git worktree (scripts/ai/worktree.py)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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


def _init_temp_repo(tmp_path: Path) -> Path:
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
    (repo / ".gitignore").write_text(".env\n.worktrees/\n", encoding="utf-8")
    (repo / ".env").write_text(
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:berry@localhost:5433/berry\n"
        "BERRY_MASTER_KEY=00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# berry\n", encoding="utf-8")
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "add", "README.md", ".gitignore", "memory-bank"],  # noqa: S607
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)  # noqa: S603,S607
    return repo


def test_slug_normalization_and_isolated_dotenv_generation(tmp_path: Path) -> None:
    """Проверяет нормализацию slug, полный набор портов, Compose и режимы БД shared/isolated."""
    mod = _load_worktree_module()

    kebab, snake = mod.normalize_slug("feat/Auth_Hardening 2026!")
    assert kebab == "auth-hardening-2026"
    assert snake == "auth_hardening_2026"

    spec = mod.build_worktree_spec(tmp_path, "auth-hardening")
    assert spec.branch == "feat/auth-hardening"
    assert spec.main_db == "berry_wt_auth_hardening"
    assert spec.eval_db == "berry_eval_wt_auth_hardening"
    assert spec.compose_project == "berry-wt-auth-hardening"
    assert spec.stream_file == (
        tmp_path / ".worktrees" / "auth-hardening" / "memory-bank" / "streams" / "auth-hardening.md"
    )

    base_env = (
        "BERRY_ENVIRONMENT=development\n"
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry\n"
        "BERRY_MASTER_KEY=00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff\n"
    )
    rendered_shared = mod.render_isolated_dotenv(base_env, spec, port_offset=15, db_mode="shared")
    assert "COMPOSE_PROJECT_NAME=berry-wt-auth-hardening" in rendered_shared
    assert "POSTGRES_DB=berry_wt_auth_hardening" in rendered_shared
    assert (
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry_wt_auth_hardening"
        in rendered_shared
    )
    assert (
        "EVAL_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry_eval_wt_auth_hardening"
        in rendered_shared
    )
    assert "BERRY_POSTGRES_PORT=5448" in rendered_shared
    assert "BERRY_API_PORT=8015" in rendered_shared
    assert "BERRY_FAKE_PROVIDER_PORT=8016" in rendered_shared
    assert "BERRY_FAKE_GIT_HOST_PORT=8017" in rendered_shared
    assert "BERRY_FAKE_MCP_PORT=8018" in rendered_shared
    assert "BERRY_FRONTEND_PORT=5188" in rendered_shared
    assert "BERRY_FRONTEND_PREVIEW_PORT=4188" in rendered_shared
    assert "BERRY_WORKER_METRICS_PORT=9015" in rendered_shared
    assert "BERRY_API_URL=http://localhost:8015" in rendered_shared
    assert "BERRY_E2E_BASE_URL=http://localhost:5188" in rendered_shared
    assert "BERRY_E2E_FRONTEND_PORT=5188" in rendered_shared
    assert 'BERRY_CORS_ORIGINS=["http://localhost:5188"]' in rendered_shared
    assert (
        "BERRY_SANDBOX_EGRESS_NETWORK=berry-wt-auth-hardening_berry-egress-net" in rendered_shared
    )

    rendered_isolated = mod.render_isolated_dotenv(
        base_env, spec, port_offset=20, db_mode="isolated"
    )
    assert (
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5453/berry_wt_auth_hardening"
        in rendered_isolated
    )
    assert (
        "EVAL_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5453/berry_eval_wt_auth_hardening"
        in rendered_isolated
    )


def test_auto_port_offset_skips_reserved_and_busy_ports(tmp_path: Path) -> None:
    """Автоподбор портов пропускает смещения, занятые в других .env или на 127.0.0.1."""
    mod = _load_worktree_module()
    repo = _init_temp_repo(tmp_path)

    # Имитируем worktree на offset=10 (API 8010) и занятый порт 5193 (offset=20).
    wt1 = repo / ".worktrees" / "existing"
    wt1.mkdir(parents=True)
    (wt1 / ".env").write_text(
        "BERRY_API_PORT=8010\nBERRY_MASTER_KEY=super-secret-value\n",
        encoding="utf-8",
    )

    reserved = mod.collect_reserved_ports(repo)
    assert 8010 in reserved

    busy_ports = {5193}
    chosen = mod.find_free_port_offset(
        repo,
        reserved_ports=reserved,
        port_probe=lambda port: port not in busy_ports,
    )
    assert chosen == 30


def test_full_git_worktree_lifecycle_keeps_root_clean_and_isolates_ports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Цикл new -> list -> rm не загрязняет корень и назначает разные порты двум worktree."""
    mod = _load_worktree_module()
    repo = _init_temp_repo(tmp_path)

    assert (
        mod.main(["--repo-root", str(repo), "new", "task-alpha", "--no-db", "--no-bootstrap"]) == 0
    )
    assert (
        mod.main(["--repo-root", str(repo), "new", "task-beta", "--no-db", "--no-bootstrap"]) == 0
    )

    wt_alpha = repo / ".worktrees" / "task-alpha"
    wt_beta = repo / ".worktrees" / "task-beta"
    assert wt_alpha.is_dir()
    assert wt_beta.is_dir()

    # Stream-файлы созданы только внутри worktree, корневое дерево осталось идеально чистым.
    assert (wt_alpha / "memory-bank" / "streams" / "task-alpha.md").is_file()
    assert (wt_beta / "memory-bank" / "streams" / "task-beta.md").is_file()
    assert not (repo / "memory-bank" / "streams" / "task-alpha.md").exists()
    assert not (repo / "memory-bank" / "streams" / "task-beta.md").exists()

    root_status = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "status", "--porcelain"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert root_status == ""

    capsys.readouterr()
    assert mod.main(["--repo-root", str(repo), "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    by_branch = {item["branch"]: item for item in listed}
    assert by_branch["feat/task-alpha"]["compose_project"] == "berry-wt-task-alpha"
    assert by_branch["feat/task-beta"]["compose_project"] == "berry-wt-task-beta"
    assert by_branch["feat/task-alpha"]["api_port"] != by_branch["feat/task-beta"]["api_port"]
    assert (
        by_branch["feat/task-alpha"]["frontend_port"]
        != by_branch["feat/task-beta"]["frontend_port"]
    )
    assert (
        by_branch["feat/task-alpha"]["postgres_port"]
        != by_branch["feat/task-beta"]["postgres_port"]
    )

    assert (
        mod.main(
            [
                "--repo-root",
                str(repo),
                "rm",
                "task-alpha",
                "--no-db",
                "--no-compose",
                "--force",
            ]
        )
        == 0
    )
    assert not wt_alpha.exists()
    assert wt_beta.exists()


def test_compose_teardown_blocks_non_worktree_project_and_runs_for_worktree(
    tmp_path: Path,
) -> None:
    """Остановка Compose разрешена строго для префикса berry-wt-* и отклоняет проект berry."""
    mod = _load_worktree_module()
    spec = mod.build_worktree_spec(tmp_path, "demo")
    (tmp_path / "deploy").mkdir(parents=True)
    (tmp_path / "deploy" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (spec.worktree_dir / "deploy").mkdir(parents=True)
    (spec.worktree_dir / "deploy" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (spec.worktree_dir / ".env").write_text(
        "COMPOSE_PROJECT_NAME=berry-wt-demo\n",
        encoding="utf-8",
    )

    recorded: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert mod._teardown_worktree_compose(
        tmp_path,
        spec,
        which_fn=lambda name: "/usr/bin/docker" if name == "docker" else None,
        run_fn=fake_run,
    )
    assert len(recorded) == 1
    assert str(tmp_path / "deploy" / "compose.yaml") in recorded[0]
    assert "-p" in recorded[0]
    assert "berry-wt-demo" in recorded[0]
    assert "down" in recorded[0]

    # Подменённый COMPOSE_PROJECT_NAME=berry или чужой berry-wt-other обязаны вызывать отказ.
    (spec.worktree_dir / ".env").write_text("COMPOSE_PROJECT_NAME=berry\n", encoding="utf-8")
    with pytest.raises(ValueError, match="berry"):
        mod._teardown_worktree_compose(
            tmp_path,
            spec,
            which_fn=lambda _name: "/usr/bin/docker",
            run_fn=fake_run,
        )

    (spec.worktree_dir / ".env").write_text(
        "COMPOSE_PROJECT_NAME=berry-wt-other\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="berry-wt-other"):
        mod._teardown_worktree_compose(
            tmp_path,
            spec,
            which_fn=lambda _name: "/usr/bin/docker",
            run_fn=fake_run,
        )


def test_bootstrap_dependencies_prefers_offline_and_falls_back(tmp_path: Path) -> None:
    """Бутстрап пробует offline-установку из кэша и откатывается на online fallback."""
    mod = _load_worktree_module()
    wt = tmp_path / "wt"
    (wt / "backend").mkdir(parents=True)
    (wt / "frontend").mkdir(parents=True)
    (wt / "backend" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (wt / "frontend" / "package.json").write_text("{}\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        # Для uv первый (offline) падает -> проверяем fallback; для pnpm offline сразу успешен.
        if "--offline" in cmd and cmd[0].endswith("uv"):
            return subprocess.CompletedProcess(cmd, 1, "", "cache miss")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    status = mod.bootstrap_dependencies(
        wt,
        which_fn=lambda name: f"/usr/bin/{name}",
        run_fn=fake_run,
    )
    assert status == {"backend": "ok", "frontend": "ok"}
    assert calls == [
        ["/usr/bin/uv", "sync", "--frozen", "--offline"],
        ["/usr/bin/uv", "sync", "--frozen"],
        ["/usr/bin/pnpm", "install", "--frozen-lockfile", "--offline"],
    ]

    # При отсутствии бинарников без strict-режима возвращает skipped, со strict — ошибку.
    skipped = mod.bootstrap_dependencies(wt, which_fn=lambda _name: None, run_fn=fake_run)
    assert "skipped" in skipped["backend"]
    assert "skipped" in skipped["frontend"]
    with pytest.raises(RuntimeError):
        mod.bootstrap_dependencies(wt, strict=True, which_fn=lambda _name: None, run_fn=fake_run)


def test_primary_tree_lock_unlock_and_safe_env_get(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Блокировка корня хранится в .git/ вне git status, а env-get отклоняет секреты."""
    mod = _load_worktree_module()
    repo = _init_temp_repo(tmp_path)

    assert (
        mod.main(
            [
                "--repo-root",
                str(repo),
                "lock",
                "--owner",
                "session-a",
                "--reason",
                "liquid-gl review",
            ]
        )
        == 0
    )
    lock_data = mod.read_primary_lock(repo)
    assert lock_data is not None
    assert lock_data["owner"] == "session-a"
    assert lock_data["reason"] == "liquid-gl review"

    # Файл lock лежит в .git/ и не появляется в git status.
    status_out = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "status", "--porcelain"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert status_out == ""

    # Другой владелец и вызов без --owner не могут снять/перезаписать чужой lock без --force.
    assert mod.main(["--repo-root", str(repo), "lock", "--owner", "session-b"]) == 1
    assert mod.main(["--repo-root", str(repo), "unlock", "--owner", "session-b"]) == 1
    monkeypatch.setenv("USER", "someone-else")
    monkeypatch.delenv("BERRY_PRIMARY_LOCK_OWNER", raising=False)
    assert mod.main(["--repo-root", str(repo), "unlock"]) == 1
    assert mod.read_primary_lock(repo) is not None
    assert mod.main(["--repo-root", str(repo), "unlock", "--owner", "session-a"]) == 0
    assert mod.read_primary_lock(repo) is None

    # env-get отдаёт только белый список несекретных параметров и уважает shell env.
    (repo / ".env").write_text(
        "COMPOSE_PROJECT_NAME=berry-wt-demo\n"
        "BERRY_API_PORT=8020\n"
        "EVAL_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5433/berry_eval_wt_demo\n"
        "BERRY_MASTER_KEY=secret-hex\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    assert mod.main(["--repo-root", str(repo), "env-get", "COMPOSE_PROJECT_NAME"]) == 0
    assert capsys.readouterr().out.strip() == "berry-wt-demo"

    assert mod.main(["--repo-root", str(repo), "env-get", "EVAL_DB"]) == 0
    assert capsys.readouterr().out.strip() == "berry_eval_wt_demo"

    monkeypatch.setenv("BERRY_API_PORT", "8099")
    assert mod.main(["--repo-root", str(repo), "env-get", "BERRY_API_PORT"]) == 0
    assert capsys.readouterr().out.strip() == "8099"

    # Секретные ключи, Unicode-цифры и shell-инъекции отклоняются с кодом 2.
    assert mod.main(["--repo-root", str(repo), "env-get", "BERRY_MASTER_KEY"]) == 2
    assert mod.main(["--repo-root", str(repo), "env-get", "BERRY_DATABASE_URL"]) == 2
    assert mod.validate_safe_env_value("BERRY_API_PORT", "²") is None
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "$(cat .env)")
    assert mod.main(["--repo-root", str(repo), "env-get", "COMPOSE_PROJECT_NAME"]) == 2
    monkeypatch.delenv("COMPOSE_PROJECT_NAME")

    # Пароль с `/` в URL не утекает в имя БД при разборе.
    (repo / ".env").write_text(
        "BERRY_DATABASE_URL=postgresql+asyncpg://berry:my/secret@localhost:5433/berry_wt_x\n"
        "EVAL_DATABASE_URL=postgresql+asyncpg://berry:my/secret@localhost:5433/berry_eval_wt_x\n",
        encoding="utf-8",
    )
    meta = mod.read_safe_env_metadata(repo / ".env")
    assert "_database_name" not in meta
    assert "EVAL_DB" not in meta


def test_run_eval_ensure_eval_db_and_ref_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет узкий run-eval, ensure-eval-db (shared/isolated) и валидацию git ref."""
    import argparse

    mod = _load_worktree_module()
    repo = _init_temp_repo(tmp_path)
    (repo / "deploy").mkdir(parents=True)
    (repo / "deploy" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

    # Некорректные ref-имена с ведущим `-` отклоняются.
    with pytest.raises(ValueError, match="Некорректное имя"):
        mod.build_worktree_spec(repo, "demo", branch="--upload-pack=evil")
    with pytest.raises(ValueError, match="Некорректное имя"):
        mod.validate_git_ref_name("-trunk", label="base")

    # Явный --port-offset 0 и --db-mode isolated работают через CLI, .env имеет права 0o600.
    assert (
        mod.main(
            [
                "--repo-root",
                str(repo),
                "new",
                "iso-test",
                "--no-db",
                "--no-bootstrap",
                "--port-offset",
                "20",
                "--db-mode",
                "isolated",
            ]
        )
        == 0
    )
    wt_dir = repo / ".worktrees" / "iso-test"
    env_file = wt_dir / ".env"
    assert (env_file.stat().st_mode & 0o777) == 0o600
    env_text = env_file.read_text(encoding="utf-8")
    assert "localhost:5453/berry_wt_iso_test" in env_text
    assert "BERRY_E2E_FAKE_GIT_HOST_URL=http://localhost:8022" in env_text

    # ensure-eval-db в isolated-режиме ходит в Compose-проект worktree (-p berry-wt-iso-test).
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "ps" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "postgres\n", "")
        if "-tAc" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "1\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.delenv("EVAL_DATABASE_URL", raising=False)
    rc_ensure = mod.cmd_ensure_eval_db(wt_dir, argparse.Namespace(), run_fn=fake_run)
    assert rc_ensure == 0
    assert any("-p" in c and "berry-wt-iso-test" in c for c in calls)

    # run-eval запускает строго evals.runner и отклоняет небезопасную БД (не berry_eval*).
    run_calls: list[list[str]] = []

    def fake_eval_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    rc_eval = mod.cmd_run_eval(
        wt_dir,
        argparse.Namespace(provider="fake", case="stream_matches_message"),
        run_fn=fake_eval_run,
    )
    assert rc_eval == 0
    assert run_calls == [
        [
            "uv",
            "run",
            "python",
            "-m",
            "evals.runner",
            "--provider",
            "fake",
            "--case",
            "stream_matches_message",
        ]
    ]

    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+asyncpg://berry:berry@localhost:5433/berry")
    assert mod.cmd_ensure_eval_db(wt_dir, argparse.Namespace(), run_fn=fake_run) == 2
    assert (
        mod.cmd_run_eval(
            wt_dir, argparse.Namespace(provider="fake", case=None), run_fn=fake_eval_run
        )
        == 2
    )


def test_makefile_uses_worktree_compose_project_and_db_without_leaking_secrets(
    tmp_path: Path,
) -> None:
    """Makefile подхватывает COMPOSE_PROJECT_NAME и POSTGRES_DB из .env без утечки секретов."""
    sandbox = tmp_path / "wt"
    (sandbox / "scripts" / "ai").mkdir(parents=True)
    (sandbox / "Makefile").write_text(
        (REPO_ROOT / "Makefile").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (sandbox / "scripts" / "ai" / "worktree.py").write_text(
        SCRIPT_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    secret_val = "TOPSECRET_DO_NOT_ECHO_12345"
    (sandbox / ".env").write_text(
        "COMPOSE_PROJECT_NAME=berry-wt-iso\n"
        "POSTGRES_USER=berry\n"
        "POSTGRES_DB=berry_wt_iso\n"
        f"BERRY_MASTER_KEY={secret_val}\n"
        f"EVAL_DATABASE_URL=postgresql+asyncpg://berry:{secret_val}@localhost:5443/berry_eval_wt_iso\n",
        encoding="utf-8",
    )

    for target, expected in (
        ("up", ["-p 'berry-wt-iso'", "--env-file"]),
        ("e2e-reset", ["-p 'berry-wt-iso'", "-d 'berry_wt_iso'"]),
        ("eval", ["ensure-eval-db", "run-eval"]),
    ):
        proc = subprocess.run(  # noqa: S603
            ["make", "-n", target],  # noqa: S607
            cwd=str(sandbox),
            capture_output=True,
            text=True,
            check=True,
        )
        for token in expected:
            assert token in proc.stdout, f"{target}: ожидался {token!r} в {proc.stdout!r}"
        assert secret_val not in proc.stdout
        assert secret_val not in proc.stderr
