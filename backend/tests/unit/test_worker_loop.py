"""Цикл воркера: периодические задачи планируются независимо от занятости очереди."""

from __future__ import annotations

import asyncio

import pytest
from app.agent.stream import CLEANUP_STREAM_JOB
from app.worker import queue


async def test_periodic_jobs_are_scheduled_when_queue_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Занятая очередь не отменяет проекцию и удержание: задачи ставятся на каждой итерации."""

    scheduled: list[int] = []

    async def fake_process_next(worker_id: str) -> bool:
        await asyncio.sleep(0.01)
        return True

    async def fake_ensure_periodic_jobs(session: object) -> None:
        scheduled.append(1)

    monkeypatch.setattr(queue, "process_next", fake_process_next)
    monkeypatch.setattr(queue, "ensure_periodic_jobs", fake_ensure_periodic_jobs)

    stop = asyncio.Event()
    task = asyncio.create_task(queue.worker_loop("worker-1", stop))
    await asyncio.sleep(0.2)
    stop.set()
    await task

    assert scheduled


def test_stream_cleanup_is_periodic() -> None:
    """Очистка событий потока ставится воркером по расписанию, а не вручную."""

    assert CLEANUP_STREAM_JOB in queue.PERIODIC_JOBS
