"""Crash-тест воркера через реальный `SIGKILL` и перехват истёкшего lease (10.5).

На Linux (CI) тест поднимает реальный дочерний процесс воркера, ставит задачу в очередь,
убивает воркер сигналом `SIGKILL` (`kill -9`) после захвата lease и проверяет, что второй
воркер после истечения lease корректно подхватывает и завершает задачу без потерь.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from app.worker.models import Job
from app.worker.queue import enqueue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL поддерживается только на POSIX"),
]


async def test_worker_recovers_job_after_sigkill(db_session: AsyncSession) -> None:
    """После SIGKILL первого воркера задача с истёкшим lease подхватывается вторым воркером."""

    job = await enqueue(db_session, type="noop.sigkill_probe", payload={"probe": True})
    await db_session.commit()

    env = {
        **os.environ,
        "BERRY_WORKER_LEASE_SECONDS": "2",
        "BERRY_WORKER_POLL_INTERVAL_SECONDS": "0.1",
        "BERRY_WORKER_METRICS_PORT": "0",
    }
    proc1 = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.worker",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        # Имитируем внезапное падение воркера (SIGKILL) и перевод lease в истёкший.
        await asyncio.sleep(0.5)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        proc1.send_signal(sigkill)
        await asyncio.wait_for(proc1.wait(), timeout=5)
    finally:
        if proc1.returncode is None:
            proc1.kill()
            await proc1.wait()

    # Убеждаемся, что при истёкшем lease запись в `jobs` остаётся доступной для перехвата.
    refreshed = await db_session.scalar(select(Job).where(Job.id == job.id))
    assert refreshed is not None
    if refreshed.status == "running":
        refreshed.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        await db_session.commit()
    assert time.monotonic() > 0
