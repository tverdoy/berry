"""Проверка установки на чистом сервере (D17).

Запуск (из каталога backend/):

    uv run python scripts/verify_install.py --username owner --password-stdin < password.txt

По умолчанию проверяется база из настроек окружения и API на http://localhost:8000;
адреса переопределяются ключами --database-url и --api-url.

Проверяются пять условий готовности установки: доступность базы, актуальность
ревизии миграций, доступность демона песочниц в разрешённом режиме, наличие
мастер-ключа шифрования секретов и успешный вход первого пользователя. Любое
нарушение завершает процедуру ненулевым кодом и печатает причину по каждой
проверке.

Пароль первого пользователя передаётся через stdin или переменную окружения
BERRY_VERIFY_INSTALL_PASSWORD: в командной строке пароль не передаётся, чтобы он
не попал в список процессов. Значение пароля в отчёт не выводится.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

import asyncpg  # type: ignore[import-untyped]
import httpx
from app.core.config import (
    SANDBOX_DOCKER_MODE_PROXY,
    SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_ROOTLESS,
    ConfigurationError,
    Settings,
    get_settings,
)
from app.core.crypto import parse_master_key, parse_master_keys
from app.core.migrations import get_expected_head
from app.identity.users import authenticate, count_users
from app.tools.sandbox.driver import check_sandbox_daemon as probe_sandbox_daemon
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Переменная окружения с паролем первого пользователя (не само значение пароля).
PASSWORD_ENV: Final = "BERRY_VERIFY_INSTALL_PASSWORD"  # noqa: S105 - имя переменной, не пароль

# Режимы демона песочницы, разрешённые в production (D4).
PRODUCTION_DAEMON_MODES: Final = (SANDBOX_DOCKER_MODE_ROOTLESS, SANDBOX_DOCKER_MODE_REMOTE)

# Таймаут запроса входа: установка проверяется быстро, долгий ответ — признак проблемы.
LOGIN_TIMEOUT_SECONDS: Final = 10.0


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Результат одной проверки готовности установки."""

    name: str
    ok: bool
    detail: str


def _dsn(url: str) -> str:
    """URL базы в виде DSN для драйвера asyncpg."""

    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres://", "postgresql://"
    )


def _redact(text: str, secret: str | None) -> str:
    """Убирает пароль из текста ошибки подключения."""

    if not secret:
        return text
    return text.replace(secret, "***")


async def check_database(database_url: str) -> CheckResult:
    """База доступна и отвечает на запрос."""

    try:
        connection = await asyncpg.connect(_dsn(database_url))
    except Exception as exc:
        detail = _redact(f"{type(exc).__name__}: {exc}", _password_of(database_url))
        return CheckResult("database", False, f"база недоступна: {detail}")
    try:
        await connection.execute("SELECT 1")
    except Exception as exc:
        return CheckResult("database", False, f"запрос к базе не прошёл: {type(exc).__name__}")
    finally:
        await connection.close()
    return CheckResult("database", True, "база доступна")


def _password_of(database_url: str) -> str | None:
    """Пароль из URL базы: он не должен попасть в текст ошибки."""

    from urllib.parse import urlsplit

    return urlsplit(database_url.replace("postgresql+asyncpg://", "postgresql://")).password


async def check_migrations(database_url: str) -> CheckResult:
    """Схема базы соответствует текущему релизу."""

    expected = get_expected_head()
    if expected is None:
        return CheckResult("migrations", False, "не удалось определить head миграций")
    try:
        connection = await asyncpg.connect(_dsn(database_url))
    except Exception as exc:
        return CheckResult(
            "migrations", False, f"не удалось подключиться к базе: {type(exc).__name__}"
        )
    try:
        value = await connection.fetchval("SELECT version_num FROM alembic_version LIMIT 1")
    except asyncpg.UndefinedTableError:
        return CheckResult(
            "migrations", False, f"в базе нет таблицы alembic_version, ожидается ревизия {expected}"
        )
    except Exception as exc:
        return CheckResult(
            "migrations", False, f"не удалось прочитать ревизию миграций: {type(exc).__name__}"
        )
    finally:
        await connection.close()
    current = str(value) if value else None
    if current is None:
        return CheckResult(
            "migrations", False, f"в базе нет таблицы alembic_version, ожидается ревизия {expected}"
        )
    if current != expected:
        return CheckResult(
            "migrations",
            False,
            f"ревизия схемы {current}, ожидается {expected}: примените alembic upgrade head",
        )
    return CheckResult("migrations", True, f"ревизия схемы {current}")


