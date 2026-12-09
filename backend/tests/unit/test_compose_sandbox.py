"""Профили развёртывания песочницы без корневого сокета Docker (D5, D6, D7).

Compose разбирается текстом: в проекте нет зависимости от YAML-парсера, а проверке
достаточно знать, какие сервисы монтируют сокет Docker и какой режим песочницы задан.
"""

from __future__ import annotations

from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parents[3] / "deploy"
COMPOSE_FILES = (
    DEPLOY_DIR / "compose.base.yaml",
    DEPLOY_DIR / "compose.dev.yaml",
    DEPLOY_DIR / "compose.prod.yaml",
)

WORKER_SERVICES = ("worker", "worker-rootless", "worker-remote")


def _services(text: str) -> dict[str, str]:
    """Текст сервисов compose: имя сервиса и его блок."""

    services: dict[str, str] = {}
    current: str | None = None
    block: list[str] = []
    in_services = False
    for line in text.splitlines():
        if not in_services:
            in_services = line.startswith("services:")
            continue
        if line and not line.startswith(" "):
            break
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            if current is not None:
                services[current] = "\n".join(block)
            current = line.strip()[:-1]
            block = []
            continue
        if current is not None:
            block.append(line)
    if current is not None:
        services[current] = "\n".join(block)
    return services


def _compose() -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in COMPOSE_FILES:
        for name, block in _services(path.read_text(encoding="utf-8")).items():
            merged[name] = (merged.get(name, "") + "\n" + block).strip()
    return merged


def _mounts(block: str) -> str:
    """Монтирования сервиса: строки списка volumes без комментариев."""

    mounts: list[str] = []
    in_volumes = False
    for line in block.splitlines():
        stripped = line.strip()
        if stripped == "volumes:":
            in_volumes = True
            continue
        if not in_volumes:
            continue
        if not line.startswith("      "):
            in_volumes = False
            continue
        if stripped.startswith("- "):
            mounts.append(stripped[2:])
    return "\n".join(mounts)


def test_default_worker_uses_root_socket_and_local_mode() -> None:
    """Штатный воркер работает через корневой сокет хоста (D5)."""

    worker = _compose()["worker"]

    assert "/var/run/docker.sock" in worker
    assert "BERRY_SANDBOX_DOCKER_MODE: ${BERRY_SANDBOX_DOCKER_MODE:-local_rootful}" in worker


def test_rootless_profile_has_no_root_socket() -> None:
    """Профиль rootless обходится без корневого сокета хоста (D5)."""

    worker = _compose()["worker-rootless"]

    assert "/var/run/docker.sock" not in _mounts(worker)
    assert "BERRY_SANDBOX_DOCKER_MODE: rootless" in worker
    assert "run/user" in _mounts(worker)
    assert 'profiles: ["rootless"]' in worker


def test_remote_profile_has_no_docker_socket_at_all() -> None:
    """Профиль remote: у хоста приложения нет сокета Docker (D6)."""

    worker = _compose()["worker-remote"]

    assert "docker.sock" not in worker
    assert "BERRY_SANDBOX_DOCKER_MODE: remote" in worker
    assert "BERRY_SANDBOX_DOCKER_HOST" in worker
    assert "BERRY_SANDBOX_DOCKER_CERT_PATH" in worker
    assert 'profiles: ["remote"]' in worker


def test_proxy_profile_is_development_only() -> None:
    """Профиль proxy не присутствует в production-конфигурации (10.1)."""

    prod_services = _services((DEPLOY_DIR / "compose.prod.yaml").read_text(encoding="utf-8"))
    assert "worker-proxy" not in prod_services


def test_only_default_worker_mounts_the_root_socket() -> None:
    """Корневой сокет хоста монтируется только штатному воркеру."""

    services = _compose()
    workers = {name: services[name] for name in WORKER_SERVICES}

    for name, block in workers.items():
        if name == "worker":
            assert "/var/run/docker.sock" in _mounts(block)
        else:
            assert "/var/run/docker.sock" not in _mounts(block)


def test_every_worker_service_sets_the_sandbox_mode() -> None:
    """Режим песочницы задан в каждом профиле воркера."""

    services = _compose()

    for name in WORKER_SERVICES:
        assert "BERRY_SANDBOX_DOCKER_MODE" in services[name], name
