"""Конфигурация проверяется до старта процесса: production, мастер-ключ и настройки рантайма."""

from __future__ import annotations

import base64

import pytest
from app.core.config import (
    DEFAULT_DATABASE_URL,
    ConfigurationError,
    Settings,
    validate_settings,
)
from pydantic import ValidationError

CUSTOM_DATABASE_URL = "postgresql+asyncpg://berry:strong-password@db:5432/berry"
MASTER_KEY = bytes(range(32)).hex()


def default_settings() -> Settings:
    """Настройки без файлов окружения.

    Проверки значений по умолчанию не должны зависеть от локального .env:
    в нём заданы пути песочницы и провайдеров, из-за чего тест дефолтов
    ломался на машине разработчика, хотя в CI проходил.
    """

    return Settings(_env_file=None)


def test_development_defaults_are_allowed() -> None:
    validate_settings(Settings(environment="development"))


def test_production_requires_secure_session_cookie() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=False,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_docker_mode="rootless",
        sandbox_uid=1000,
        sandbox_gid=1000,
    )

    with pytest.raises(ConfigurationError, match="BERRY_SESSION_COOKIE_SECURE"):
        validate_settings(settings)


def test_production_rejects_default_database_credentials() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=DEFAULT_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_docker_mode="rootless",
        sandbox_uid=1000,
        sandbox_gid=1000,
    )

    with pytest.raises(ConfigurationError, match="BERRY_DATABASE_URL"):
        validate_settings(settings)


def test_production_requires_master_key() -> None:
    # Явный None перекрывает BERRY_MASTER_KEY из окружения тестов.
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=None,
        sandbox_docker_mode="rootless",
        sandbox_uid=1000,
        sandbox_gid=1000,
    )

    with pytest.raises(ConfigurationError, match="BERRY_MASTER_KEY"):
        validate_settings(settings)


def test_production_with_secure_settings_is_allowed() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=1000,
        sandbox_gid=1000,
        sandbox_docker_mode="rootless",
    )

    validate_settings(settings)


def test_malformed_master_key_is_rejected_in_any_environment() -> None:
    settings = Settings(environment="development", master_key="not-a-key")

    with pytest.raises(ConfigurationError, match="BERRY_MASTER_KEY"):
        validate_settings(settings)


def test_master_key_in_base64_is_accepted() -> None:
    settings = Settings(
        environment="development",
        master_key=base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
    )

    validate_settings(settings)


def test_agent_runtime_defaults_match_design() -> None:
    settings = default_settings()

    assert settings.agent_compaction_threshold == 0.8
    assert settings.agent_compaction_keep_messages == 6
    assert settings.agent_stream_retention_hours == 24
    assert settings.agent_max_concurrent_turns == 4
    assert settings.agent_allow_private_provider_urls is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"agent_compaction_threshold": 0.0},
        {"agent_compaction_threshold": 1.5},
        {"agent_compaction_keep_messages": 0},
        {"agent_max_concurrent_turns": 0},
        {"agent_stream_retention_hours": 0},
        {"agent_provider_timeout_seconds": 0.0},
        {"agent_turn_timeout_seconds": -1.0},
    ],
)
def test_agent_runtime_settings_out_of_range_are_rejected(
    overrides: dict[str, float],
) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]


def test_phase_three_defaults_match_design() -> None:
    settings = default_settings()

    assert settings.agent_max_tool_iterations == 20
    assert settings.agent_approval_timeout_seconds == 600
    assert settings.agent_approval_poll_seconds == 1.0
    assert settings.agent_subagent_max_iterations == 10
    assert settings.tool_result_max_bytes == 65536
    assert settings.sandbox_root == ".berry-sandbox"
    assert settings.sandbox_host_root is None
    assert settings.sandbox_image == "mcr.microsoft.com/playwright:v1.50.1-noble"
    assert settings.sandbox_memory == "1g"
    assert settings.sandbox_cpus == "1"
    assert settings.sandbox_pids_limit == 256
    assert settings.sandbox_exec_timeout_seconds == 120
    assert settings.sandbox_output_max_bytes == 65536
    assert settings.sandbox_mcp_uid == 65534
    assert settings.sandbox_uid is None
    assert settings.sandbox_gid is None
    assert settings.sandbox_orphan_hours == 6
    assert settings.git_api_base_url == "https://api.github.com"
    assert settings.git_author_name == "berry-agent"
    assert settings.git_author_email == "berry-agent@localhost"
    assert settings.git_allow_local_repos is False
    assert settings.mcp_timeout_seconds == 30
    assert settings.mcp_result_max_bytes == 65536


