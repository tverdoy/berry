"""Профили развёртывания песочницы без корневого сокета Docker (D5, D6, D7).

Compose разбирается текстом: в проекте нет зависимости от YAML-парсера, а проверке
достаточно знать, какие сервисы монтируют сокет Docker и какой режим песочницы задан.
"""

from __future__ import annotations

from pathlib import Path

COMPOSE_FILE = Path(__file__).resolve().parents[3] / "deploy" / "compose.yaml"

WORKER_SERVICES = ("worker", "worker-rootless", "worker-remote", "worker-proxy")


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
    return _services(COMPOSE_FILE.read_text(encoding="utf-8"))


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
    """Профиль proxy: ограниченный прокси вместо демона (D4)."""

    worker = _compose()["worker-proxy"]

    assert "/var/run/docker.sock" not in _mounts(worker)
    assert "BERRY_SANDBOX_DOCKER_MODE: proxy" in worker
    assert "BERRY_SANDBOX_DOCKER_HOST" in worker
    assert 'profiles: ["proxy"]' in worker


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
