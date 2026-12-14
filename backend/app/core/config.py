"""Конфигурация приложения. Все переменные окружения читаются с префиксом `BERRY_`."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DATABASE_URL = "postgresql+asyncpg://berry:berry@localhost:5433/berry"

# Режимы запуска демона песочницы (D2): способ доступа к демону — конфигурация.
SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL = "local_rootful"
SANDBOX_DOCKER_MODE_ROOTLESS = "rootless"
SANDBOX_DOCKER_MODE_REMOTE = "remote"
SANDBOX_DOCKER_MODE_PROXY = "proxy"
SANDBOX_DOCKER_MODES: tuple[str, ...] = (
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SANDBOX_DOCKER_MODE_ROOTLESS,
    SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_PROXY,
)


class ConfigurationError(RuntimeError):
    """Конфигурация непригодна для запуска в выбранном окружении."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BERRY_",
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"

    # Postgres — единственный источник истины (состояние, event log, очередь).
    database_url: str = DEFAULT_DATABASE_URL
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = Field(default=1800, ge=60)
    db_command_timeout_seconds: float = Field(default=30.0, gt=0)
    db_statement_timeout_ms: int = Field(default=30000, ge=1000)
    db_lock_timeout_ms: int = Field(default=5000, ge=500)
    db_idle_in_transaction_timeout_ms: int = Field(default=15000, ge=1000)
    db_echo: bool = False

    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # Сессии и CSRF.
    session_cookie_name: str = "berry_session"
    csrf_cookie_name: str = "berry_csrf"
    session_ttl_seconds: int = 60 * 60 * 24 * 14
    session_cookie_secure: bool = False

    # Обратный прокси: заголовок X-Forwarded-For учитывается только при явном доверии,
    # IP извлекается с правого края на глубине trusted_proxy_hops.
    trust_proxy_headers: bool = False
    trusted_proxy_hops: int = Field(default=1, ge=1)

    # Защита входа: три корзины (username+ip, ip, username).
    login_rate_limit_attempts: int = 5
    login_ip_rate_limit_attempts: int = Field(default=20, ge=1)
    login_user_rate_limit_attempts: int = Field(default=10, ge=1)
    login_rate_limit_window_seconds: int = 300
    login_lockout_seconds: int = 900

    # Приглашения и токены.
    invite_ttl_seconds: int = 60 * 60 * 72
    pat_default_ttl_seconds: int = 60 * 60 * 24 * 90
    pat_max_ttl_seconds: int = Field(default=60 * 60 * 24 * 365, ge=60)

    # Секреты at rest: связка мастер-ключей v2 (`kid:key,...`) и legacy `BERRY_MASTER_KEY`.
    master_key: str | None = None
    master_keys: str | None = None

    # Agent runtime: вызовы моделей, ходы, поток и компактизация контекста.
    agent_provider_timeout_seconds: float = Field(default=60.0, gt=0)
    agent_provider_connect_timeout_seconds: float = Field(default=10.0, gt=0)
    agent_provider_write_timeout_seconds: float = Field(default=30.0, gt=0)
    agent_provider_max_retries: int = Field(default=2, ge=0, le=5)
    agent_turn_timeout_seconds: float = Field(default=600.0, gt=0)
    agent_compaction_threshold: float = Field(default=0.8, gt=0, le=1)
    agent_compaction_keep_messages: int = Field(default=6, ge=1)
    agent_stream_retention_hours: int = Field(default=24, ge=1)
    agent_stream_batch_ms: int = Field(default=75, ge=0, le=5000)
    agent_max_concurrent_turns: int = Field(default=4, ge=1)
    # Предел ходов, ожидающих решения человека: они не занимают слот активного пула (D8).
    agent_max_concurrent_waiting_turns: int = Field(default=16, ge=1)
    # Приватные, loopback и link-local адреса провайдеров (Ollama, vLLM в локальной сети)
    # запрещены по умолчанию: адрес задаёт пользователь, а запрос делает сервер (D9).
    agent_allow_private_provider_urls: bool = False

    # Phase 3: многошаговый ход, тулзы и ожидание подтверждения (D1, D4).
    agent_max_tool_iterations: int = Field(default=20, ge=1)
    agent_approval_timeout_seconds: int = Field(default=600, ge=1)
    agent_approval_poll_seconds: float = Field(default=1.0, gt=0)
    agent_subagent_max_iterations: int = Field(default=10, ge=1)
    agent_subagent_timeout_seconds: float = Field(default=180.0, gt=0)
    tool_result_max_bytes: int = Field(default=65536, ge=1)

    # Песочница: контейнер на ход и рабочая копия репозитория (D5, D6, D18).
    # sandbox_root — путь внутри окружения воркера, sandbox_host_root — путь на хосте,
    # если воркер исполняется в контейнере и каталог песочниц смонтирован.
    sandbox_root: str = ".berry-sandbox"
    sandbox_host_root: str | None = None
    sandbox_image: str = "mcr.microsoft.com/playwright:v1.50.1-noble"
    sandbox_memory: str = "1g"
    sandbox_cpus: str = "1"
    sandbox_pids_limit: int = Field(default=256, ge=1)
    sandbox_nofile_limit: int = Field(default=1024, ge=64)
    sandbox_tmpfs_size_mb: int = Field(default=256, ge=16)
    sandbox_disk_quota_mb: int = Field(default=4096, ge=64)
    sandbox_exec_timeout_seconds: int = Field(default=120, ge=1)
    sandbox_output_max_bytes: int = Field(default=65536, ge=1)
    sandbox_mcp_uid: int = Field(default=65534, ge=1)
    # Berry Egress Proxy для stdio MCP (`egress_proxy`), Phase 1 сборок и хостового git (v2, D4/D6).
    sandbox_egress_proxy_url: str | None = None
    sandbox_egress_network: str = "berry-egress-net"
    # Каталог с предсобранными статическими бинарниками `berry-sandbox-agent` (v2, D4).
    sandbox_agent_bin_dir: str | None = None
    # uid и gid процесса кода агента в контейнере: без них берётся владелец каталога
    # песочниц, который в типовой развёртке оказывается root (D5).
    sandbox_uid: int | None = None
    sandbox_gid: int | None = None
    sandbox_orphan_hours: int = Field(default=6, ge=1)
    # Режим запуска демона песочницы (D2): local_rootful, rootless, remote, proxy.
    # В production запрещены local_rootful и proxy (D4): корневой сокет хоста
    # равносилен root на хосте, а прокси не ограничивает привилегии демона.
    sandbox_docker_mode: str = SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL
    # Адрес демона: путь сокета или tcp-адрес с TLS. Без него берётся адрес
    # режима по умолчанию: в режиме rootless — пользовательский сокет.
    sandbox_docker_host: str | None = None
    # Каталог сертификатов TLS демона: ca.pem, cert.pem и key.pem.
    sandbox_docker_cert_path: str | None = None
    # Git: провайдеры GitHub/GitLab/Gitea, базовый адрес и потоковый лимит bundle (v2, D5).
    git_api_base_url: str = "https://api.github.com"
    git_author_name: str = "berry-agent"
    git_author_email: str = "berry-agent@localhost"
    git_max_bundle_bytes: int = Field(default=256 * 1024 * 1024, ge=1024 * 1024)
    # Локальные репозитории — только вне production: адрес репозитория задаёт
    # пользователь, а чтение с хоста выполняет сервер.
    git_allow_local_repos: bool = False

    # MCP: клиент и ограничение размера результата (D8).
    mcp_timeout_seconds: int = Field(default=30, ge=1)
    mcp_result_max_bytes: int = Field(default=65536, ge=1)

    # Phase 4: офис — лимит шагов задачи и сроки ожидания человека (D3, D5).
    # Срок вопроса и приёмки дополнительно ограничен дедлайном хода: действует минимум из двух.
    office_max_steps_per_task: int = Field(default=20, ge=1)
    office_question_timeout_seconds: int = Field(default=600, ge=1)
    office_question_poll_seconds: float = Field(default=1.0, gt=0)
    office_acceptance_timeout_seconds: int = Field(default=3600, ge=1)

    # Phase 5: движок workflow — бюджет прогона, лимиты, сроки и lease (D7, D8, D12).
    # План может только снизить лимиты настроек; изменение бюджета человеком публикуется событием.
    workflow_budget_cost_usd: float = Field(default=5.0, gt=0)
    workflow_budget_tokens: int = Field(default=2_000_000, ge=1)
    workflow_max_iterations: int = Field(default=50, ge=1)
    workflow_max_rework: int = Field(default=5, ge=1)
    workflow_max_nodes: int = Field(default=20, ge=1)
    workflow_node_timeout_seconds: int = Field(default=1800, ge=1)
    workflow_lease_seconds: int = Field(default=60, ge=1)
    workflow_heartbeat_seconds: int = Field(default=15, ge=1)
    workflow_max_attempts: int = Field(default=3, ge=1)
    workflow_breaker_threshold: int = Field(default=3, ge=1)
    workflow_plan_approval_timeout_seconds: int = Field(default=3600, ge=1)

    # Phase 7 / v2 D12: Engineering Ops (COO) — анализ, окна, пороги и замкнутый цикл IMP.
    coo_analysis_interval_seconds: int = Field(default=900, ge=60)
    coo_window_days: int = Field(default=7, ge=1)
    coo_baseline_days: int = Field(default=28, ge=1)
    coo_max_lag_events: int = Field(default=100, ge=1)
    coo_min_samples: int = Field(default=10, ge=1)
    coo_stuck_task_seconds: int = Field(default=86400, ge=1)
    coo_stuck_run_seconds: int = Field(default=7200, ge=1)
    coo_cycle_time_factor: float = Field(default=1.5, gt=1.0)
    coo_human_wait_factor: float = Field(default=2.0, gt=0)
    coo_rework_delta: float = Field(default=0.15, gt=0)
    coo_cost_factor: float = Field(default=3.0, gt=0)
    coo_min_cost_floor_usd: float = Field(default=0.5, ge=0.0)
    coo_failure_share: float = Field(default=0.4, gt=0, le=1)
    coo_abs_min_samples: int = Field(default=4, ge=1)
    coo_abs_failure_min_count: int = Field(default=3, ge=1)
    coo_abs_rework_share: float = Field(default=0.5, gt=0, le=1)
    coo_abs_task_cost_usd: float = Field(default=5.0, gt=0)
    coo_abs_human_wait_seconds: int = Field(default=14400, ge=60)
    coo_max_findings_per_imp: int = Field(default=10, ge=1)
    coo_imp_triage_timeout_seconds: int = Field(default=259200, ge=1)
    coo_imp_rejection_cooldown_days: int = Field(default=14, ge=1)
    coo_impact_window_days: int = Field(default=7, ge=1)

    # Phase 6: поверхности — предел содержимого артефакта и размер очереди человека (D7).
    # Содержимое артефакта обрезается до предела, а очередь отдаёт не больше записей,
    # чем этот лимит: иначе ответ поверхности раздувается без границ.
    surface_artifact_max_bytes: int = Field(default=65536, ge=1)
    surface_queue_limit: int = Field(default=100, ge=1)

    # Политика удержания event log.
    event_retention_days: int = 90
    audit_retention_days: int = 365
    # Срок хранения событий класса metrics, из которых строится проекция метрик COO (D10).
    coo_event_retention_days: int = 365

    # Воркер фоновых задач.
    # Если BERRY_WORKER_ID не задан, каждый процесс генерирует уникальный
    # `{hostname}-{pid}-{uuid4[:8]}` для защиты от коллизий lease (D11).
    worker_id: str | None = None
    worker_poll_interval_seconds: float = 0.5
    worker_lease_seconds: int = 60
    worker_heartbeat_seconds: float = Field(default=15.0, gt=0)
    worker_retry_backoff_seconds: int = 5
    worker_default_concurrency: int = Field(default=2, ge=1)
    worker_workflow_concurrency: int = Field(default=4, ge=1)
    worker_shutdown_timeout_seconds: float = Field(default=30.0, gt=0)
    worker_job_retention_days: int = Field(default=7, ge=1)
    # Метрики воркера отдаются отдельным адресом: воркер — отдельный процесс (D8).
    worker_metrics_host: str = "0.0.0.0"
    worker_metrics_port: int = Field(default=9000, ge=1)

    # Трассировка.
    otel_enabled: bool = True
    otel_service_name: str = "berry-api"
    otel_exporter_otlp_endpoint: str | None = None

    # Состояние бэкапа между процессами: процедура пишет файл, а API и воркер читают
    # его перед отдачей /metrics. Без пути метрики бэкапа остаются нулевыми: они
    # выставляются в отдельном процессе процедуры (D13).
    backup_state_path: str | None = None

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


