"""Фикстуры БД и HTTP-уровня для integration-тестов."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import socket
import subprocess
import uuid
import warnings
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

from sqlalchemy.engine import make_url

from tests.conftest import ISOLATED_TEST_DATABASE, TEST_DATABASE_URL

BACKEND_DIR = Path(__file__).resolve().parents[2]

# Настройки БД устанавливаются ДО импорта app.* и до первого вызова get_settings().
os.environ["BERRY_DATABASE_URL"] = TEST_DATABASE_URL
# Локальные интеграционные live_server тесты не должны маршрутизироваться через прокси хоста.
for _proxy_var in (
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
):
    os.environ.pop(_proxy_var, None)

import app.agent  # noqa: E402 - регистрация типов событий agent runtime и провайдеров
import app.identity  # noqa: E402
import app.office  # noqa: E402 - регистрация типов событий офиса и таблиц Phase 4
import app.workflow  # noqa: E402, F401 - регистрация типов событий движка и таблиц Phase 5
import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
import sqlalchemy.ext.asyncio as sa_asyncio  # noqa: E402
import uvicorn  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.db import dispose_engine  # noqa: E402
from app.identity.models import Project, User, Workspace  # noqa: E402
from app.main import create_app  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from tests.helpers import ClientFactory  # noqa: E402

get_settings.cache_clear()


def _admin_database_url() -> str:
    """Служебная БД `postgres` того же сервера: создание и удаление БД прогона."""

    return (
        make_url(TEST_DATABASE_URL).set(database="postgres").render_as_string(hide_password=False)
    )


TRUNCATE_TABLES = (
    "events, event_idempotency, projection_checkpoints, projection_snapshots, "
    "workspace_activity, periodic_schedules, jobs, ops_backup_runs, "
    "users, workspaces, memberships, projects, project_members, sessions, invites, "
    "personal_access_tokens, login_attempts, model_assignment_targets, model_assignments, "
    "provider_models, model_providers, agent_usage, agent_stream_events, agent_messages, "
    "agent_turns, agent_sessions, agent_tool_calls, approvals, project_tool_policies, "
    "sandbox_runs, project_repositories, project_environments, pull_requests, mcp_servers, "
    "agent_profiles, project_skills, playbook_templates, "
    "tasks, task_steps, task_comments, questions, artifacts, artifact_revisions, notifications, "
    "workflow_plans, workflow_versions, workflow_runs, node_attempts, "
    "execution_runs, node_executions, node_steering_notes, "
    "coo_metric_buckets, coo_observations, coo_analyses, coo_findings, improvements"
)

# Признаки того, что тест открывает дополнительные соединения к БД мимо `db_session`
# и требует полноценного TRUNCATE вместо отката SAVEPOINT.
_MULTI_CONN_FIXTURES = frozenset({"client_factory", "live_server", "session_factory", "engine"})
_MULTI_CONN_MARKERS = (
    "session_scope(",
    "create_app(",
    "asyncpg.connect(",
    "subprocess",
    "run_once(",
    "run_worker(",
    "Worker(",
    "get_session_factory(",
)
_MODULE_MULTI_CONN_CACHE: dict[str, bool] = {}


def _module_uses_multi_conn(module: object) -> bool:
    """Кэшированная проверка: использует ли модуль теста сторонние подключения к БД."""

    name = getattr(module, "__name__", "")
    if name in _MODULE_MULTI_CONN_CACHE:
        return _MODULE_MULTI_CONN_CACHE[name]
    try:
        source = inspect.getsource(module)  # type: ignore[arg-type]
    except (OSError, TypeError):
        result = True
    else:
        result = any(marker in source for marker in _MULTI_CONN_MARKERS)
    _MODULE_MULTI_CONN_CACHE[name] = result
    return result


def _use_savepoint_isolation(request: pytest.FixtureRequest) -> bool:
    """True для односессионных тестов на `db_session`, которые безопасно откатываются savepoint."""

    fixtures = set(request.fixturenames)
    if "db_session" not in fixtures:
        return False
    if fixtures & _MULTI_CONN_FIXTURES:
        return False
    return not _module_uses_multi_conn(request.module)


async def _recreate_database(name: str) -> None:
    """Создаёт чистую БД прогона: одноимённая БД от прошлого запуска удаляется."""

    engine = sa_asyncio.create_async_engine(_admin_database_url(), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await engine.dispose()


async def _drop_database(name: str) -> None:
    """Удаляет БД прогона вместе с оставшимися подключениями."""

    engine = sa_asyncio.create_async_engine(_admin_database_url(), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def apply_migrations() -> Iterator[None]:
    """Готовит тестовую БД один раз за прогон: создаёт, накатывает миграции, удаляет."""

    if ISOLATED_TEST_DATABASE is not None:
        asyncio.run(_recreate_database(ISOLATED_TEST_DATABASE))
    alembic = shutil.which("alembic")
    assert alembic is not None, "alembic не найден в PATH: запускайте тесты через uv run pytest"
    subprocess.run(  # noqa: S603 - запуск alembic из виртуального окружения тестов
        [alembic, "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ},
        check=True,
        capture_output=True,
    )
    try:
        yield
    finally:
        if ISOLATED_TEST_DATABASE is not None:
            try:
                asyncio.run(_drop_database(ISOLATED_TEST_DATABASE))
            except Exception as error:  # уборка не должна ломать итог прогона
                warnings.warn(
                    f"Не удалось удалить тестовую БД {ISOLATED_TEST_DATABASE}: {error}",
                    stacklevel=2,
                )


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    # Через атрибут модуля: движок, созданный после включения трассировки, инструментируется.
    engine = sa_asyncio.create_async_engine(TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture(autouse=True)
async def app_engine_lifecycle() -> AsyncIterator[None]:
    """Закрывает глобальный пул приложения на границах event loop теста."""

    await dispose_engine()
    yield
    await dispose_engine()


@pytest_asyncio.fixture(autouse=True)
async def clean_database(
    request: pytest.FixtureRequest,
    engine: AsyncEngine,
) -> AsyncIterator[None]:
    """Чистит таблицы перед многосессионными тестами; односессионные откатываются savepoint."""

    if not _use_savepoint_isolation(request):
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {TRUNCATE_TABLES} RESTART IDENTITY CASCADE"))
    yield


@pytest_asyncio.fixture
async def db_session(
    request: pytest.FixtureRequest,
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Сессия БД: savepoint rollback для односессионных тестов, обычная для многосессионных."""

    if _use_savepoint_isolation(request):
        async with engine.connect() as conn:
            outer_tx = await conn.begin()
            session = AsyncSession(
                bind=conn,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
                autoflush=False,
            )
            try:
                yield session
            finally:
                await session.close()
                if outer_tx.is_active:
                    await outer_tx.rollback()
        return

    async with session_factory() as session:
        yield session
        await session.rollback()


