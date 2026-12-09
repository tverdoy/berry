"""Точка входа воркера: `python -m app.worker`."""

from __future__ import annotations

import asyncio
import signal

from app.agent.adapters import close_shared_clients
from app.bootstrap import ensure_bootstrapped
from app.core.config import Settings, get_settings, validate_settings
from app.core.db import dispose_engine
from app.core.logging import configure_logging, get_logger
from app.identity.recipients import ProjectRecipientResolver
from app.observability.tracing import configure_tracing, shutdown_tracing
from app.office.notifications import set_recipient_resolver
from app.tools.sandbox.driver import check_sandbox_daemon
from app.worker import handlers as _handlers  # noqa: F401  (регистрация обработчиков)
from app.worker.metrics_server import serve_metrics
from app.worker.queue import agent_loop, resolve_worker_id, worker_loop, workflow_loop

log = get_logger(__name__)


async def startup(settings: Settings) -> None:
    """Подготовка воркера к работе: проверка демона песочницы (D7)."""

    await check_sandbox_daemon(settings)


async def main() -> None:
    settings = get_settings()
    validate_settings(settings)
    configure_logging(settings)
    configure_tracing(settings)
    set_recipient_resolver(ProjectRecipientResolver())
    ensure_bootstrapped()

    worker_id = resolve_worker_id(settings)
    await startup(settings)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - не поддерживается на некоторых платформах
            pass

    try:
        # Изолированные квоты очередей default, workflow и agent в одном процессе (D11).
        await asyncio.gather(
            worker_loop(worker_id, stop),
            workflow_loop(worker_id, stop),
            agent_loop(worker_id, stop),
            serve_metrics(settings.worker_metrics_host, settings.worker_metrics_port, stop),
        )
    finally:
        await close_shared_clients()
        shutdown_tracing()
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
