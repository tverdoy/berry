"""CLI-точка входа Berry Egress Proxy: `python -m app.tools.egress_proxy_main`.

Читает настройки из переменных окружения:
- `BERRY_EGRESS_PROXY_BIND_HOST` (по умолчанию `0.0.0.0`);
- `BERRY_EGRESS_PROXY_PORT` (по умолчанию `3128`);
- `BERRY_EGRESS_PROXY_ALLOWED_DOMAINS` (домены через запятую; пусто — любой публичный домен);
- `BERRY_EGRESS_PROXY_ALLOW_PORTS` (порты через запятую; по умолчанию `80,443`).
"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Mapping

from app.core.logging import configure_logging, get_logger
from app.tools.egress_proxy import BerryEgressProxy, EgressPolicy

log = get_logger(__name__)

DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_PORT = 3128
DEFAULT_ALLOW_PORTS: tuple[int, ...] = (80, 443)


def parse_allowed_domains(raw: str | None) -> tuple[str, ...]:
    """Разбирает список разрешённых доменов из comma-separated переменной окружения."""

    if not raw:
        return ()
    domains: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            domains.append(cleaned)
    return tuple(domains)


def parse_allow_ports(raw: str | None) -> tuple[int, ...]:
    """Разбирает список разрешённых портов из comma-separated переменной окружения."""

    if raw is None or not raw.strip():
        return DEFAULT_ALLOW_PORTS
    ports: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if not cleaned.isascii() or not cleaned.isdigit():
            raise ValueError(f"Некорректный номер порта в BERRY_EGRESS_PROXY_ALLOW_PORTS: {part!r}")
        port = int(cleaned)
        if port < 1 or port > 65535:
            raise ValueError(f"Порт вне диапазона 1..65535: {port}")
        if port not in seen:
            seen.add(port)
            ports.append(port)
    if not ports:
        return DEFAULT_ALLOW_PORTS
    return tuple(ports)


def load_config_from_env(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, int, EgressPolicy]:
    """Загружает адрес привязки и политику egress-прокси из переменных окружения."""

    env = os.environ if environ is None else environ
    bind_host = env.get("BERRY_EGRESS_PROXY_BIND_HOST", DEFAULT_BIND_HOST).strip()
    if not bind_host:
        bind_host = DEFAULT_BIND_HOST

    raw_port = env.get("BERRY_EGRESS_PROXY_PORT", str(DEFAULT_PORT)).strip()
    if not raw_port:
        port = DEFAULT_PORT
    else:
        if not raw_port.isascii() or not raw_port.isdigit():
            raise ValueError(f"Некорректный порт BERRY_EGRESS_PROXY_PORT: {raw_port!r}")
        port = int(raw_port)
        if port < 0 or port > 65535:
            raise ValueError(f"Порт BERRY_EGRESS_PROXY_PORT вне диапазона 0..65535: {port}")

    allowed_domains = parse_allowed_domains(env.get("BERRY_EGRESS_PROXY_ALLOWED_DOMAINS"))
    allow_ports = parse_allow_ports(env.get("BERRY_EGRESS_PROXY_ALLOW_PORTS"))
    policy = EgressPolicy(
        allowed_domains=allowed_domains,
        allow_ports=allow_ports,
    )
    return bind_host, port, policy


async def run_proxy(
    stop: asyncio.Event | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Запускает `BerryEgressProxy` и держит сервер до получения `SIGTERM`/`SIGINT`."""

    bind_host, port, policy = load_config_from_env(environ)
    stop_event = stop if stop is not None else asyncio.Event()
    registered_signals: list[signal.Signals] = []

    if stop is None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
                registered_signals.append(sig)
            except NotImplementedError:  # pragma: no cover - платформы без signal handlers
                pass

    proxy = BerryEgressProxy(host=bind_host, port=port, policy=policy)
    try:
        async with proxy:
            log.info(
                "egress.cli_ready",
                host=proxy.address[0] if proxy.address else bind_host,
                port=proxy.address[1] if proxy.address else port,
                allowed_domains_count=len(policy.allowed_domains),
                allow_ports=list(policy.allow_ports),
            )
            await stop_event.wait()
    finally:
        if registered_signals:
            loop = asyncio.get_running_loop()
            for sig in registered_signals:
                loop.remove_signal_handler(sig)


async def main() -> None:
    """Настраивает структурное логирование и запускает egress-прокси."""

    configure_logging()
    await run_proxy()


if __name__ == "__main__":
    asyncio.run(main())
