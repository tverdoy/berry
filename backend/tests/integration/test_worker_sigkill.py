"""Crash-тест воркера через реальный `SIGKILL` и перехват истёкшего lease (10.5).

На Linux (CI) тест поднимает реальный дочерний процесс воркера (`proc1`), моделирует
захваченную задачу `noop` с lease этого воркера, убивает `proc1` сигналом `SIGKILL` (`kill -9`),
переводит lease в истёкший и поднимает второй реальный процесс воркера (`proc2`), проверяя,
что второй воркер подхватывает и успешно завершает задачу (`status == 'done'`).
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from app.worker.models import STATUS_DONE, STATUS_RUNNING, Job
from app.worker.queue import enqueue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL поддерживается только на POSIX"),
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_worker_recovers_job_after_sigkill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """После SIGKILL первого воркера второй воркер подхватывает и завершает задачу."""

    # Создаём задачу `noop`, удерживаемую lease первого воркера, и стартуем реальный `proc1`.
    worker1_id = f"sigkill-worker-1-{os.getpid()}"
    worker2_id = f"sigkill-worker-2-{os.getpid()}"
    async with session_factory() as session:
        job = await enqueue(session, type="noop", payload={"sigkill_probe": True})
        job.status = STATUS_RUNNING
        job.attempts = 1
        job.lease_owner = worker1_id
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
        await session.commit()
        job_id = job.id

    env1 = {
        **os.environ,
        "BERRY_WORKER_ID": worker1_id,
        "BERRY_WORKER_LEASE_SECONDS": "5",
        "BERRY_WORKER_POLL_INTERVAL_SECONDS": "0.1",
        "BERRY_WORKER_METRICS_PORT": str(_free_port()),
    }
    proc1 = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.worker",
        env=env1,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        # Убеждаемся, что воркер успешно стартовал, затем убиваем его реальным SIGKILL.
        await asyncio.sleep(0.8)
        assert proc1.returncode is None, "Первый воркер упал до SIGKILL"
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        proc1.send_signal(sigkill)
        await asyncio.wait_for(proc1.wait(), timeout=5)
    finally:
        if proc1.returncode is None:
            proc1.kill()
            await proc1.wait()

    # Имитируем истечение lease убитого воркера и запускаем второй реальный воркер `proc2`.
    async with session_factory() as session:
        row = await session.scalar(select(Job).where(Job.id == job_id))
        assert row is not None
        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        await session.commit()

    env2 = {
        **os.environ,
        "BERRY_WORKER_ID": worker2_id,
        "BERRY_WORKER_LEASE_SECONDS": "5",
        "BERRY_WORKER_POLL_INTERVAL_SECONDS": "0.1",
        "BERRY_WORKER_METRICS_PORT": str(_free_port()),
    }
    proc2 = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.worker",
        env=env2,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 15.0
        final_status: str | None = None
        final_attempts = 0
        while time.monotonic() < deadline:
            async with session_factory() as session:
                row = await session.scalar(select(Job).where(Job.id == job_id))
                if row is not None:
                    final_status = row.status
                    final_attempts = row.attempts
                    if final_status == STATUS_DONE:
                        break
            await asyncio.sleep(0.2)
        assert final_status == STATUS_DONE, (
            f"Второй воркер не завершил задачу после SIGKILL первого (status={final_status})"
        )
        assert final_attempts >= 2
    finally:
        if proc2.returncode is None:
            proc2.terminate()
            try:
                await asyncio.wait_for(proc2.wait(), timeout=5)
            except TimeoutError:
                proc2.kill()
                await proc2.wait()
