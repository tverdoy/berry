"""Доступ к Postgres: движок, фабрика сессий и транзакционные области."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

import sqlalchemy.ext.asyncio as sa_asyncio
from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        # Вызов через атрибут модуля: инструментация OpenTelemetry патчит create_async_engine
        # в модуле, и движок, созданный после настройки трассировки, получает спаны запросов.
        _engine = sa_asyncio.create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_recycle=settings.db_pool_recycle_seconds,
            echo=settings.db_echo,
            pool_pre_ping=True,
            connect_args={
                "command_timeout": settings.db_command_timeout_seconds,
                "server_settings": {
                    "statement_timeout": str(settings.db_statement_timeout_ms),
                    "lock_timeout": str(settings.db_lock_timeout_ms),
                    "idle_in_transaction_session_timeout": str(
                        settings.db_idle_in_transaction_timeout_ms
                    ),
                },
            },
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False, autoflush=False)
    return _session_factory


_request_session: ContextVar[AsyncSession | None] = ContextVar(
    "berry_request_session", default=None
)


def current_request_session() -> AsyncSession | None:
    """Сессия транзакции текущего запроса, если она открыта."""

    return _request_session.get()


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Транзакционная область: коммит при успехе, откат при любой ошибке."""

    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Зависимость FastAPI: одна транзакция на запрос.

    Сессия публикуется в контексте выполнения, чтобы маршрут мог закоммитить её до отправки
    ответа (см. `app.api.transactions.TransactionalRoute`): teardown зависимости выполняется
    уже после того, как клиент получил ответ.
    """

    async with session_scope() as session:
        token = _request_session.set(session)
        try:
            yield session
        finally:
            _request_session.reset(token)


async def dispose_engine() -> None:
    global _engine, _session_factory
    from app.events.fanout import stop_all_fanouts

    await stop_all_fanouts()
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
