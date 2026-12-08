"""Раннер полного сценария: окружение стека и команда браузерного прогона.

Раннер — единая точка входа полного сценария «задача от CEO до приёмки»: его зовёт
проверка пути обновления. Тесты проверяют, что раннер собирает окружение стека
правильно, запускает нужную браузерную спеку и не печатает секреты.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from scripts.e2e_scenario import (
    FRONTEND_DIR,
    OWNER_PASSWORD,
    SCENARIO_SPEC,
    ScenarioError,
    _dsn,
    _pnpm_argv,
    main,
    run_scenario,
    scenario_environment,
    service_environment,
)


def test_dsn_drops_the_sqlalchemy_driver_prefix() -> None:
    """DSN для asyncpg: префикс драйвера SQLAlchemy убирается."""

    assert (
        _dsn("postgresql+asyncpg://berry:berry@localhost:5432/berry")
        == "postgresql://berry:berry@localhost:5432/berry"
    )
    assert _dsn("postgresql://berry@localhost/berry") == "postgresql://berry@localhost/berry"


def test_service_environment_points_the_stack_at_the_fake_services() -> None:
    """Окружение сервисов: фиктивный git-хост, локальные репозитории и мастер-ключ."""

    env = service_environment(
        database_url="postgresql+asyncpg://berry:berry@localhost:5432/berry",
        git_host_port=8502,
        sandbox_root=Path("/var/lib/berry/sandbox"),
    )

    assert env["BERRY_DATABASE_URL"] == "postgresql+asyncpg://berry:berry@localhost:5432/berry"
    assert env["BERRY_GIT_API_BASE_URL"] == "http://127.0.0.1:8502"
    assert env["BERRY_GIT_ALLOW_LOCAL_REPOS"] == "true"
    assert env["BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS"] == "true"
    assert env["BERRY_MASTER_KEY"]
    assert env["BERRY_SANDBOX_ROOT"] == str(Path("/var/lib/berry/sandbox"))
    assert env["BERRY_SANDBOX_HOST_ROOT"] == env["BERRY_SANDBOX_ROOT"]


def test_scenario_environment_addresses_the_raised_stack() -> None:
    """Окружение прогона: адреса сервисов и учётная запись владельца."""

    env = scenario_environment(
        base_env={"BERRY_ENVIRONMENT": "test"},
        api_port=8500,
        provider_port=8501,
        git_host_port=8502,
        mcp_port=8503,
        base_url="http://localhost:5173",
        frontend_port=5173,
        owner_username="previous-release-owner",
        owner_password="owner-password-123",
        sandbox_root=Path("/var/lib/berry/sandbox"),
    )

    assert env["BERRY_API_URL"] == "http://127.0.0.1:8500"
    assert env["BERRY_E2E_FAKE_PROVIDER_URL"] == "http://127.0.0.1:8501/v1"
    assert env["BERRY_E2E_FAKE_GIT_HOST_URL"] == "http://127.0.0.1:8502"
    assert env["BERRY_E2E_FAKE_MCP_URL"] == "http://127.0.0.1:8503/mcp"
    assert env["BERRY_E2E_OWNER_USERNAME"] == "previous-release-owner"
    assert env["BERRY_E2E_OWNER_PASSWORD"] == "owner-password-123"
    # Каталог песочниц общий у воркера и теста: репозиторий создаётся там же.
    assert env["BERRY_SANDBOX_ROOT"] == str(Path("/var/lib/berry/sandbox"))


def test_scenario_environment_passes_the_frontend_port() -> None:
    """Порт фронтенда раннер задаёт Vite: адрес фронтенда и порт не расходятся."""

    env = scenario_environment(
        base_env={"BERRY_ENVIRONMENT": "test"},
        api_port=8500,
        provider_port=8501,
        git_host_port=8502,
        mcp_port=8503,
        base_url="http://localhost:5199",
        frontend_port=5199,
        owner_username="owner",
        owner_password="owner-password-123",
        sandbox_root=Path("/var/lib/berry/sandbox"),
    )

    assert env["BERRY_E2E_BASE_URL"] == "http://localhost:5199"
    assert env["BERRY_E2E_FRONTEND_PORT"] == "5199"


def test_pnpm_command_uses_the_shim_through_cmd_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """На Windows shim pnpm запускается через cmd.exe."""

    monkeypatch.setattr("scripts.e2e_scenario.shutil.which", lambda name: r"C:\pnpm\pnpm.cmd")

    command = _pnpm_argv(["exec", "playwright", "test"])

    assert command[:2] == ["cmd", "/c"]
    assert command[2].endswith("pnpm.cmd")
    assert command[3:] == ["exec", "playwright", "test"]


def test_pnpm_command_reports_missing_package_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без pnpm прогон невозможен: раннер сообщает об этом понятным текстом."""

    monkeypatch.setattr("scripts.e2e_scenario.shutil.which", lambda name: None)

    with pytest.raises(ScenarioError):
        _pnpm_argv(["exec", "playwright", "test"])


def test_scenario_spec_is_shipped_with_the_frontend() -> None:
    """Браузерный сценарий полного офиса лежит в каталоге e2e фронтенда."""

    spec = FRONTEND_DIR / SCENARIO_SPEC

    assert spec.exists()
    assert SCENARIO_SPEC == "e2e/office-scenario.spec.ts"


def test_run_scenario_writes_the_report_to_the_log(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Вывод прогона попадает в журнал, а не в отчёт: тексты задач не утекают."""

    monkeypatch.setattr("scripts.e2e_scenario.LOG_DIR", tmp_path)
    monkeypatch.setattr("scripts.e2e_scenario._pnpm_argv", lambda arguments: ["pnpm", *arguments])

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        kwargs["stdout"].write("текст задачи из прогона\n".encode())
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr("scripts.e2e_scenario.subprocess.run", fake_run)

    code = run_scenario({"BERRY_E2E_BASE_URL": "http://localhost:5173"})

    assert code == 7
    assert "текст задачи из прогона" in (tmp_path / "scenario.log").read_text(encoding="utf-8")


def test_report_has_no_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Отчёт раннера не содержит пароля владельца и его имени."""

    async def fake_ensure_database(database_url: str) -> bool:
        return False

    async def fake_prepare_owner(database_url: str, password: str) -> str:
        return "office-owner-secret"

    monkeypatch.setattr("scripts.e2e_scenario.ensure_database", fake_ensure_database)
    monkeypatch.setattr("scripts.e2e_scenario.ensure_migrations", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "scripts.e2e_scenario.ensure_frontend_dependencies", lambda *args, **kwargs: None
    )
    monkeypatch.setattr("scripts.e2e_scenario.ensure_browser", lambda *args, **kwargs: None)
    monkeypatch.setattr("scripts.e2e_scenario.prepare_owner", fake_prepare_owner)
    monkeypatch.setattr("scripts.e2e_scenario.build_services", lambda **kwargs: [])
    monkeypatch.setattr("scripts.e2e_scenario.run_scenario", lambda env: 0)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "e2e_scenario.py",
            "--database-url",
            "postgresql://berry:berry@localhost:5432/berry",
            "--sandbox-root",
            str(tmp_path),
        ],
    )

    code = main()
    report = capsys.readouterr().out

    assert code == 0
    assert OWNER_PASSWORD not in report
    assert "office-owner-secret" not in report
