"""Полный сценарий «задача от CEO до приёмки»: стек и браузерный прогон.

Раннер — единая точка входа для полного сценария. Его зовёт проверка пути
обновления (`scripts/upgrade_check.py upgrade-path`) на базе, обновлённой с
предыдущего релиза, и оператор может вызвать его вручную:

    cd backend && uv run python scripts/e2e_scenario.py

Что делает раннер:

1. Готовит окружение без ручных шагов: создаёт базу, если её нет, применяет
   миграции, ставит зависимости фронтенда и браузер Playwright, если их нет.
2. Готовит учётную запись владельца. На пустой базе её создаёт сценарий через
   bootstrap, а на базе предыдущего релиза владелец уже есть и его пароль
   неизвестен — раннер задаёт пароль сценария, иначе браузерный прогон не войдёт
   в установку.
3. Поднимает сервисы стека, которых нет: API, воркер, фиктивный провайдер,
   фиктивный git-хост и фиктивный MCP-сервер. Уже отвечающие сервисы
   используются как есть.
4. Прогоняет браузерный сценарий `frontend/e2e/office-scenario.spec.ts` и
   возвращает его код возврата: ненулевой код останавливает сборку.

Секреты и тексты задач в отчёт не попадают: печатаются имена сервисов, адреса,
коды возврата и пути к журналам. Вывод браузерного прогона пишется в журнал
файлом: в отчёт попадает только итог прогона.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg  # type: ignore[import-untyped]
import httpx
from app.identity.passwords import hash_password

BACKEND_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
# Браузерный сценарий полного офиса: CEO, Team Lead, Analyst, Developer, Tester.
SCENARIO_SPEC = "e2e/office-scenario.spec.ts"

# Порты сервисов стека: раннер поднимает свои, чтобы не смешиваться с dev-стеком.
DEFAULT_API_PORT = 8500
DEFAULT_PROVIDER_PORT = 8501
DEFAULT_GIT_HOST_PORT = 8502
DEFAULT_MCP_PORT = 8503

# Порт фронтенда: его поднимает Playwright (webServer в playwright.config.ts).
DEFAULT_FRONTEND_PORT = 5173

# Адрес фронтенда по умолчанию: хост и порт фронтенда раннера.
DEFAULT_BASE_URL = "http://localhost:5173"

# Каталог журналов раннера внутри backend: путь известен сборке, журнал сохраняется
# как артефакт и не попадает в git.
LOG_DIR = BACKEND_DIR / ".e2e-scenario"

# Учётная запись сценария: владелец, который заходит в установку браузером.
OWNER_USERNAME = "owner"
OWNER_PASSWORD = "owner-password-123"  # noqa: S105 - пароль тестовой учётной записи

# Время ожидания готовности сервиса, секунды.
READY_TIMEOUT_SECONDS = 120
# Пауза перед проверкой процесса без адреса готовности (воркер), секунды.
WORKER_GRACE_SECONDS = 5


class ScenarioError(Exception):
    """Раннер не может выполнить сценарий: стек не поднялся или прогон невозможен."""


@dataclass(slots=True)
class Service:
    """Сервис стека: имя, команда, адрес готовности и журнал запуска."""

    name: str
    argv: list[str]
    health_url: str | None
    env: dict[str, str]
    cwd: Path = BACKEND_DIR
    process: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None

    @property
    def started(self) -> bool:
        """Сервис поднят раннером: его нужно остановить в конце прогона."""

        return self.process is not None


def _dsn(database_url: str) -> str:
    """DSN для asyncpg: префикс драйвера SQLAlchemy убирается."""

    if "://" not in database_url:
        return database_url
    scheme, _, rest = database_url.partition("://")
    if "+" in scheme:
        scheme = scheme.split("+", 1)[0]
    return f"{scheme}://{rest}"


def _database_name(dsn: str) -> str:
    """Имя базы в DSN."""

    return urlsplit(dsn).path.removeprefix("/")


def _maintenance_dsn(dsn: str) -> str:
    """DSN служебной базы Postgres: та же серверная часть, база postgres."""

    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


def _http_ok(url: str, timeout: float = 2.0) -> bool:
    """Отвечает ли адрес успешным статусом."""

    try:
        response = httpx.get(url, timeout=timeout)
    except httpx.HTTPError:
        return False
    return 200 <= response.status_code < 300


def _log_dir() -> Path:
    """Каталог журналов раннера: внутри backend, чтобы сборка сохранила их."""

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR


def start_service(service: Service) -> bool:
    """Поднимает сервис, если он ещё не отвечает. True — сервис готов."""

    if service.health_url is not None and _http_ok(service.health_url):
        print(f"[{service.name}] уже отвечает: {service.health_url}")
        return True
    log_path = _log_dir() / f"{service.name}.log"
    log_file = log_path.open("wb")
    try:
        service.process = subprocess.Popen(  # noqa: S603 - команда раннера задана кодом
            service.argv,
            cwd=service.cwd,
            env=service.env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    finally:
        log_file.close()
    service.log_path = log_path
    print(f"[{service.name}] запущен: pid {service.process.pid}, журнал {log_path}")
    return wait_ready(service)


def wait_ready(service: Service) -> bool:
    """Ждёт готовности сервиса: ответ адреса или живого процесса."""

    if service.health_url is None:
        # У воркера нет адреса готовности: достаточно живого процесса.
        time.sleep(WORKER_GRACE_SECONDS)
        return service.process is not None and service.process.poll() is None
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _http_ok(service.health_url):
            print(f"[{service.name}] готов: {service.health_url}")
            return True
        if service.process is not None and service.process.poll() is not None:
            print(f"[{service.name}] завершился с кодом {service.process.returncode}")
            return False
        time.sleep(0.5)
    return False


def stop_services(services: list[Service]) -> None:
    """Останавливает поднятые раннером сервисы."""

    for service in services:
        process = service.process
        if process is None or process.poll() is not None:
            continue
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - процесс не слушается
            process.kill()
            process.wait(timeout=15)
        print(f"[{service.name}] остановлен")


def service_environment(
    *,
    database_url: str,
    git_host_port: int,
    sandbox_root: Path,
) -> dict[str, str]:
    """Окружение сервисов стека: база, фиктивный git-хост и локальные репозитории."""

    env = dict(os.environ)
    env.update(
        {
            "BERRY_ENVIRONMENT": "test",
            "BERRY_LOG_LEVEL": env.get("BERRY_LOG_LEVEL", "WARNING"),
            "BERRY_DATABASE_URL": database_url,
            # Без мастер-ключа API не создаёт провайдеров и не отправляет сообщения.
            "BERRY_MASTER_KEY": env.get("BERRY_MASTER_KEY") or secrets.token_hex(32),
            # Фиктивный провайдер живёт на loopback: приватный адрес разрешён.
            "BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS": "true",
            # Сценарий работает с локальным bare-репозиторием в каталоге песочниц.
            "BERRY_GIT_ALLOW_LOCAL_REPOS": "true",
            "BERRY_GIT_API_BASE_URL": f"http://127.0.0.1:{git_host_port}",
            "BERRY_SANDBOX_ROOT": str(sandbox_root),
            "BERRY_SANDBOX_HOST_ROOT": str(sandbox_root),
            "BERRY_SANDBOX_IMAGE": env.get("BERRY_SANDBOX_IMAGE", "alpine:3.20"),
        }
    )
    return env


def build_services(
    *,
    database_url: str,
    api_port: int,
    provider_port: int,
    git_host_port: int,
    mcp_port: int,
    sandbox_root: Path,
) -> list[Service]:
    """Сервисы стека сценария: API, воркер и фиктивные провайдеры."""

    env = service_environment(
        database_url=database_url,
        git_host_port=git_host_port,
        sandbox_root=sandbox_root,
    )
    return [
        Service(
            name="api",
            argv=[
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(api_port),
            ],
            health_url=f"http://127.0.0.1:{api_port}/health/ready",
            env=env,
        ),
        Service(
            name="worker",
            argv=[sys.executable, "-m", "app.worker"],
            health_url=None,
            env=env,
        ),
        Service(
            name="fake-provider",
            argv=[
                sys.executable,
                "-m",
                "scripts.fake_provider",
                "--host",
                "127.0.0.1",
                "--port",
                str(provider_port),
            ],
            health_url=f"http://127.0.0.1:{provider_port}/health",
            env=env,
        ),
        Service(
            name="fake-git-host",
            argv=[
                sys.executable,
                "-m",
                "scripts.fake_git_host",
                "--host",
                "127.0.0.1",
                "--port",
                str(git_host_port),
            ],
            health_url=f"http://127.0.0.1:{git_host_port}/health",
            env=env,
        ),
        Service(
            name="fake-mcp",
            argv=[
                sys.executable,
                "-m",
                "scripts.fake_mcp_server",
                "--host",
                "127.0.0.1",
                "--port",
                str(mcp_port),
            ],
            health_url=f"http://127.0.0.1:{mcp_port}/health",
            env=env,
        ),
    ]


async def ensure_database(database_url: str) -> bool:
    """Создаёт базу сценария, если её нет. True — база была создана.

    Ручной шаг не нужен: база предыдущего релиза уже есть, а пустая база сценария
    создаётся автоматически.
    """

    dsn = _dsn(database_url)
    try:
        connection = await asyncpg.connect(dsn)
    except asyncpg.InvalidCatalogNameError:
        maintenance = await asyncpg.connect(_maintenance_dsn(dsn))
        try:
            name = _database_name(dsn).replace('"', '""')
            await maintenance.execute(f'CREATE DATABASE "{name}"')
        finally:
            await maintenance.close()
        return True
    await connection.close()
    return False


def ensure_migrations(database_url: str, env: dict[str, str]) -> None:
    """Применяет миграции текущего кода: база сценарии готова без ручных шагов."""

    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**env, "BERRY_DATABASE_URL": database_url},
        check=False,
    )
    if completed.returncode != 0:
        raise ScenarioError("миграции не применились: alembic upgrade head завершился с ошибкой")


async def prepare_owner(
    database_url: str,
    password: str,
    username: str = OWNER_USERNAME,
) -> str | None:
    """Готовит владельца сценария: возвращает имя пользователя или None.

    На пустой базе владельца создаёт сценарий через bootstrap — менять нечего.
    На базе предыдущего релиза владелец уже есть, но пароль неизвестен, поэтому
    раннер задаёт пароль сценария: без него браузерный прогон не войдёт.

    Выбирается владелец workspace с запрошенным именем, а если такого нет —
    первый владелец: у сценария должен быть workspace, в котором он работает.
    """

    connection = await asyncpg.connect(_dsn(database_url))
    try:
        count = await connection.fetchval("SELECT count(*) FROM users")
        if int(count or 0) == 0:
            return None
        found = await connection.fetchval(
            """
            SELECT u.username
            FROM memberships AS m
            JOIN users AS u ON u.id = m.user_id
            WHERE m.role = 'owner' AND u.is_active AND u.username = $1
            LIMIT 1
            """,
            username,
        )
        if found is None:
            found = await connection.fetchval(
                """
                SELECT u.username
                FROM memberships AS m
                JOIN users AS u ON u.id = m.user_id
                WHERE m.role = 'owner' AND u.is_active
                ORDER BY m.created_at
                LIMIT 1
                """
            )
        if found is None:
            raise ScenarioError("В базе нет владельца workspace: сценарию негде работать")
        await connection.execute(
            "UPDATE users SET password_hash = $1, updated_at = now() WHERE username = $2",
            hash_password(password),
            str(found),
        )
        return str(found)
    finally:
        await connection.close()


def _pnpm_argv(arguments: list[str]) -> list[str]:
    """Команда pnpm: на Windows shim запускается через cmd.exe."""

    executable = shutil.which("pnpm") or shutil.which("pnpm.cmd")
    if executable is None:
        raise ScenarioError("pnpm не найден в PATH: зависимости фронтенда не установлены")
    if executable.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", executable, *arguments]
    return [executable, *arguments]


def ensure_frontend_dependencies(env: dict[str, str]) -> None:
    """Ставит зависимости фронтенда, если их нет: ручной шаг не нужен."""

    if (FRONTEND_DIR / "node_modules").exists():
        return
    print("[frontend] зависимости не установлены: ставлю их")
    completed = subprocess.run(  # noqa: S603 - команда раннера задана кодом
        _pnpm_argv(["install", "--frozen-lockfile"]),
        cwd=FRONTEND_DIR,
        env=env,
        check=False,
    )
    if completed.returncode != 0:
        raise ScenarioError(
            "зависимости фронтенда не установлены: pnpm install завершился с ошибкой"
        )


def ensure_browser(env: dict[str, str]) -> None:
    """Ставит браузер Playwright, если его нет: ручной шаг не нужен."""

    completed = subprocess.run(  # noqa: S603 - команда раннера задана кодом
        _pnpm_argv(["exec", "playwright", "install", "chromium"]),
        cwd=FRONTEND_DIR,
        env=env,
        check=False,
    )
    if completed.returncode != 0:
        raise ScenarioError(
            "браузер Playwright не установлен: playwright install chromium завершился с ошибкой"
        )


def scenario_environment(
    *,
    base_env: dict[str, str],
    api_port: int,
    provider_port: int,
    git_host_port: int,
    mcp_port: int,
    base_url: str,
    frontend_port: int,
    owner_username: str,
    owner_password: str,
    sandbox_root: Path,
) -> dict[str, str]:
    """Окружение браузерного прогона: адреса стека и учётная запись владельца."""

    env = dict(base_env)
    env.update(
        {
            "BERRY_API_URL": f"http://127.0.0.1:{api_port}",
            "BERRY_E2E_BASE_URL": base_url,
            # Порт фронтенда: Vite поднимает Playwright, порт задаёт vite.config.ts.
            "BERRY_E2E_FRONTEND_PORT": str(frontend_port),
            "BERRY_E2E_FAKE_PROVIDER_URL": f"http://127.0.0.1:{provider_port}/v1",
            "BERRY_E2E_FAKE_GIT_HOST_URL": f"http://127.0.0.1:{git_host_port}",
            "BERRY_E2E_FAKE_MCP_URL": f"http://127.0.0.1:{mcp_port}/mcp",
            "BERRY_E2E_OWNER_USERNAME": owner_username,
            "BERRY_E2E_OWNER_PASSWORD": owner_password,
            # Каталог песочниц общий у воркера и теста: репозиторий сценария
            # создаётся там же, где работает рабочая копия.
            "BERRY_SANDBOX_ROOT": str(sandbox_root),
            "BERRY_SANDBOX_HOST_ROOT": str(sandbox_root),
        }
    )
    return env


def run_scenario(env: dict[str, str]) -> int:
    """Прогоняет браузерный сценарий: возвращает его код возврата.

    Вывод прогона пишется в журнал файлом: в отчёт попадает только код возврата,
    поэтому тексты задач и ответы моделей в отчёт не утекают.
    """

    command = _pnpm_argv(
        [
            "exec",
            "playwright",
            "test",
            SCENARIO_SPEC,
            "--project=chromium",
            "--no-deps",
        ]
    )
    log_path = _log_dir() / "scenario.log"
    print(f"[scenario] {SCENARIO_SPEC}")
    with log_path.open("wb") as log_file:
        completed = subprocess.run(  # noqa: S603 - команда раннера задана кодом
            command,
            cwd=FRONTEND_DIR,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            check=False,
        )
    print(f"[scenario] код возврата {completed.returncode}, журнал {log_path}")
    return completed.returncode


def _build_parser() -> argparse.ArgumentParser:
    """Разбор аргументов командной строки."""

    parser = argparse.ArgumentParser(description="Полный сценарий офиса: стек и прогон")
    parser.add_argument("--database-url", help="база данных сценария")
    parser.add_argument("--api-port", type=int, default=DEFAULT_API_PORT)
    parser.add_argument("--provider-port", type=int, default=DEFAULT_PROVIDER_PORT)
    parser.add_argument("--git-host-port", type=int, default=DEFAULT_GIT_HOST_PORT)
    parser.add_argument("--mcp-port", type=int, default=DEFAULT_MCP_PORT)
    parser.add_argument(
        "--frontend-port",
        type=int,
        default=DEFAULT_FRONTEND_PORT,
        help="порт фронтенда: его поднимает Playwright",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"адрес фронтенда (по умолчанию {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--sandbox-root",
        type=Path,
        default=None,
        help="каталог песочниц воркера и теста",
    )
    return parser


def main() -> int:
    """Точка входа: стек, прогон сценария и код возврата."""

    args = _build_parser().parse_args()
    database_url = args.database_url or os.environ.get("BERRY_DATABASE_URL", "")
    if not database_url:
        print("не задана база данных: укажите --database-url или BERRY_DATABASE_URL")
        return 2
    base_url = args.base_url or f"http://localhost:{args.frontend_port}"
    sandbox_root = (
        args.sandbox_root
        or Path(os.environ.get("BERRY_SANDBOX_ROOT") or (BACKEND_DIR / ".berry-sandbox"))
    ).resolve()
    sandbox_root.mkdir(parents=True, exist_ok=True)

    env = service_environment(
        database_url=database_url,
        git_host_port=args.git_host_port,
        sandbox_root=sandbox_root,
    )
    owner_username = OWNER_USERNAME
    try:
        if asyncio.run(ensure_database(database_url)):
            print("[database] база сценария создана")
        ensure_migrations(database_url, env)
        ensure_frontend_dependencies(env)
        ensure_browser(env)
        prepared = asyncio.run(prepare_owner(database_url, OWNER_PASSWORD))
        if prepared is not None:
            owner_username = prepared
            print("[owner] пароль владельца сценария задан")
        else:
            print("[owner] база пуста: владельца создаёт сценарий через bootstrap")
    except ScenarioError as exc:
        print(f"подготовка сценария не выполнена: {exc}")
        return 1
    except Exception as exc:
        print(f"не удалось подготовить сценарий: {type(exc).__name__}: {exc}")
        return 1

    services = build_services(
        database_url=database_url,
        api_port=args.api_port,
        provider_port=args.provider_port,
        git_host_port=args.git_host_port,
        mcp_port=args.mcp_port,
        sandbox_root=sandbox_root,
    )
    try:
        for service in services:
            if not start_service(service):
                print(f"сервис {service.name} не готов, журнал: {service.log_path}")
                return 1
        scenario_env = scenario_environment(
            base_env=env,
            api_port=args.api_port,
            provider_port=args.provider_port,
            git_host_port=args.git_host_port,
            mcp_port=args.mcp_port,
            base_url=base_url,
            frontend_port=args.frontend_port,
            owner_username=owner_username,
            owner_password=OWNER_PASSWORD,
            sandbox_root=sandbox_root,
        )
        code = run_scenario(scenario_env)
    except ScenarioError as exc:
        print(f"сценарий не выполнен: {exc}")
        return 1
    finally:
        stop_services(services)

    if code != 0:
        print(f"ПОЛНЫЙ СЦЕНАРИЙ НЕ ПРОЙДЕН: код {code}")
        return code
    print("Полный сценарий пройден")
    return 0


if __name__ == "__main__":
    sys.exit(main())
