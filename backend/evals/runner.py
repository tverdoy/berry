"""Точка входа eval-набора: `uv run python -m evals.runner` (из backend/).

Прогон поднимает фиктивный провайдер (или берёт реальный из переменных окружения),
создаёт workspace и проект, прогоняет сценарии из `evals.cases` и печатает отчёт.
Код возврата 1, если хотя бы один сценарий не прошёл.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
import time
import traceback
import uuid
from collections.abc import Sequence

import uvicorn
from scripts.fake_mcp_server import create_app as create_mcp_app
from scripts.fake_provider import DEFAULT_API_KEY, create_app

from evals.cases import CASES, Case
from evals.harness import EVAL_MCP_TOKEN, Harness, ProviderProfile


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _start_fake_provider() -> tuple[uvicorn.Server, asyncio.Task[None], str]:
    """Поднимает фиктивный провайдер на свободном порту."""

    port = _free_port()
    config = uvicorn.Config(
        create_app(),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    return server, task, f"http://127.0.0.1:{port}/v1"


async def _start_fake_mcp() -> tuple[uvicorn.Server, asyncio.Task[None], str]:
    """Поднимает фиктивный MCP-сервер на свободном порту: адрес точки входа JSON-RPC."""

    port = _free_port()
    config = uvicorn.Config(
        create_mcp_app(token=EVAL_MCP_TOKEN),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    return server, task, f"http://127.0.0.1:{port}/mcp"


def _real_profile() -> ProviderProfile:
    """Провайдер из переменных окружения: ключи не попадают в вывод."""

    base_url = os.environ.get("BERRY_EVAL_BASE_URL")
    api_key = os.environ.get("BERRY_EVAL_API_KEY")
    model_id = os.environ.get("BERRY_EVAL_MODEL")
    if not base_url or not api_key or not model_id:
        raise SystemExit(
            "Для реального провайдера задайте BERRY_EVAL_BASE_URL, BERRY_EVAL_API_KEY "
            "и BERRY_EVAL_MODEL"
        )
    return ProviderProfile(
        base_url=base_url,
        api_key=api_key,
        provider_type=os.environ.get("BERRY_EVAL_PROVIDER_TYPE", "openai_compatible"),
        model_id=model_id,
        fallback_model_id=os.environ.get("BERRY_EVAL_FALLBACK_MODEL"),
        fake=False,
    )


async def _run_case(harness: Harness, case: Case) -> float:
    """Готовит данные сценария, прогоняет его и убирает за собой."""

    from app.core.context import Actor, context_scope

    await harness.setup()
    if harness.workspace_id is None:
        raise RuntimeError("Не удалось создать workspace прогона")
    started = time.monotonic()
    try:
        with context_scope(
            correlation_id=str(uuid.uuid4()),
            workspace_id=str(harness.workspace_id),
            actor=Actor(type="system", id="eval"),
        ):
            await case.check(harness)
    finally:
        await harness.cleanup()
    return time.monotonic() - started


async def _run_cases(harness: Harness, cases: Sequence[Case]) -> int:
    """Прогоняет сценарии и возвращает число не пройденных."""

    failures = 0
    for case in cases:
        if case.fake_only and not harness.profile.fake:
            print(f"— {case.name}: пропущен, нужен фиктивный провайдер")
            continue
        try:
            duration = await _run_case(harness, case)
        except AssertionError as exc:
            failures += 1
            print(f"✗ {case.name}: {exc or 'инвариант нарушен'}")
        except Exception as exc:
            failures += 1
            print(f"✗ {case.name}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
        else:
            print(f"✓ {case.name} ({duration:.2f} с) — {case.description}")
    return failures


async def _run(profile: ProviderProfile, cases: Sequence[Case]) -> int:
    """Прогоняет сценарии: у каждого свой workspace, данные удаляются после него."""

    return await _run_cases(Harness(profile=profile), cases)


def main() -> int:
    """Разбор аргументов, запуск прогона и код возврата."""

    from app.bootstrap import ensure_bootstrapped
    from app.core.config import get_settings
    from app.core.logging import configure_logging

    parser = argparse.ArgumentParser(description="Eval-набор рантайма агента")
    parser.add_argument("--provider", choices=("fake", "real"), default="fake")
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        help="прогнать только указанные сценарии (можно повторять)",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings)
    ensure_bootstrapped()
    if settings.master_key is None:
        print(
            "BERRY_MASTER_KEY не задан: без него ключи провайдеров не шифруются",
            file=sys.stderr,
        )
        return 2

    selected = set(args.cases or [])
    unknown = selected - {case.name for case in CASES}
    if unknown:
        print(f"Неизвестные сценарии: {sorted(unknown)}", file=sys.stderr)
        return 2
    cases = [case for case in CASES if not selected or case.name in selected]

    async def run() -> int:
        servers: list[tuple[uvicorn.Server, asyncio.Task[None]]] = []
        if args.provider == "fake":
            provider_server, provider_task, base_url = await _start_fake_provider()
            servers.append((provider_server, provider_task))
            mcp_server, mcp_task, mcp_url = await _start_fake_mcp()
            servers.append((mcp_server, mcp_task))
            profile = ProviderProfile(
                base_url=base_url,
                api_key=DEFAULT_API_KEY,
                fake=True,
                mcp_url=mcp_url,
            )
            print(f"eval: фиктивный провайдер {base_url}, сценариев: {len(cases)}")
        else:
            profile = _real_profile()
            print(f"eval: реальный провайдер {profile.base_url}, модель {profile.model_id}")
        try:
            return await _run(profile, cases)
        finally:
            for server, task in servers:
                server.should_exit = True
                await task

    failures = asyncio.run(run())
    if failures:
        print(f"Итог: не пройдено сценариев: {failures}")
        return 1
    print("Итог: все сценарии пройдены")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
