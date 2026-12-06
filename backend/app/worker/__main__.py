"""Точка входа воркера: `python -m app.worker`."""

from __future__ import annotations

import asyncio
import signal

from app.core.config import get_settings, validate_settings
from app.core.db import dispose_engine
from app.core.logging import configure_logging, get_logger
from app.identity.recipients import ProjectRecipientResolver
from app.observability.tracing import configure_tracing, shutdown_tracing
from app.office.notifications import set_recipient_resolver
from app.worker import handlers as _handlers  # noqa: F401  (регистрация обработчиков)
from app.worker.queue import agent_loop, worker_loop

log = get_logger(__name__)


async def main() -> None:
    settings = get_settings()
    validate_settings(settings)
    configure_logging(settings)
    configure_tracing(settings)
    # Резолвер получателей уведомлений: без него офис не может выбрать участников
    # с правом на действие (D10).
    set_recipient_resolver(ProjectRecipientResolver())

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - не поддерживается на некоторых платформах
            pass

    try:
        # Два цикла в одном процессе: последовательная очередь `default` и пул ходов `agent`.
        await asyncio.gather(
            worker_loop(settings.worker_id, stop),
            agent_loop(settings.worker_id, stop),
        )
    finally:
        shutdown_tracing()
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