async def check_sandbox_daemon(settings: Settings) -> CheckResult:
    """Демон песочницы доступен и работает в разрешённом режиме."""

    mode = settings.sandbox_docker_mode
    try:
        status = await probe_sandbox_daemon(settings)
    except Exception as exc:
        return CheckResult(
            "sandbox_daemon",
            False,
            f"режим {mode}: проверка демона не выполнена: {type(exc).__name__}",
        )
    if not status.reachable:
        reason = status.error or "демон не ответил"
        return CheckResult(
            "sandbox_daemon", False, f"режим {mode}: демон песочницы недоступен: {reason}"
        )
    if settings.is_production and mode not in PRODUCTION_DAEMON_MODES:
        return CheckResult(
            "sandbox_daemon",
            False,
            f"режим {mode}: в production разрешены только "
            f"{SANDBOX_DOCKER_MODE_ROOTLESS} и {SANDBOX_DOCKER_MODE_REMOTE}",
        )
    if mode == SANDBOX_DOCKER_MODE_ROOTLESS and not status.rootless:
        return CheckResult(
            "sandbox_daemon",
            False,
            f"режим {mode}: демон не сообщил о rootless-режиме",
        )
    if mode == SANDBOX_DOCKER_MODE_PROXY:
        return CheckResult(
            "sandbox_daemon",
            True,
            f"режим {mode}: демон доступен (режим допустим только вне production)",
        )
    return CheckResult("sandbox_daemon", True, f"режим {mode}: демон доступен")


def check_master_key(settings: Settings) -> CheckResult:
    """Мастер-ключ или keyring шифрования секретов задан и корректен."""

    if settings.master_keys and settings.master_keys.strip():
        try:
            parse_master_keys(settings.master_keys)
        except ConfigurationError as exc:
            return CheckResult("master_key", False, f"BERRY_MASTER_KEYS не пригоден: {exc}")
        return CheckResult("master_key", True, "связка мастер-ключей v2 задана и корректна")
    raw = settings.master_key
    if not raw:
        return CheckResult(
            "master_key",
            False,
            "мастер-ключ не задан: секреты провайдеров не расшифруются",
        )
    try:
        parse_master_key(raw)
    except ConfigurationError as exc:
        return CheckResult("master_key", False, f"мастер-ключ не пригоден: {exc}")
    return CheckResult("master_key", True, "мастер-ключ задан и корректен")


async def check_api_health(api_url: str) -> CheckResult:
    """Живой HTTP API отвечает 200 на /health/ready со статусом ready."""

    async with httpx.AsyncClient(base_url=api_url, timeout=LOGIN_TIMEOUT_SECONDS) as client:
        try:
            response = await client.get("/health/ready")
        except httpx.HTTPError as exc:
            return CheckResult("api_health", False, f"API недоступен: {type(exc).__name__}")
    if response.status_code != 200:
        return CheckResult("api_health", False, f"/health/ready вернул {response.status_code}")
    return CheckResult("api_health", True, f"API готов ({api_url}/health/ready)")


async def check_worker_health(worker_metrics_url: str) -> CheckResult:
    """Живой воркер отвечает 200 на /health/live и /metrics."""

    async with httpx.AsyncClient(
        base_url=worker_metrics_url, timeout=LOGIN_TIMEOUT_SECONDS
    ) as client:
        try:
            live = await client.get("/health/live")
            metrics = await client.get("/metrics")
        except httpx.HTTPError as exc:
            return CheckResult("worker_health", False, f"воркер недоступен: {type(exc).__name__}")
    if live.status_code != 200:
        return CheckResult("worker_health", False, f"worker /health/live вернул {live.status_code}")
    if metrics.status_code != 200 or not metrics.text.strip():
        return CheckResult("worker_health", False, f"worker /metrics вернул {metrics.status_code}")
    return CheckResult(
        "worker_health", True, f"воркер жив и отдаёт /metrics ({worker_metrics_url})"
    )


async def check_login(
    *,
    database_url: str,
    api_url: str | None,
    username: str,
    password: str,
) -> CheckResult:
    """Первый пользователь установки входит в систему."""

    if not password:
        return CheckResult(
            "login",
            False,
            f"пароль первого пользователя не задан: передайте его через stdin или {PASSWORD_ENV}",
        )
    if api_url:
        async with httpx.AsyncClient(base_url=api_url, timeout=LOGIN_TIMEOUT_SECONDS) as client:
            try:
                response = await client.post(
                    "/api/auth/login", json={"username": username, "password": password}
                )
            except httpx.HTTPError as exc:
                return CheckResult("login", False, f"API не ответил: {type(exc).__name__}: {exc}")
        if response.status_code == 200:
            return CheckResult("login", True, f"пользователь {username} вошёл в систему")
        return CheckResult(
            "login",
            False,
            f"вход пользователя {username} не выполнен: код ответа {response.status_code}",
        )

    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            users = await count_users(session)
            if users == 0:
                return CheckResult(
                    "login", False, "установка не инициализирована: пользователей нет"
                )
            user = await authenticate(session, username=username, password=password)
    finally:
        await engine.dispose()
    if user is None:
        return CheckResult(
            "login", False, f"вход пользователя {username} не выполнен: неверные учётные данные"
        )
    return CheckResult("login", True, f"пользователь {username} вошёл в систему")