def validate_settings(settings: Settings) -> None:
    """Проверяет, что конфигурация безопасна для окружения.

    В production запуск с cookie без флага Secure, с паролем БД по умолчанию или без
    мастер-ключа шифрования секретов запрещён: процесс не стартует, пока оператор не задаст
    безопасные значения. Заданный мастер-ключ проверяется на формат в любом окружении.
    Локальные репозитории в production запрещены: адрес репозитория задаёт пользователь,
    а чтение с хоста выполняет сервер. Приватные адреса провайдеров и MCP-серверов в
    production запрещены по той же причине, а uid кода агента в песочнице не может быть 0.
    В production uid и gid кода агента в песочнице обязательны: без них действует запасной
    источник — владелец каталога песочниц, а в контейнерном воркере это root. uid и gid
    задаются вместе в любом окружении: заданная только одна настройка оставила бы gid от
    владельца каталога песочниц.

    Режим запуска демона песочницы проверяется в любом окружении: значение вне перечня —
    отказ конфигурации с перечнем допустимых значений, а режим `rootless` требует заданных
    и ненулевых uid и gid кода агента. В production запрещены `local_rootful` и `proxy`:
    корневой сокет хоста равносилен root на хосте, а прокси ограничивает набор методов API,
    но не привилегии демона (D4).
    """

    if settings.master_key is not None:
        from app.core.crypto import parse_master_key

        parse_master_key(settings.master_key)
    if settings.master_keys is not None and settings.master_keys.strip():
        from app.core.crypto import parse_master_keys

        parse_master_keys(settings.master_keys)

    if (settings.sandbox_uid is None) != (settings.sandbox_gid is None):
        raise ConfigurationError(
            "BERRY_SANDBOX_UID и BERRY_SANDBOX_GID задаются вместе: "
            "задайте обе настройки или ни одну"
        )

    if settings.sandbox_docker_mode not in SANDBOX_DOCKER_MODES:
        raise ConfigurationError(
            f"BERRY_SANDBOX_DOCKER_MODE имеет недопустимое значение "
            f"{settings.sandbox_docker_mode!r}: допустимые значения: "
            f"{', '.join(SANDBOX_DOCKER_MODES)}"
        )

    if settings.sandbox_docker_mode == SANDBOX_DOCKER_MODE_ROOTLESS:
        # Профиль rootless: демон работает от пользователя воркера, и код агента
        # в контейнере должен работать от того же пользователя, а не от root (D5).
        if settings.sandbox_uid is None or settings.sandbox_gid is None:
            raise ConfigurationError(
                "BERRY_SANDBOX_UID и BERRY_SANDBOX_GID обязательны в режиме rootless: "
                "код агента в песочнице не должен работать от root"
            )
        if settings.sandbox_uid == 0 or settings.sandbox_gid == 0:
            raise ConfigurationError(
                "BERRY_SANDBOX_UID и BERRY_SANDBOX_GID не должны быть 0 в режиме rootless: "
                "код агента в песочнице не должен работать от root"
            )

    if not settings.is_production:
        return
    problems: list[str] = []
    if settings.master_key is None and not (settings.master_keys and settings.master_keys.strip()):
        problems.append("BERRY_MASTER_KEY или BERRY_MASTER_KEYS обязателен в production")
    if not settings.session_cookie_secure:
        problems.append("BERRY_SESSION_COOKIE_SECURE=true обязателен в production")
    from sqlalchemy.engine import make_url

    try:
        db_url = make_url(settings.database_url)
    except Exception:
        problems.append("BERRY_DATABASE_URL имеет некорректный формат")
    else:
        if db_url.password == "berry" or settings.database_url == DEFAULT_DATABASE_URL:  # noqa: S105
            problems.append("BERRY_DATABASE_URL не должен использовать пароль по умолчанию")
    if settings.git_allow_local_repos:
        problems.append("BERRY_GIT_ALLOW_LOCAL_REPOS не допускается в production")
    if settings.agent_allow_private_provider_urls:
        problems.append(
            "BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS не допускается в production: "
            "настройка открывает доступ к приватным адресам, включая MCP-серверы проекта"
        )
    if settings.sandbox_uid is None or settings.sandbox_gid is None:
        problems.append(
            "BERRY_SANDBOX_UID и BERRY_SANDBOX_GID обязательны в production: "
            "без них uid кода агента берётся у владельца каталога песочниц"
        )
    if settings.sandbox_uid == 0 or settings.sandbox_gid == 0:
        problems.append("BERRY_SANDBOX_UID и BERRY_SANDBOX_GID не должны быть 0 в production")
    if settings.sandbox_docker_mode == SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL:
        problems.append(
            "BERRY_SANDBOX_DOCKER_MODE=local_rootful не допускается в production: "
            "корневой сокет Docker равносилен root на хосте; разрешены rootless и remote"
        )
    if settings.sandbox_docker_mode == SANDBOX_DOCKER_MODE_PROXY:
        problems.append(
            "BERRY_SANDBOX_DOCKER_MODE=proxy не допускается в production: "
            "режим прокси допустим только в разработке"
        )
    if settings.sandbox_docker_mode == SANDBOX_DOCKER_MODE_REMOTE:
        host = (settings.sandbox_docker_host or "").strip()
        if not (host.startswith("tcp://") or host.startswith("https://")):
            problems.append(
                "BERRY_SANDBOX_DOCKER_HOST в режиме remote обязан использовать tcp:// или https://"
            )
        if not (settings.sandbox_docker_cert_path or "").strip():
            problems.append(
                "BERRY_SANDBOX_DOCKER_CERT_PATH обязателен в production для режима remote (TLS)"
            )
    if problems:
        raise ConfigurationError("Небезопасная конфигурация для production: " + "; ".join(problems))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