def test_office_defaults_match_design() -> None:
    settings = default_settings()

    assert settings.office_max_steps_per_task == 20
    assert settings.office_question_timeout_seconds == 600
    assert settings.office_question_poll_seconds == 1.0
    assert settings.office_acceptance_timeout_seconds == 3600


def test_surface_defaults_match_design() -> None:
    settings = default_settings()

    assert settings.surface_artifact_max_bytes == 65536
    assert settings.surface_queue_limit == 100


@pytest.mark.parametrize(
    "overrides",
    [
        {"office_max_steps_per_task": 0},
        {"office_question_timeout_seconds": 0},
        {"office_question_poll_seconds": 0.0},
        {"office_acceptance_timeout_seconds": 0},
    ],
)
def test_office_settings_out_of_range_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]


def test_workflow_defaults_match_design() -> None:
    settings = default_settings()

    assert settings.workflow_budget_cost_usd == 5.0
    assert settings.workflow_budget_tokens == 2_000_000
    assert settings.workflow_max_iterations == 50
    assert settings.workflow_max_rework == 5
    assert settings.workflow_max_nodes == 20
    assert settings.workflow_node_timeout_seconds == 1800
    assert settings.workflow_lease_seconds == 60
    assert settings.workflow_heartbeat_seconds == 15
    assert settings.workflow_max_attempts == 3
    assert settings.workflow_breaker_threshold == 3
    assert settings.workflow_plan_approval_timeout_seconds == 3600


@pytest.mark.parametrize(
    "overrides",
    [
        {"workflow_budget_cost_usd": 0.0},
        {"workflow_budget_tokens": 0},
        {"workflow_max_iterations": 0},
        {"workflow_max_rework": 0},
        {"workflow_max_nodes": 0},
        {"workflow_node_timeout_seconds": 0},
        {"workflow_lease_seconds": 0},
        {"workflow_heartbeat_seconds": 0},
        {"workflow_max_attempts": 0},
        {"workflow_breaker_threshold": 0},
        {"workflow_plan_approval_timeout_seconds": 0},
    ],
)
def test_workflow_settings_out_of_range_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "overrides",
    [
        {"surface_artifact_max_bytes": 0},
        {"surface_queue_limit": 0},
    ],
)
def test_surface_settings_out_of_range_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]


def test_production_rejects_local_repositories() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        git_allow_local_repos=True,
        sandbox_docker_mode="rootless",
        sandbox_uid=1000,
        sandbox_gid=1000,
    )

    with pytest.raises(ConfigurationError, match="BERRY_GIT_ALLOW_LOCAL_REPOS"):
        validate_settings(settings)


def test_local_repositories_are_allowed_outside_production() -> None:
    validate_settings(Settings(environment="development", git_allow_local_repos=True))


def test_production_rejects_private_provider_urls() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        agent_allow_private_provider_urls=True,
        sandbox_docker_mode="rootless",
        sandbox_uid=1000,
        sandbox_gid=1000,
    )

    with pytest.raises(ConfigurationError, match="BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS"):
        validate_settings(settings)


def test_private_provider_urls_are_allowed_outside_production() -> None:
    validate_settings(Settings(environment="development", agent_allow_private_provider_urls=True))


@pytest.mark.parametrize(
    "overrides",
    [
        {"sandbox_uid": 0, "sandbox_gid": 1000},
        {"sandbox_uid": 1000, "sandbox_gid": 0},
    ],
)
def test_production_rejects_root_sandbox_identity(overrides: dict[str, int]) -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        **overrides,  # type: ignore[arg-type]
    )

    with pytest.raises(ConfigurationError, match="не должны быть 0 в production"):
        validate_settings(settings)


def test_production_requires_explicit_sandbox_identity() -> None:
    """Без явных uid и gid действует запасной источник — владелец каталога песочниц."""

    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=None,
        sandbox_gid=None,
    )

    with pytest.raises(
        ConfigurationError, match="BERRY_SANDBOX_UID и BERRY_SANDBOX_GID обязательны"
    ):
        validate_settings(settings)


def test_production_allows_explicit_non_root_sandbox_identity() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=1000,
        sandbox_gid=1000,
        sandbox_docker_mode="rootless",
    )

    validate_settings(settings)


def test_sandbox_identity_is_allowed_outside_production() -> None:
    validate_settings(Settings(environment="development", sandbox_uid=0, sandbox_gid=0))


@pytest.mark.parametrize(
    "overrides",
    [{"sandbox_uid": 1000}, {"sandbox_gid": 1000}],
)
def test_sandbox_identity_requires_both_settings(overrides: dict[str, int]) -> None:
    """Задана только одна настройка — конфигурация отклоняется в любом окружении."""

    settings = Settings(environment="development", **overrides)  # type: ignore[arg-type]

    with pytest.raises(ConfigurationError, match="BERRY_SANDBOX_UID и BERRY_SANDBOX_GID"):
        validate_settings(settings)


