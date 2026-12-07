"""Нагрузочные профили журнала и офиса (задача 9.2).

Профиль журнала публикует события и читает их диапазоном, профиль офиса проводит
параллельные задачи через шаг роли с фиктивным провайдером, включая ожидание
ответа человека и запрос приёмки. Прогоны в тестах короткие: проверяется
работоспособность профилей, а не пороги (пороги проверяет unit-тест).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from app.core.config import get_settings
from scripts.load_test import run_journal_profile, run_office_profile


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фиктивный провайдер на loopback: разрешение имени остаётся локальным."""

    async def fake_resolve(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)


@pytest.fixture
def private_provider_urls() -> Iterator[None]:
    """Фиктивный провайдер работает на loopback: приватные адреса нужно разрешить."""

    previous = os.environ.get("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS")
    os.environ["BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS"] = "true"
    get_settings.cache_clear()
    yield
    if previous is None:
        os.environ.pop("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS", None)
    else:
        os.environ["BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS"] = previous
    get_settings.cache_clear()


async def test_journal_profile_publishes_reads_and_cleans_up() -> None:
    report = await run_journal_profile(
        publishers=2,
        readers=1,
        warmup_seconds=0.5,
        duration_seconds=1.0,
    )

    assert report.published > 0
    assert report.warmup_published > 0
    assert report.read_samples > 0
    assert report.events_in_workspace == report.published + report.warmup_published
    assert report.cleaned_up == report.events_in_workspace


async def test_office_profile_completes_tasks(private_provider_urls: None) -> None:
    report = await run_office_profile(slots=2, warmup_seconds=0.0, duration_seconds=8.0)

    assert report.tasks > 0
    assert report.errors == 0
    assert report.questions_answered + report.approvals_decided == report.tasks
    assert report.queue_pickup_max_seconds >= report.queue_pickup_p95_seconds
    assert report.task_p95_seconds > 0
