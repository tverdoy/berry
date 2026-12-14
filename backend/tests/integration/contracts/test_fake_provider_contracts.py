"""Контрактные тесты на фиктивном провайдере (перенос fake_only eval-кейсов, 10.5).

Каждый из 19 детерминированных `fake_only` сценариев запускается как отдельный
параметризованный integration-тест pytest против локального `fake_provider` и `fake_mcp`.
"""

from __future__ import annotations

import asyncio
import os
import socket
import uuid

import pytest
import uvicorn
from app.core.config import get_settings
from app.core.context import Actor, context_scope

_EVAL_ENV_KEYS = (
    "BERRY_ENVIRONMENT",
    "BERRY_LOG_LEVEL",
    "BERRY_OTEL_ENABLED",
    "BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS",
)
_SAVED_ENV = {k: os.environ.get(k) for k in _EVAL_ENV_KEYS}
try:
    from evals.cases import CONTRACT_CASES, Case
    from evals.harness import EVAL_MCP_TOKEN, Harness, ProviderProfile
finally:
    for _k, _v in _SAVED_ENV.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    get_settings.cache_clear()

from scripts.fake_mcp_server import create_app as create_mcp_app  # noqa: E402
from scripts.fake_provider import DEFAULT_API_KEY, create_app  # noqa: E402

pytestmark = pytest.mark.asyncio


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize("case", CONTRACT_CASES, ids=[c.name for c in CONTRACT_CASES])
async def test_fake_provider_contract(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """Контрактный прогон сценария против строгого fake_provider."""

    monkeypatch.setenv("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS", "true")
    get_settings.cache_clear()

    async def _resolve_loopback(host: str) -> list[str]:
        if host in ("127.0.0.1", "localhost", "::1"):
            return ["127.0.0.1"]
        return ["93.184.216.34"]

    monkeypatch.setattr("app.agent.urls.resolve_host", _resolve_loopback)

    provider_port = _free_port()
    mcp_port = _free_port()
    provider_server = uvicorn.Server(
        uvicorn.Config(
            create_app(strict_schema=True),
            host="127.0.0.1",
            port=provider_port,
            log_level="warning",
            lifespan="off",
        )
    )
    mcp_server = uvicorn.Server(
        uvicorn.Config(
            create_mcp_app(token=EVAL_MCP_TOKEN),
            host="127.0.0.1",
            port=mcp_port,
            log_level="warning",
            lifespan="off",
        )
    )
    provider_task = asyncio.create_task(provider_server.serve())
    mcp_task = asyncio.create_task(mcp_server.serve())
    try:
        while not (provider_server.started and mcp_server.started):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        profile = ProviderProfile(
            base_url=f"http://127.0.0.1:{provider_port}/v1",
            api_key=DEFAULT_API_KEY,
            provider_type="openai_compatible",
            model_id="fake-gpt",
            fallback_model_id=None,
            fake=True,
            mcp_url=f"http://127.0.0.1:{mcp_port}/mcp",
        )
        harness = Harness(profile)
        await harness.setup()
        assert harness.workspace_id is not None
        try:
            with context_scope(
                correlation_id=str(uuid.uuid4()),
                workspace_id=str(harness.workspace_id),
                actor=Actor(type="system", id="contract-test"),
            ):
                await case.check(harness)
        finally:
            await harness.cleanup()
    finally:
        provider_server.should_exit = True
        mcp_server.should_exit = True
        await asyncio.gather(provider_task, mcp_task, return_exceptions=True)