def test_sandbox_identity_set_together_is_allowed() -> None:
    validate_settings(Settings(environment="development", sandbox_uid=1000, sandbox_gid=1000))


@pytest.mark.parametrize(
    "overrides",
    [
        {"agent_max_tool_iterations": 0},
        {"agent_approval_timeout_seconds": 0},
        {"agent_approval_poll_seconds": 0.0},
        {"agent_subagent_max_iterations": 0},
        {"tool_result_max_bytes": 0},
        {"sandbox_pids_limit": 0},
        {"sandbox_exec_timeout_seconds": 0},
        {"sandbox_output_max_bytes": 0},
        {"sandbox_mcp_uid": 0},
        {"sandbox_orphan_hours": 0},
        {"mcp_timeout_seconds": 0},
        {"mcp_result_max_bytes": 0},
    ],
)
def test_phase_three_settings_out_of_range_are_rejected(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]


def test_sandbox_docker_mode_defaults_match_design() -> None:
    """Режим демона песочницы по умолчанию — корневой сокет хоста (D2)."""

    settings = default_settings()

    assert settings.sandbox_docker_mode == "local_rootful"
    assert settings.sandbox_docker_host is None
    assert settings.sandbox_docker_cert_path is None


def test_unknown_sandbox_docker_mode_is_rejected() -> None:
    """Режим вне перечня — отказ конфигурации с перечнем допустимых значений (D2)."""

    settings = Settings(environment="development", sandbox_docker_mode="dockerd")

    with pytest.raises(ConfigurationError, match="BERRY_SANDBOX_DOCKER_MODE"):
        validate_settings(settings)


def test_unknown_sandbox_docker_mode_lists_allowed_values() -> None:
    """В тексте отказа перечислены допустимые режимы (D2)."""

    settings = Settings(environment="development", sandbox_docker_mode="dockerd")

    with pytest.raises(ConfigurationError, match="rootless"):
        validate_settings(settings)


def test_production_rejects_local_rootful_mode() -> None:
    """Корневой сокет хоста в production запрещён (D4)."""

    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=1000,
        sandbox_gid=1000,
        sandbox_docker_mode="local_rootful",
    )

    with pytest.raises(ConfigurationError, match="local_rootful не допускается в production"):
        validate_settings(settings)


def test_production_rejects_proxy_mode() -> None:
    """Режим прокси допустим только в разработке (D4)."""

    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=1000,
        sandbox_gid=1000,
        sandbox_docker_mode="proxy",
    )

    with pytest.raises(ConfigurationError, match="proxy не допускается в production"):
        validate_settings(settings)


@pytest.mark.parametrize("mode", ["rootless", "remote"])
def test_production_allows_rootless_and_remote_modes(mode: str) -> None:
    """В production разрешены только rootless и remote (D4, 10.1 TLS для remote)."""

    kwargs: dict[str, object] = {}
    if mode == "remote":
        kwargs["sandbox_docker_host"] = "tcp://sandbox-host.internal:2376"
        kwargs["sandbox_docker_cert_path"] = "/etc/berry/docker-certs"
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
        sandbox_uid=1000,
        sandbox_gid=1000,
        sandbox_docker_mode=mode,
        **kwargs,  # type: ignore[arg-type]
    )

    validate_settings(settings)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sandbox_uid": 0, "sandbox_gid": 1000},
        {"sandbox_uid": 1000, "sandbox_gid": 0},
    ],
)
def test_rootless_mode_rejects_root_agent_identity(overrides: dict[str, int]) -> None:
    """В режиме rootless код агента в песочнице не должен работать от root (D5)."""

    settings = Settings(
        environment="development",
        sandbox_docker_mode="rootless",
        **overrides,  # type: ignore[arg-type]
    )

    with pytest.raises(ConfigurationError, match="не должны быть 0 в режиме rootless"):
        validate_settings(settings)


def test_rootless_mode_requires_explicit_agent_identity() -> None:
    """Без явных uid и gid действует запасной владелец каталога песочниц (D5)."""

    settings = Settings(environment="development", sandbox_docker_mode="rootless")

    with pytest.raises(ConfigurationError, match="обязательны в режиме rootless"):
        validate_settings(settings)


@pytest.mark.parametrize("mode", ["local_rootful", "remote", "proxy"])
def test_root_agent_identity_is_allowed_outside_rootless_mode(mode: str) -> None:
    """Запрет uid 0 относится к профилю rootless, а не к остальным режимам (D5)."""

    settings = Settings(
        environment="development",
        sandbox_docker_mode=mode,
        sandbox_uid=0,
        sandbox_gid=0,
    )

    validate_settings(settings)
