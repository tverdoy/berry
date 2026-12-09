"""Unit-тесты эксплуатационных гарантий v2 (10.1–10.3): конфиг, метрики, health, бэкап."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.api.health import readiness
from app.api.health import router as health_router
from app.api.middleware import MAX_CORRELATION_ID_LENGTH, _sanitize_correlation_id
from app.api.transactions import TransactionalRoute
from app.core.config import ConfigurationError, Settings, validate_settings
from app.observability.metrics import (
    record_dead_letter_job,
    record_http_request,
    record_long_running_write_tx,
    render_api_metrics,
    render_worker_metrics,
)
from fastapi import Response
from scripts.backup_restore import (
    BackupError,
    _connection_arguments,
    _format_pgpass_line,
    ensure_distinct_databases,
    pg_target,
)
from scripts.verify_install import check_api_health, check_master_key, check_worker_health


def _prod_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "environment": "production",
        "master_key": "0" * 64,
        "session_cookie_secure": True,
        "database_url": "postgresql+asyncpg://berry_app:strong-secret@db.internal:5432/berry",
        "sandbox_uid": 10001,
        "sandbox_gid": 10001,
        "sandbox_docker_mode": "rootless",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_validate_settings_rejects_default_db_password_on_any_host() -> None:
    s = _prod_settings(database_url="postgresql+asyncpg://berry:berry@prod-db.internal:5432/berry")
    with pytest.raises(ConfigurationError, match="пароль по умолчанию"):
        validate_settings(s)


def test_validate_settings_remote_requires_tls_host_and_cert_path() -> None:
    s_bad_host = _prod_settings(
        sandbox_docker_mode="remote",
        sandbox_docker_host="unix:///var/run/docker.sock",
        sandbox_docker_cert_path="/etc/berry/certs",
    )
    with pytest.raises(ConfigurationError, match="tcp:// или https://"):
        validate_settings(s_bad_host)

    s_no_cert = _prod_settings(
        sandbox_docker_mode="remote",
        sandbox_docker_host="tcp://sandbox-host:2376",
        sandbox_docker_cert_path=None,
    )
    with pytest.raises(ConfigurationError, match="BERRY_SANDBOX_DOCKER_CERT_PATH"):
        validate_settings(s_no_cert)

    s_ok = _prod_settings(
        sandbox_docker_mode="remote",
        sandbox_docker_host="tcp://sandbox-host:2376",
        sandbox_docker_cert_path="/etc/berry/certs",
    )
    validate_settings(s_ok)


def test_health_router_is_not_transactional_and_returns_503_on_db_error() -> None:
    assert health_router.route_class is not TransactionalRoute

    async def _run() -> None:
        resp = Response()
        with patch("app.api.health.get_session_factory", side_effect=RuntimeError("db down")):
            payload = await readiness(resp)
        assert resp.status_code == 503
        assert payload["status"] == "not_ready"

    import asyncio

    asyncio.run(_run())


def test_correlation_id_truncated_to_64_chars() -> None:
    raw = "a" * 100 + "\r\nX-Injected: 1"
    cleaned = _sanitize_correlation_id(raw)
    assert len(cleaned) == MAX_CORRELATION_ID_LENGTH
    assert "\n" not in cleaned
    assert "\r" not in cleaned


def test_split_api_and_worker_metrics_registries() -> None:
    record_http_request(method="GET", path="/api/tasks", status=200, duration=0.01)
    record_dead_letter_job(job_type="agent.run_turn")
    record_long_running_write_tx(12.5)

    api_body, _ = render_api_metrics()
    worker_body, _ = render_worker_metrics()
    api_text = api_body.decode("utf-8")
    worker_text = worker_body.decode("utf-8")

    assert "http_requests_total" in api_text
    assert "worker_dead_letter_jobs_total" not in api_text
    assert "worker_dead_letter_jobs_total" in worker_text
    assert "http_requests_total" not in worker_text
    assert "pg_long_running_write_tx_seconds" in api_text


def test_backup_restore_pgpass_hides_password_from_argv_and_blocks_same_db() -> None:
    url = "postgresql+asyncpg://berry_app:SuperSecretPass!@db.local:5432/berry"
    target = pg_target(url, local_socket=False)
    args = _connection_arguments(target)
    assert "SuperSecretPass!" not in " ".join(args)
    assert "SuperSecretPass!" in _format_pgpass_line(target)

    with pytest.raises(BackupError, match="совпадает с исходной"):
        ensure_distinct_databases(url, url)

    ensure_distinct_databases(url, "postgresql+asyncpg://berry_app:x@db.local:5432/berry_restore")


def test_verify_install_checks_master_keys_and_live_endpoints() -> None:
    s = Settings(master_keys="k1:" + "a" * 64)
    assert check_master_key(s).ok

    async def _run() -> None:
        mock_ok = httpx.Response(200, text="http_requests_total 1\n")
        with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=mock_ok)):
            api_res = await check_api_health("http://127.0.0.1:8000")
            worker_res = await check_worker_health("http://127.0.0.1:9000")
        assert api_res.ok
        assert worker_res.ok

    import asyncio

    asyncio.run(_run())


def test_compose_split_files_and_dockerfiles_exist() -> None:
    root = Path(__file__).resolve().parents[3]
    for rel in (
        "deploy/compose.base.yaml",
        "deploy/compose.dev.yaml",
        "deploy/compose.prod.yaml",
        "deploy/compose.yaml",
        "frontend/Dockerfile",
        "frontend/nginx.conf",
        "backend/Dockerfile",
    ):
        assert (root / rel).exists(), f"missing {rel}"
    nginx = (root / "frontend/nginx.conf").read_text(encoding="utf-8")
    assert "location = /metrics" in nginx
    assert "return 403" in nginx
