"""Integration-тесты health и readiness: доступность БД и версия миграций."""

from __future__ import annotations

import pytest
from app.core.config import get_settings
from app.core.db import dispose_engine
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory


async def test_liveness_and_readiness_are_ok(client_factory: ClientFactory) -> None:
    client = await client_factory()

    live = await client.get("/health/live")
    ready = await client.get("/health/ready")

    assert live.status_code == 200
    assert live.json() == {"status": "ok"}
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"database": "ok", "migrations": "ok"}


async def test_readiness_fails_when_database_is_unavailable(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await dispose_engine()
    monkeypatch.setenv(
        "BERRY_DATABASE_URL", "postgresql+asyncpg://berry:berry@127.0.0.1:59999/berry"
    )
    get_settings.cache_clear()
    try:
        client = await client_factory()

        live = await client.get("/health/live")
        ready = await client.get("/health/ready")

        assert live.status_code == 200
        assert ready.status_code == 503
        assert ready.json()["status"] == "not_ready"
        assert ready.json()["checks"]["database"].startswith("unavailable")
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        await dispose_engine()


async def test_readiness_fails_when_schema_is_outdated(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    head = (await db_session.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    await db_session.execute(text("UPDATE alembic_version SET version_num = '0001_foundation'"))
    await db_session.commit()
    try:
        ready = await client.get("/health/ready")

        assert ready.status_code == 503
        assert ready.json()["checks"]["migrations"].startswith("outdated")
    finally:
        await db_session.execute(
            text("UPDATE alembic_version SET version_num = :head"), {"head": head}
        )
        await db_session.commit()
