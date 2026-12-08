"""Раннер полного сценария: подготовка владельца на базе установки.

На базе предыдущего релиза владелец уже есть, но его пароль неизвестен: раннер
задаёт пароль сценария, иначе браузерный прогон не войдёт в установку.
"""

from __future__ import annotations

import os
import uuid

import asyncpg  # type: ignore[import-untyped]
import pytest
from app.identity.models import Membership, User, Workspace
from app.identity.passwords import verify_password
from scripts.e2e_scenario import ScenarioError, _dsn, ensure_database, prepare_owner
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

SCENARIO_PASSWORD = "owner-password-123"


def _database_url() -> str:
    return os.environ["BERRY_DATABASE_URL"]


def _database_url_for(name: str) -> str:
    """URL базы с заданным именем: сервер и учётные данные тестовой БД."""

    return make_url(_database_url()).set(database=name).render_as_string(hide_password=False)


async def _drop_database(name: str) -> None:
    """Удаляет базу сценария: она создана только для проверки."""

    admin = make_url(_database_url()).set(database="postgres").render_as_string(hide_password=False)
    connection = await asyncpg.connect(_dsn(admin))
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


async def _password_hash(username: str) -> str:
    connection = await asyncpg.connect(_dsn(_database_url()))
    try:
        value = await connection.fetchval(
            "SELECT password_hash FROM users WHERE username = $1",
            username,
        )
    finally:
        await connection.close()
    assert value is not None
    return str(value)


async def test_prepare_owner_reports_empty_installation() -> None:
    """На пустой базе владельца создаёт сценарий: раннер ничего не меняет."""

    assert await prepare_owner(_database_url(), SCENARIO_PASSWORD) is None


async def test_prepare_owner_sets_a_known_password(db_session: AsyncSession) -> None:
    """Владелец workspace получает пароль сценария: браузер входит в установку."""

    username = f"e2e-owner-{uuid.uuid4().hex[:8]}"
    user = User(username=username, password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="E2E", slug=f"e2e-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(Membership(workspace_id=workspace.id, user_id=user.id, role="owner"))
    await db_session.commit()

    prepared = await prepare_owner(_database_url(), SCENARIO_PASSWORD, username=username)

    assert prepared == username
    assert verify_password(await _password_hash(username), SCENARIO_PASSWORD)


async def test_prepare_owner_falls_back_to_the_first_workspace_owner(
    db_session: AsyncSession,
) -> None:
    """Имя владельца может отличаться: берётся первый владелец workspace."""

    username = f"e2e-other-{uuid.uuid4().hex[:8]}"
    user = User(username=username, password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="E2E", slug=f"e2e-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(Membership(workspace_id=workspace.id, user_id=user.id, role="owner"))
    await db_session.commit()

    prepared = await prepare_owner(_database_url(), SCENARIO_PASSWORD, username="owner")

    assert prepared == username
    assert verify_password(await _password_hash(username), SCENARIO_PASSWORD)


async def test_prepare_owner_reports_installation_without_workspace_owner() -> None:
    """Без владельца workspace сценарию негде работать: раннер сообщает об этом."""

    user = User(username=f"e2e-alone-{uuid.uuid4().hex[:8]}", password_hash="hash")
    connection = await asyncpg.connect(_dsn(_database_url()))
    try:
        await connection.execute(
            "INSERT INTO users (id, username, password_hash, is_active) VALUES ($1, $2, $3, true)",
            uuid.uuid4(),
            user.username,
            user.password_hash,
        )
    finally:
        await connection.close()

    with pytest.raises(ScenarioError):
        await prepare_owner(_database_url(), SCENARIO_PASSWORD, username="owner")


async def test_ensure_database_creates_a_missing_database() -> None:
    """База сценария создаётся сама: ручной шаг не нужен."""

    name = f"e2e_scenario_{uuid.uuid4().hex[:8]}"
    url = _database_url_for(name)
    try:
        assert await ensure_database(url) is True
        # База уже есть: повторный вызов ничего не меняет.
        assert await ensure_database(url) is False
    finally:
        await _drop_database(name)