@pytest.fixture
async def workspace_id(db_session: AsyncSession) -> uuid.UUID:
    """Workspace с владельцем: минимальная tenancy для сервисных тестов."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    return workspace.id


@pytest.fixture
async def project_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    project = Project(workspace_id=workspace_id, name="Product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()
    return project.id


@pytest_asyncio.fixture
async def client_factory() -> AsyncIterator[ClientFactory]:
    """Фабрика HTTP-клиентов: у каждого клиента своя корзина cookie."""

    clients: list[httpx.AsyncClient] = []

    async def make() -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()),
            base_url="http://testserver",
        )
        clients.append(client)
        return client

    yield make

    for client in clients:
        await client.aclose()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def live_server() -> AsyncIterator[str]:
    """Поднимает API на свободном порту на время теста."""

    port = _free_port()
    config = uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, log_level="warning", lifespan="off"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def read_sse_frames(
    client: httpx.AsyncClient,
    *,
    url: str,
    headers: dict[str, str] | None = None,
    limit: int,
    wait_seconds: float,
) -> list[dict[str, object]]:
    """Читает кадры SSE до `limit` или до истечения `wait_seconds`."""

    collected: list[dict[str, object]] = []

    async def read() -> None:
        async with client.stream("GET", url, headers=headers or {}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    collected.append(json.loads(line[6:]))
                    if len(collected) >= limit:
                        return

    try:
        await asyncio.wait_for(read(), timeout=wait_seconds)
    except TimeoutError:
        pass
    return collected
