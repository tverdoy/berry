"""Полный сценарий в CI: задание проверки апгрейда и адреса фиктивных сервисов.

Три правила проверяет файл:

1. Задание проверки апгрейда требует полный сценарий на базе, обновлённой с
   предыдущего релиза: флаг не зависит от подготовки релиза.
2. Адреса фиктивных сервисов в задании полного сценария указывают туда, откуда к
   ним обращаются: воркер работает внутри сети compose и зовёт сервисы по именам,
   браузер работает на хосте и зовёт их по опубликованным портам.
3. Адрес фиктивного git-хоста для самого воркера задаёт compose: переменная
   задания досталась бы только процессу Playwright, а не сервисам стека.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]
from scripts.upgrade_check import BACKEND_DIR, E2E_RUNNER, _runner_argument

ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
COMPOSE_FILE = ROOT / "deploy" / "compose.yaml"


def _workflow() -> dict[str, Any]:
    """Разобранный workflow CI."""

    data = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _compose_services() -> dict[str, Any]:
    """Сервисы dev-стека compose (base + dev после разделения 10.1)."""

    merged: dict[str, Any] = {}
    for filename in ("compose.base.yaml", "compose.dev.yaml"):
        path = ROOT / "deploy" / filename
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        for name, svc in (data.get("services") or {}).items():
            if name not in merged:
                merged[name] = dict(svc)
            else:
                combined = dict(merged[name])
                if isinstance(combined.get("environment"), dict) and isinstance(
                    svc.get("environment"), dict
                ):
                    combined["environment"] = {**combined["environment"], **svc["environment"]}
                for k, v in svc.items():
                    if k != "environment":
                        combined[k] = v
                merged[name] = combined
    return merged


def _host(url: str) -> str:
    """Хост адреса без порта."""

    return urlsplit(url).hostname or ""


def _port(url: str) -> str:
    """Порт адреса."""

    return str(urlsplit(url).port or "")


def _published_port(services: dict[str, Any], name: str) -> str:
    """Порт сервиса compose, опубликованный на хосте (включая `${VAR:-default}:port`)."""

    for entry in services[name]["ports"]:
        host, _, _container = str(entry).rpartition(":")
        if host.startswith("${") and host.endswith("}"):
            inner = host[2:-1]
            for sep in (":-", "-"):
                if sep in inner:
                    return inner.split(sep, 1)[1]
        return host
    raise AssertionError(f"сервис {name} не опубликован на хосте")


def test_runner_is_called_as_a_script_of_the_backend() -> None:
    """Раннер зовётся как python scripts/e2e_scenario.py из каталога backend."""

    assert _runner_argument(E2E_RUNNER) == Path("scripts/e2e_scenario.py")
    assert (BACKEND_DIR / "scripts" / "e2e_scenario.py").exists()


def test_upgrade_path_job_always_requires_the_full_scenario() -> None:
    """Задание проверки апгрейда требует сценарий на каждой сборке с тегом."""

    steps = _workflow()["jobs"]["upgrade-path"]["steps"]
    command = "\n".join(step.get("run") or "" for step in steps)

    assert "--require-e2e" in command
    # Флаг не должен зависеть от подготовки релиза: иначе сценарий на обновлённой
    # базе не идёт на обычной сборке.
    assert "RELEASE" not in command


def test_upgrade_path_job_prepares_the_sandbox_for_the_scenario() -> None:
    """Песочница кода агента настроена: образ и каталог рабочих копий заданы."""

    env = _workflow()["jobs"]["upgrade-path"]["env"]

    assert env["BERRY_SANDBOX_IMAGE"]
    assert env["BERRY_SANDBOX_ROOT"] == env["BERRY_SANDBOX_HOST_ROOT"]


def test_worker_side_addresses_use_compose_service_names() -> None:
    """Воркер внутри сети compose зовёт фиктивные сервисы по именам."""

    env = _workflow()["jobs"]["e2e-scenario"]["env"]
    services = _compose_services()

    assert _host(env["BERRY_E2E_FAKE_PROVIDER_URL"]) == "fake-provider"
    assert _host(env["BERRY_E2E_FAKE_MCP_URL"]) == "fake-mcp"
    assert "fake-provider" in services
    assert "fake-mcp" in services


def test_browser_side_address_uses_the_published_port() -> None:
    """Браузер на хосте зовёт фиктивный git-хост по опубликованному порту."""

    env = _workflow()["jobs"]["e2e-scenario"]["env"]
    services = _compose_services()

    assert _host(env["BERRY_E2E_FAKE_GIT_HOST_URL"]) == "localhost"
    assert _port(env["BERRY_E2E_FAKE_GIT_HOST_URL"]) == _published_port(services, "fake-git-host")


def test_compose_sets_the_git_host_address_for_the_worker() -> None:
    """Адрес фиктивного git-хоста для воркера задаёт compose, а не задание CI."""

    services = _compose_services()

    for name in ("api", "worker"):
        address = services[name]["environment"]["BERRY_GIT_API_BASE_URL"]
        assert _host(address) == "fake-git-host"


def test_ci_workflow_security_hygiene_and_checks() -> None:
    """CI не выводит секреты, задаёт permissions/timeout и включает проверки v2."""

    raw = CI_WORKFLOW.read_text(encoding="utf-8")
    workflow = _workflow()

    assert workflow.get("permissions") == {"contents": "read"}
    assert "cat .env" not in raw

    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    assert jobs
    for job_name, job in jobs.items():
        timeout = job.get("timeout-minutes")
        assert isinstance(timeout, int), f"job {job_name} должен задавать timeout-minutes"
        assert timeout > 0, f"job {job_name} должен иметь положительный timeout-minutes"
        for step in job.get("steps", []):
            run_cmd = step.get("run") or ""
            if "BERRY_MASTER_KEY=" in run_cmd:
                assert "::add-mask::" in run_cmd, (
                    f"шаг генерации BERRY_MASTER_KEY в {job_name} обязан маскировать ключ"
                )

    backend_runs = "\n".join(s.get("run") or "" for s in jobs["backend-checks"]["steps"])
    assert "mypy app tests scripts" in backend_runs

    frontend_runs = "\n".join(s.get("run") or "" for s in jobs["frontend-checks"]["steps"])
    assert "pnpm check" in frontend_runs

    all_runs = "\n".join(s.get("run") or "" for j in jobs.values() for s in j.get("steps", []))
    assert "openspec validate" in all_runs
    assert "--strict" in all_runs