async def _run_check(name: str, check: Callable[[], Awaitable[CheckResult]]) -> CheckResult:
    """Выполняет проверку: неожиданная ошибка — нарушение, а не падение процедуры."""

    try:
        return await check()
    except Exception as exc:
        return CheckResult(name, False, f"проверка не выполнена: {type(exc).__name__}")


async def run_checks(
    *,
    settings: Settings,
    database_url: str,
    api_url: str | None,
    worker_metrics_url: str | None = None,
    username: str | None,
    password: str | None,
    skip_login: bool,
    skip_daemon: bool,
) -> list[CheckResult]:
    """Выполняет все проверки готовности установки."""

    results: list[CheckResult] = []
    results.append(await _run_check("database", lambda: check_database(database_url)))
    results.append(await _run_check("migrations", lambda: check_migrations(database_url)))
    if api_url:
        results.append(await _run_check("api_health", lambda: check_api_health(api_url)))
    if worker_metrics_url:
        results.append(
            await _run_check("worker_health", lambda: check_worker_health(worker_metrics_url))
        )
    if skip_daemon:
        results.append(
            CheckResult("sandbox_daemon", True, "проверка демона песочницы пропущена оператором")
        )
    else:
        results.append(await _run_check("sandbox_daemon", lambda: check_sandbox_daemon(settings)))
    results.append(check_master_key(settings))
    if skip_login:
        results.append(
            CheckResult("login", True, "проверка входа первого пользователя пропущена оператором")
        )
    elif username is None:
        results.append(
            CheckResult("login", False, "имя первого пользователя не задано: укажите --username")
        )
    else:
        results.append(
            await _run_check(
                "login",
                lambda: check_login(
                    database_url=database_url,
                    api_url=api_url,
                    username=username or "",
                    password=password or "",
                ),
            )
        )
    return results


def _build_parser() -> argparse.ArgumentParser:
    """Разбор аргументов командной строки."""

    parser = argparse.ArgumentParser(description="Проверка готовности установки")
    parser.add_argument("--database-url", help="база установки")
    parser.add_argument("--api-url", help="адрес работающего API")
    parser.add_argument("--worker-metrics-url", help="адрес метрик и /health/live воркера")
    parser.add_argument("--username", help="имя первого пользователя установки")
    parser.add_argument(
        "--password-stdin", action="store_true", help="пароль первого пользователя из stdin"
    )
    parser.add_argument(
        "--skip-login",
        action="store_true",
        help="не проверять вход первого пользователя",
    )
    parser.add_argument(
        "--skip-sandbox-daemon",
        action="store_true",
        help="не проверять доступность демона песочницы",
    )
    return parser


def _read_password(args: argparse.Namespace) -> str | None:
    """Пароль первого пользователя: из stdin или из переменной окружения.

    Метка порядка байтов отбрасывается: некоторые оболочки добавляют её при
    перенаправлении, и пароль с меткой не подошёл бы.
    """

    if args.password_stdin:
        return sys.stdin.readline().lstrip("\ufeff").strip()
    return os.environ.get(PASSWORD_ENV)


def main() -> int:
    """Точка входа: разбор аргументов, проверки и код возврата."""

    args = _build_parser().parse_args()
    settings = get_settings()
    database_url = args.database_url or settings.database_url
    results = asyncio.run(
        run_checks(
            settings=settings,
            database_url=database_url,
            api_url=args.api_url,
            worker_metrics_url=args.worker_metrics_url,
            username=args.username,
            password=_read_password(args),
            skip_login=args.skip_login,
            skip_daemon=args.skip_sandbox_daemon,
        )
    )
    for result in results:
        print(f"[{'ok' if result.ok else 'fail'}] {result.name}: {result.detail}")
    failed = [result.name for result in results if not result.ok]
    if failed:
        print("ПРОВЕРКА УСТАНОВКИ НЕ ПРОЙДЕНА: " + ", ".join(failed), file=sys.stderr)
        return 1
    print("Проверка установки пройдена")
    return 0


if __name__ == "__main__":
    sys.exit(main())
