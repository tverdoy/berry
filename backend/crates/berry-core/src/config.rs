//! Конфигурация `berry` из переменных окружения `BERRY_*` и валидация production-ограничений.

use std::env;
use std::fmt;

use serde::Deserialize;
use url::Url;

use crate::crypto::CryptoKeyring;
use crate::errors::{AppError, Result};
use crate::redaction::{MASK, redact_str};

/// Дефолтная строка подключения PostgreSQL для локальной разработки.
pub const DEFAULT_DATABASE_URL: &str = "postgresql://berry:berry@localhost:5433/berry";

/// Полная конфигурация серверного стека `berry`.
///
/// Не реализует `Serialize` и редактирует секретные поля в `Debug`, чтобы ключи шифрования
/// и строки подключения БД не могли утечь в логи или ответы API.
#[derive(Clone, Deserialize)]
pub struct Settings {
    // Общие и HTTP
    pub environment: String,
    pub log_level: String,
    pub log_format: String,
    pub api_host: String,
    pub api_port: u16,
    pub cors_origins: Vec<String>,

    // PostgreSQL
    pub database_url: String,
    pub retention_database_url: Option<String>,
    pub db_pool_size: u32,
    pub db_max_overflow: u32,
    pub db_pool_recycle_seconds: u64,
    pub db_command_timeout_seconds: f64,
    pub db_statement_timeout_ms: u64,
    pub db_lock_timeout_ms: u64,
    pub db_idle_in_transaction_timeout_ms: u64,
    pub db_echo: bool,

    // Auth, Sessions, Proxy, Rate Limit, Crypto
    pub session_cookie_name: String,
    pub csrf_cookie_name: String,
    pub session_ttl_seconds: i64,
    pub session_cookie_secure: bool,
    pub trust_proxy_headers: bool,
    pub trusted_proxy_hops: usize,
    pub login_rate_limit_attempts: i64,
    pub login_ip_rate_limit_attempts: i64,
    pub login_user_rate_limit_attempts: i64,
    pub login_rate_limit_window_seconds: i64,
    pub login_lockout_seconds: i64,
    pub invite_ttl_seconds: i64,
    pub pat_default_ttl_seconds: i64,
    pub pat_max_ttl_seconds: i64,
    pub master_key: Option<String>,
    pub master_keys: Option<String>,

    // Agent Runtime & Tools
    pub agent_provider_timeout_seconds: f64,
    pub agent_provider_connect_timeout_seconds: f64,
    pub agent_provider_write_timeout_seconds: f64,
    pub agent_provider_max_retries: usize,
    pub agent_turn_timeout_seconds: f64,
    pub agent_compaction_threshold: f64,
    pub agent_compaction_keep_messages: usize,
    pub agent_stream_retention_hours: i64,
    pub agent_stream_batch_ms: u64,
    pub agent_max_concurrent_turns: usize,
    pub agent_max_concurrent_waiting_turns: usize,
    pub agent_allow_private_provider_urls: bool,
    pub agent_max_tool_iterations: usize,
    pub agent_approval_timeout_seconds: i64,
    pub agent_approval_poll_seconds: f64,
    pub agent_subagent_max_iterations: usize,
    pub agent_subagent_timeout_seconds: f64,
    pub tool_result_max_bytes: usize,

    // Sandbox, Git, MCP
    pub sandbox_root: String,
    pub sandbox_host_root: Option<String>,
    pub sandbox_image: String,
    pub sandbox_memory: String,
    pub sandbox_cpus: String,
    pub sandbox_pids_limit: u32,
    pub sandbox_nofile_limit: u32,
    pub sandbox_tmpfs_size_mb: u32,
    pub sandbox_disk_quota_mb: u32,
    pub sandbox_exec_timeout_seconds: u64,
    pub sandbox_output_max_bytes: usize,
    pub sandbox_mcp_uid: u32,
    pub sandbox_egress_proxy_url: Option<String>,
    pub sandbox_egress_proxy_policy_secret: Option<String>,
    pub sandbox_egress_network: String,
    pub sandbox_agent_bin_dir: Option<String>,
    pub sandbox_uid: Option<u32>,
    pub sandbox_gid: Option<u32>,
    pub sandbox_orphan_hours: i64,
    pub sandbox_docker_mode: String,
    pub sandbox_docker_host: Option<String>,
    pub sandbox_docker_cert_path: Option<String>,
    pub git_api_base_url: String,
    pub git_author_name: String,
    pub git_author_email: String,
    pub git_max_bundle_bytes: usize,
    pub git_allow_local_repos: bool,
    pub mcp_timeout_seconds: u64,
    pub mcp_result_max_bytes: usize,

    // Office, Workflow, COO, Surfaces
    pub office_max_steps_per_task: usize,
    pub office_question_timeout_seconds: i64,
    pub office_question_poll_seconds: f64,
    pub office_acceptance_timeout_seconds: i64,
    pub workflow_budget_cost_usd: f64,
    pub workflow_budget_tokens: i64,
    pub workflow_max_iterations: i32,
    pub workflow_max_rework: i32,
    pub workflow_max_nodes: usize,
    pub workflow_node_timeout_seconds: i64,
    pub workflow_lease_seconds: i64,
    pub workflow_heartbeat_seconds: i64,
    pub workflow_max_attempts: i32,
    pub workflow_breaker_threshold: i32,
    pub workflow_plan_approval_timeout_seconds: i64,
    pub coo_analysis_interval_seconds: u64,
    pub coo_window_days: i64,
    pub coo_baseline_days: i64,
    pub coo_max_lag_events: i64,
    pub coo_min_samples: i64,
    pub coo_stuck_task_seconds: i64,
    pub coo_stuck_run_seconds: i64,
    pub coo_cycle_time_factor: f64,
    pub coo_human_wait_factor: f64,
    pub coo_rework_delta: f64,
    pub coo_cost_factor: f64,
    pub coo_min_cost_floor_usd: f64,
    pub coo_failure_share: f64,
    pub coo_abs_min_samples: i64,
    pub coo_abs_failure_min_count: i64,
    pub coo_abs_rework_share: f64,
    pub coo_abs_task_cost_usd: f64,
    pub coo_abs_human_wait_seconds: i64,
    pub coo_max_findings_per_imp: usize,
    pub coo_imp_triage_timeout_seconds: i64,
    pub coo_imp_rejection_cooldown_days: i64,
    pub coo_impact_window_days: i64,
    pub surface_artifact_max_bytes: usize,
    pub surface_queue_limit: i64,

    // Retention, Worker, Observability
    pub event_retention_days: i64,
    pub audit_retention_days: i64,
    pub coo_event_retention_days: i64,
    pub worker_id: Option<String>,
    pub worker_poll_interval_seconds: f64,
    pub worker_lease_seconds: i64,
    pub worker_heartbeat_seconds: f64,
    pub worker_retry_backoff_seconds: i64,
    pub worker_default_concurrency: usize,
    pub worker_workflow_concurrency: usize,
    pub worker_shutdown_timeout_seconds: f64,
    pub worker_job_retention_days: i64,
    pub worker_metrics_host: String,
    pub worker_metrics_port: u16,
    pub otel_enabled: bool,
    pub otel_service_name: String,
    pub otel_exporter_otlp_endpoint: Option<String>,
    pub backup_state_path: Option<String>,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            environment: "development".to_string(),
            log_level: "INFO".to_string(),
            log_format: "json".to_string(),
            api_host: "0.0.0.0".to_string(),
            api_port: 8000,
            cors_origins: vec!["http://localhost:5173".to_string()],

            database_url: DEFAULT_DATABASE_URL.to_string(),
            retention_database_url: None,
            db_pool_size: 10,
            db_max_overflow: 10,
            db_pool_recycle_seconds: 1800,
            db_command_timeout_seconds: 30.0,
            db_statement_timeout_ms: 30_000,
            db_lock_timeout_ms: 5_000,
            db_idle_in_transaction_timeout_ms: 15_000,
            db_echo: false,

            session_cookie_name: "berry_session".to_string(),
            csrf_cookie_name: "berry_csrf".to_string(),
            session_ttl_seconds: 1_209_600,
            session_cookie_secure: false,
            trust_proxy_headers: false,
            trusted_proxy_hops: 1,
            login_rate_limit_attempts: 5,
            login_ip_rate_limit_attempts: 20,
            login_user_rate_limit_attempts: 10,
            login_rate_limit_window_seconds: 300,
            login_lockout_seconds: 900,
            invite_ttl_seconds: 259_200,
            pat_default_ttl_seconds: 7_776_000,
            pat_max_ttl_seconds: 31_536_000,
            master_key: None,
            master_keys: None,

            agent_provider_timeout_seconds: 60.0,
            agent_provider_connect_timeout_seconds: 10.0,
            agent_provider_write_timeout_seconds: 30.0,
            agent_provider_max_retries: 2,
            agent_turn_timeout_seconds: 600.0,
            agent_compaction_threshold: 0.8,
            agent_compaction_keep_messages: 6,
            agent_stream_retention_hours: 24,
            agent_stream_batch_ms: 75,
            agent_max_concurrent_turns: 4,
            agent_max_concurrent_waiting_turns: 16,
            agent_allow_private_provider_urls: false,
            agent_max_tool_iterations: 20,
            agent_approval_timeout_seconds: 600,
            agent_approval_poll_seconds: 1.0,
            agent_subagent_max_iterations: 10,
            agent_subagent_timeout_seconds: 180.0,
            tool_result_max_bytes: 65_536,

            sandbox_root: ".berry-sandbox".to_string(),
            sandbox_host_root: None,
            sandbox_image: "mcr.microsoft.com/playwright:v1.50.1-noble".to_string(),
            sandbox_memory: "1g".to_string(),
            sandbox_cpus: "1".to_string(),
            sandbox_pids_limit: 256,
            sandbox_nofile_limit: 1024,
            sandbox_tmpfs_size_mb: 256,
            sandbox_disk_quota_mb: 4096,
            sandbox_exec_timeout_seconds: 120,
            sandbox_output_max_bytes: 65_536,
            sandbox_mcp_uid: 65_534,
            sandbox_egress_proxy_url: None,
            sandbox_egress_proxy_policy_secret: None,
            sandbox_egress_network: "berry-egress-net".to_string(),
            sandbox_agent_bin_dir: None,
            sandbox_uid: None,
            sandbox_gid: None,
            sandbox_orphan_hours: 6,
            sandbox_docker_mode: "local_rootful".to_string(),
            sandbox_docker_host: None,
            sandbox_docker_cert_path: None,
            git_api_base_url: "https://api.github.com".to_string(),
            git_author_name: "berry-agent".to_string(),
            git_author_email: "berry-agent@localhost".to_string(),
            git_max_bundle_bytes: 268_435_456,
            git_allow_local_repos: false,
            mcp_timeout_seconds: 30,
            mcp_result_max_bytes: 65_536,

            office_max_steps_per_task: 20,
            office_question_timeout_seconds: 600,
            office_question_poll_seconds: 1.0,
            office_acceptance_timeout_seconds: 3600,
            workflow_budget_cost_usd: 5.0,
            workflow_budget_tokens: 2_000_000,
            workflow_max_iterations: 50,
            workflow_max_rework: 5,
            workflow_max_nodes: 20,
            workflow_node_timeout_seconds: 1800,
            workflow_lease_seconds: 60,
            workflow_heartbeat_seconds: 15,
            workflow_max_attempts: 3,
            workflow_breaker_threshold: 3,
            workflow_plan_approval_timeout_seconds: 3600,
            coo_analysis_interval_seconds: 900,
            coo_window_days: 7,
            coo_baseline_days: 28,
            coo_max_lag_events: 100,
            coo_min_samples: 10,
            coo_stuck_task_seconds: 86_400,
            coo_stuck_run_seconds: 7_200,
            coo_cycle_time_factor: 1.5,
            coo_human_wait_factor: 2.0,
            coo_rework_delta: 0.15,
            coo_cost_factor: 3.0,
            coo_min_cost_floor_usd: 0.5,
            coo_failure_share: 0.4,
            coo_abs_min_samples: 4,
            coo_abs_failure_min_count: 3,
            coo_abs_rework_share: 0.5,
            coo_abs_task_cost_usd: 5.0,
            coo_abs_human_wait_seconds: 14_400,
            coo_max_findings_per_imp: 10,
            coo_imp_triage_timeout_seconds: 259_200,
            coo_imp_rejection_cooldown_days: 14,
            coo_impact_window_days: 7,
            surface_artifact_max_bytes: 65_536,
            surface_queue_limit: 100,

            event_retention_days: 90,
            audit_retention_days: 365,
            coo_event_retention_days: 365,
            worker_id: None,
            worker_poll_interval_seconds: 0.5,
            worker_lease_seconds: 60,
            worker_heartbeat_seconds: 15.0,
            worker_retry_backoff_seconds: 5,
            worker_default_concurrency: 2,
            worker_workflow_concurrency: 4,
            worker_shutdown_timeout_seconds: 30.0,
            worker_job_retention_days: 7,
            worker_metrics_host: "0.0.0.0".to_string(),
            worker_metrics_port: 9000,
            otel_enabled: true,
            otel_service_name: "berry-api".to_string(),
            otel_exporter_otlp_endpoint: None,
            backup_state_path: None,
        }
    }
}

impl Settings {
    /// Загружает конфигурацию из окружения (с поддержкой `.env` и `../.env`).
    pub fn from_env() -> Result<Self> {
        let _ = dotenvy::from_filename(".env");
        let _ = dotenvy::from_filename("../.env");
        let mut s = Self::default();

        if let Some(v) = env_str("BERRY_ENVIRONMENT") {
            s.environment = v;
        }
        if let Some(v) = env_str("BERRY_LOG_LEVEL") {
            s.log_level = v;
        }
        if let Some(v) = env_str("BERRY_LOG_FORMAT") {
            s.log_format = v;
        }
        if let Some(v) = env_str("BERRY_API_HOST") {
            s.api_host = v;
        }
        if let Some(v) = env_parse("BERRY_API_PORT")? {
            s.api_port = v;
        }
        if let Some(v) = env_str("BERRY_CORS_ORIGINS") {
            s.cors_origins = parse_string_list(&v);
        }

        if let Some(v) = env_str("BERRY_DATABASE_URL") {
            s.database_url = normalize_database_url(&v);
        }
        s.retention_database_url =
            env_str("BERRY_RETENTION_DATABASE_URL").map(|v| normalize_database_url(&v));
        if let Some(v) = env_parse("BERRY_DB_POOL_SIZE")? {
            s.db_pool_size = v;
        }
        if let Some(v) = env_parse("BERRY_DB_MAX_OVERFLOW")? {
            s.db_max_overflow = v;
        }
        if let Some(v) = env_parse("BERRY_DB_POOL_RECYCLE_SECONDS")? {
            s.db_pool_recycle_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_DB_COMMAND_TIMEOUT_SECONDS")? {
            s.db_command_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_DB_STATEMENT_TIMEOUT_MS")? {
            s.db_statement_timeout_ms = v;
        }
        if let Some(v) = env_parse("BERRY_DB_LOCK_TIMEOUT_MS")? {
            s.db_lock_timeout_ms = v;
        }
        if let Some(v) = env_parse("BERRY_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS")? {
            s.db_idle_in_transaction_timeout_ms = v;
        }
        if let Some(v) = env_bool("BERRY_DB_ECHO")? {
            s.db_echo = v;
        }

        if let Some(v) = env_str("BERRY_SESSION_COOKIE_NAME") {
            s.session_cookie_name = v;
        }
        if let Some(v) = env_str("BERRY_CSRF_COOKIE_NAME") {
            s.csrf_cookie_name = v;
        }
        if let Some(v) = env_parse("BERRY_SESSION_TTL_SECONDS")? {
            s.session_ttl_seconds = v;
        }
        if let Some(v) = env_bool("BERRY_SESSION_COOKIE_SECURE")? {
            s.session_cookie_secure = v;
        }
        if let Some(v) = env_bool("BERRY_TRUST_PROXY_HEADERS")? {
            s.trust_proxy_headers = v;
        }
        if let Some(v) = env_parse("BERRY_TRUSTED_PROXY_HOPS")? {
            s.trusted_proxy_hops = v;
        }
        if let Some(v) = env_parse("BERRY_LOGIN_RATE_LIMIT_ATTEMPTS")? {
            s.login_rate_limit_attempts = v;
        }
        if let Some(v) = env_parse("BERRY_LOGIN_IP_RATE_LIMIT_ATTEMPTS")? {
            s.login_ip_rate_limit_attempts = v;
        }
        if let Some(v) = env_parse("BERRY_LOGIN_USER_RATE_LIMIT_ATTEMPTS")? {
            s.login_user_rate_limit_attempts = v;
        }
        if let Some(v) = env_parse("BERRY_LOGIN_RATE_LIMIT_WINDOW_SECONDS")? {
            s.login_rate_limit_window_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_LOGIN_LOCKOUT_SECONDS")? {
            s.login_lockout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_INVITE_TTL_SECONDS")? {
            s.invite_ttl_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_PAT_DEFAULT_TTL_SECONDS")? {
            s.pat_default_ttl_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_PAT_MAX_TTL_SECONDS")? {
            s.pat_max_ttl_seconds = v;
        }
        s.master_key = env_str("BERRY_MASTER_KEY");
        s.master_keys = env_str("BERRY_MASTER_KEYS");

        if let Some(v) = env_parse("BERRY_AGENT_PROVIDER_TIMEOUT_SECONDS")? {
            s.agent_provider_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_PROVIDER_CONNECT_TIMEOUT_SECONDS")? {
            s.agent_provider_connect_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_PROVIDER_WRITE_TIMEOUT_SECONDS")? {
            s.agent_provider_write_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_PROVIDER_MAX_RETRIES")? {
            s.agent_provider_max_retries = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_TURN_TIMEOUT_SECONDS")? {
            s.agent_turn_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_COMPACTION_THRESHOLD")? {
            s.agent_compaction_threshold = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_COMPACTION_KEEP_MESSAGES")? {
            s.agent_compaction_keep_messages = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_STREAM_RETENTION_HOURS")? {
            s.agent_stream_retention_hours = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_STREAM_BATCH_MS")? {
            s.agent_stream_batch_ms = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_MAX_CONCURRENT_TURNS")? {
            s.agent_max_concurrent_turns = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS")? {
            s.agent_max_concurrent_waiting_turns = v;
        }
        if let Some(v) = env_bool("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS")? {
            s.agent_allow_private_provider_urls = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_MAX_TOOL_ITERATIONS")? {
            s.agent_max_tool_iterations = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS")? {
            s.agent_approval_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_APPROVAL_POLL_SECONDS")? {
            s.agent_approval_poll_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_SUBAGENT_MAX_ITERATIONS")? {
            s.agent_subagent_max_iterations = v;
        }
        if let Some(v) = env_parse("BERRY_AGENT_SUBAGENT_TIMEOUT_SECONDS")? {
            s.agent_subagent_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_TOOL_RESULT_MAX_BYTES")? {
            s.tool_result_max_bytes = v;
        }

        if let Some(v) = env_str("BERRY_SANDBOX_ROOT") {
            s.sandbox_root = v;
        }
        s.sandbox_host_root = env_str("BERRY_SANDBOX_HOST_ROOT");
        if let Some(v) = env_str("BERRY_SANDBOX_IMAGE") {
            s.sandbox_image = v;
        }
        if let Some(v) = env_str("BERRY_SANDBOX_MEMORY") {
            s.sandbox_memory = v;
        }
        if let Some(v) = env_str("BERRY_SANDBOX_CPUS") {
            s.sandbox_cpus = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_PIDS_LIMIT")? {
            s.sandbox_pids_limit = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_NOFILE_LIMIT")? {
            s.sandbox_nofile_limit = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_TMPFS_SIZE_MB")? {
            s.sandbox_tmpfs_size_mb = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_DISK_QUOTA_MB")? {
            s.sandbox_disk_quota_mb = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS")? {
            s.sandbox_exec_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_OUTPUT_MAX_BYTES")? {
            s.sandbox_output_max_bytes = v;
        }
        if let Some(v) = env_parse("BERRY_SANDBOX_MCP_UID")? {
            s.sandbox_mcp_uid = v;
        }
        s.sandbox_egress_proxy_url = env_str("BERRY_SANDBOX_EGRESS_PROXY_URL");
        s.sandbox_egress_proxy_policy_secret = env_str("BERRY_EGRESS_PROXY_POLICY_SECRET")
            .or_else(|| env_str("BERRY_SANDBOX_EGRESS_PROXY_POLICY_SECRET"));
        if let Some(v) = env_str("BERRY_SANDBOX_EGRESS_NETWORK") {
            s.sandbox_egress_network = v;
        }
        s.sandbox_agent_bin_dir = env_str("BERRY_SANDBOX_AGENT_BIN_DIR");
        s.sandbox_uid = env_parse("BERRY_SANDBOX_UID")?;
        s.sandbox_gid = env_parse("BERRY_SANDBOX_GID")?;
        if let Some(v) = env_parse("BERRY_SANDBOX_ORPHAN_HOURS")? {
            s.sandbox_orphan_hours = v;
        }
        if let Some(v) = env_str("BERRY_SANDBOX_DOCKER_MODE") {
            s.sandbox_docker_mode = v;
        }
        s.sandbox_docker_host = env_str("BERRY_SANDBOX_DOCKER_HOST");
        s.sandbox_docker_cert_path = env_str("BERRY_SANDBOX_DOCKER_CERT_PATH");
        if let Some(v) = env_str("BERRY_GIT_API_BASE_URL") {
            s.git_api_base_url = v;
        }
        if let Some(v) = env_str("BERRY_GIT_AUTHOR_NAME") {
            s.git_author_name = v;
        }
        if let Some(v) = env_str("BERRY_GIT_AUTHOR_EMAIL") {
            s.git_author_email = v;
        }
        if let Some(v) = env_parse("BERRY_GIT_MAX_BUNDLE_BYTES")? {
            s.git_max_bundle_bytes = v;
        }
        if let Some(v) = env_bool("BERRY_GIT_ALLOW_LOCAL_REPOS")? {
            s.git_allow_local_repos = v;
        }
        if let Some(v) = env_parse("BERRY_MCP_TIMEOUT_SECONDS")? {
            s.mcp_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_MCP_RESULT_MAX_BYTES")? {
            s.mcp_result_max_bytes = v;
        }

        if let Some(v) = env_parse("BERRY_OFFICE_MAX_STEPS_PER_TASK")? {
            s.office_max_steps_per_task = v;
        }
        if let Some(v) = env_parse("BERRY_OFFICE_QUESTION_TIMEOUT_SECONDS")? {
            s.office_question_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_OFFICE_QUESTION_POLL_SECONDS")? {
            s.office_question_poll_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_OFFICE_ACCEPTANCE_TIMEOUT_SECONDS")? {
            s.office_acceptance_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_BUDGET_COST_USD")? {
            s.workflow_budget_cost_usd = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_BUDGET_TOKENS")? {
            s.workflow_budget_tokens = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_MAX_ITERATIONS")? {
            s.workflow_max_iterations = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_MAX_REWORK")? {
            s.workflow_max_rework = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_MAX_NODES")? {
            s.workflow_max_nodes = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_NODE_TIMEOUT_SECONDS")? {
            s.workflow_node_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_LEASE_SECONDS")? {
            s.workflow_lease_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_HEARTBEAT_SECONDS")? {
            s.workflow_heartbeat_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_MAX_ATTEMPTS")? {
            s.workflow_max_attempts = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_BREAKER_THRESHOLD")? {
            s.workflow_breaker_threshold = v;
        }
        if let Some(v) = env_parse("BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS")? {
            s.workflow_plan_approval_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ANALYSIS_INTERVAL_SECONDS")? {
            s.coo_analysis_interval_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_WINDOW_DAYS")? {
            s.coo_window_days = v;
        }
        if let Some(v) = env_parse("BERRY_COO_BASELINE_DAYS")? {
            s.coo_baseline_days = v;
        }
        if let Some(v) = env_parse("BERRY_COO_MAX_LAG_EVENTS")? {
            s.coo_max_lag_events = v;
        }
        if let Some(v) = env_parse("BERRY_COO_MIN_SAMPLES")? {
            s.coo_min_samples = v;
        }
        if let Some(v) = env_parse("BERRY_COO_STUCK_TASK_SECONDS")? {
            s.coo_stuck_task_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_STUCK_RUN_SECONDS")? {
            s.coo_stuck_run_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_CYCLE_TIME_FACTOR")? {
            s.coo_cycle_time_factor = v;
        }
        if let Some(v) = env_parse("BERRY_COO_HUMAN_WAIT_FACTOR")? {
            s.coo_human_wait_factor = v;
        }
        if let Some(v) = env_parse("BERRY_COO_REWORK_DELTA")? {
            s.coo_rework_delta = v;
        }
        if let Some(v) = env_parse("BERRY_COO_COST_FACTOR")? {
            s.coo_cost_factor = v;
        }
        if let Some(v) = env_parse("BERRY_COO_MIN_COST_FLOOR_USD")? {
            s.coo_min_cost_floor_usd = v;
        }
        if let Some(v) = env_parse("BERRY_COO_FAILURE_SHARE")? {
            s.coo_failure_share = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ABS_MIN_SAMPLES")? {
            s.coo_abs_min_samples = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ABS_FAILURE_MIN_COUNT")? {
            s.coo_abs_failure_min_count = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ABS_REWORK_SHARE")? {
            s.coo_abs_rework_share = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ABS_TASK_COST_USD")? {
            s.coo_abs_task_cost_usd = v;
        }
        if let Some(v) = env_parse("BERRY_COO_ABS_HUMAN_WAIT_SECONDS")? {
            s.coo_abs_human_wait_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_MAX_FINDINGS_PER_IMP")? {
            s.coo_max_findings_per_imp = v;
        }
        if let Some(v) = env_parse("BERRY_COO_IMP_TRIAGE_TIMEOUT_SECONDS")? {
            s.coo_imp_triage_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_COO_IMP_REJECTION_COOLDOWN_DAYS")? {
            s.coo_imp_rejection_cooldown_days = v;
        }
        if let Some(v) = env_parse("BERRY_COO_IMPACT_WINDOW_DAYS")? {
            s.coo_impact_window_days = v;
        }
        if let Some(v) = env_parse("BERRY_SURFACE_ARTIFACT_MAX_BYTES")? {
            s.surface_artifact_max_bytes = v;
        }
        if let Some(v) = env_parse("BERRY_SURFACE_QUEUE_LIMIT")? {
            s.surface_queue_limit = v;
        }

        if let Some(v) = env_parse("BERRY_EVENT_RETENTION_DAYS")? {
            s.event_retention_days = v;
        }
        if let Some(v) = env_parse("BERRY_AUDIT_RETENTION_DAYS")? {
            s.audit_retention_days = v;
        }
        if let Some(v) = env_parse("BERRY_COO_EVENT_RETENTION_DAYS")? {
            s.coo_event_retention_days = v;
        }
        s.worker_id = env_str("BERRY_WORKER_ID");
        if let Some(v) = env_parse("BERRY_WORKER_POLL_INTERVAL_SECONDS")? {
            s.worker_poll_interval_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_LEASE_SECONDS")? {
            s.worker_lease_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_HEARTBEAT_SECONDS")? {
            s.worker_heartbeat_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_RETRY_BACKOFF_SECONDS")? {
            s.worker_retry_backoff_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_DEFAULT_CONCURRENCY")? {
            s.worker_default_concurrency = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_WORKFLOW_CONCURRENCY")? {
            s.worker_workflow_concurrency = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_SHUTDOWN_TIMEOUT_SECONDS")? {
            s.worker_shutdown_timeout_seconds = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_JOB_RETENTION_DAYS")? {
            s.worker_job_retention_days = v;
        }
        if let Some(v) = env_str("BERRY_WORKER_METRICS_HOST") {
            s.worker_metrics_host = v;
        }
        if let Some(v) = env_parse("BERRY_WORKER_METRICS_PORT")? {
            s.worker_metrics_port = v;
        }
        if let Some(v) = env_bool("BERRY_OTEL_ENABLED")? {
            s.otel_enabled = v;
        }
        if let Some(v) = env_str("BERRY_OTEL_SERVICE_NAME") {
            s.otel_service_name = v;
        }
        s.otel_exporter_otlp_endpoint = env_str("BERRY_OTEL_EXPORTER_OTLP_ENDPOINT");
        s.backup_state_path = env_str("BERRY_BACKUP_STATE_PATH");

        Ok(s)
    }

    /// Возвращает `true`, если сервер работает в `production`.
    pub fn is_production(&self) -> bool {
        self.environment.eq_ignore_ascii_case("production")
    }

    /// Строит `CryptoKeyring` из текущих настроек (если ключи заданы).
    pub fn keyring(&self) -> Result<CryptoKeyring> {
        CryptoKeyring::from_raw(self.master_keys.as_deref(), self.master_key.as_deref())
    }

    /// Валидирует инварианты конфигурации при старте (`development`, `test`, `production`).
    pub fn validate(&self) -> Result<()> {
        if !matches!(
            self.environment.as_str(),
            "development" | "test" | "production"
        ) {
            return Err(AppError::validation(format!(
                "Недопустимое значение BERRY_ENVIRONMENT: '{}'",
                self.environment
            )));
        }
        if self.cors_origins.iter().any(|origin| origin.trim() == "*") {
            return Err(AppError::validation(
                "Wildcard '*' запрещён в BERRY_CORS_ORIGINS при использовании cookie-сессий",
            ));
        }
        if self.master_key.is_some() || self.master_keys.is_some() {
            let _ = self.keyring()?;
        }
        if self.sandbox_uid.is_some() != self.sandbox_gid.is_some() {
            return Err(AppError::validation(
                "BERRY_SANDBOX_UID и BERRY_SANDBOX_GID должны задаваться совместно",
            ));
        }
        if !matches!(
            self.sandbox_docker_mode.as_str(),
            "local_rootful" | "rootless" | "remote" | "proxy"
        ) {
            return Err(AppError::validation(format!(
                "Некорректный BERRY_SANDBOX_DOCKER_MODE: '{}'",
                self.sandbox_docker_mode
            )));
        }
        if self.sandbox_docker_mode == "rootless"
            && (self.sandbox_uid.unwrap_or(0) == 0 || self.sandbox_gid.unwrap_or(0) == 0)
        {
            return Err(AppError::validation(
                "Режим rootless требует ненулевых BERRY_SANDBOX_UID и BERRY_SANDBOX_GID",
            ));
        }

        if self.is_production() {
            if self.master_key.is_none() && self.master_keys.is_none() {
                return Err(AppError::validation(
                    "В production обязателен BERRY_MASTER_KEY или BERRY_MASTER_KEYS",
                ));
            }
            if !self.session_cookie_secure {
                return Err(AppError::validation(
                    "В production обязателен BERRY_SESSION_COOKIE_SECURE=true",
                ));
            }
            if is_default_db_password(&self.database_url) {
                return Err(AppError::validation(
                    "В production запрещён стандартный пароль базы данных 'berry'",
                ));
            }
            if let Some(ref ret_url) = self.retention_database_url
                && is_default_db_password(ret_url)
            {
                return Err(AppError::validation(
                    "В production запрещён стандартный пароль базы данных 'berry' в BERRY_RETENTION_DATABASE_URL",
                ));
            }
            if self.git_allow_local_repos {
                return Err(AppError::validation(
                    "В production запрещён BERRY_GIT_ALLOW_LOCAL_REPOS=true",
                ));
            }
            if self.agent_allow_private_provider_urls {
                return Err(AppError::validation(
                    "В production запрещён BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true",
                ));
            }
            if self.sandbox_uid.unwrap_or(0) == 0 || self.sandbox_gid.unwrap_or(0) == 0 {
                return Err(AppError::validation(
                    "В production обязательны ненулевые BERRY_SANDBOX_UID и BERRY_SANDBOX_GID",
                ));
            }
            if matches!(self.sandbox_docker_mode.as_str(), "local_rootful" | "proxy") {
                return Err(AppError::validation(format!(
                    "Режим песочницы '{}' запрещён в production",
                    self.sandbox_docker_mode
                )));
            }
            if self.sandbox_docker_mode == "remote" {
                let host = self.sandbox_docker_host.as_deref().unwrap_or("");
                if !(host.starts_with("tcp://") || host.starts_with("https://")) {
                    return Err(AppError::validation(
                        "В production для режима remote требуется BERRY_SANDBOX_DOCKER_HOST с tcp:// или https://",
                    ));
                }
                if self
                    .sandbox_docker_cert_path
                    .as_deref()
                    .unwrap_or("")
                    .trim()
                    .is_empty()
                {
                    return Err(AppError::validation(
                        "В production для режима remote требуется BERRY_SANDBOX_DOCKER_CERT_PATH",
                    ));
                }
            }
            if self
                .sandbox_egress_proxy_url
                .as_deref()
                .map(str::trim)
                .is_some_and(|u| !u.is_empty())
                && self
                    .sandbox_egress_proxy_policy_secret
                    .as_deref()
                    .map(str::trim)
                    .is_none_or(str::is_empty)
            {
                return Err(AppError::validation(
                    "В production при заданном BERRY_SANDBOX_EGRESS_PROXY_URL обязателен BERRY_EGRESS_PROXY_POLICY_SECRET",
                ));
            }
        }
        Ok(())
    }
}

impl fmt::Debug for Settings {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Settings")
            .field("environment", &self.environment)
            .field("log_level", &self.log_level)
            .field("log_format", &self.log_format)
            .field("api_host", &self.api_host)
            .field("api_port", &self.api_port)
            .field("cors_origins", &self.cors_origins)
            .field("database_url", &MASK)
            .field(
                "retention_database_url",
                &self.retention_database_url.as_ref().map(|_| MASK),
            )
            .field("db_pool_size", &self.db_pool_size)
            .field("db_max_overflow", &self.db_max_overflow)
            .field("session_cookie_name", &self.session_cookie_name)
            .field("csrf_cookie_name", &self.csrf_cookie_name)
            .field("session_cookie_secure", &self.session_cookie_secure)
            .field("trust_proxy_headers", &self.trust_proxy_headers)
            .field("trusted_proxy_hops", &self.trusted_proxy_hops)
            .field("master_key", &self.master_key.as_ref().map(|_| MASK))
            .field("master_keys", &self.master_keys.as_ref().map(|_| MASK))
            .field("sandbox_docker_mode", &self.sandbox_docker_mode)
            .field(
                "sandbox_docker_host",
                &self.sandbox_docker_host.as_ref().map(|_| MASK),
            )
            .field(
                "sandbox_egress_proxy_url",
                &self.sandbox_egress_proxy_url.as_deref().map(redact_str),
            )
            .field(
                "sandbox_egress_proxy_policy_secret",
                &self
                    .sandbox_egress_proxy_policy_secret
                    .as_ref()
                    .map(|_| MASK),
            )
            .field("event_retention_days", &self.event_retention_days)
            .field("audit_retention_days", &self.audit_retention_days)
            .field("coo_event_retention_days", &self.coo_event_retention_days)
            .field("otel_enabled", &self.otel_enabled)
            .field("otel_service_name", &self.otel_service_name)
            .finish_non_exhaustive()
    }
}

/// Преобразует SQLAlchemy-формат `postgresql+asyncpg://` в стандартный `postgresql://` для `sqlx`.
pub fn normalize_database_url(raw: &str) -> String {
    let trimmed = raw.trim();
    if let Some(rest) = trimmed.strip_prefix("postgresql+asyncpg://") {
        format!("postgresql://{rest}")
    } else if let Some(rest) = trimmed.strip_prefix("postgresql+psycopg://") {
        format!("postgresql://{rest}")
    } else if let Some(rest) = trimmed.strip_prefix("postgres+asyncpg://") {
        format!("postgres://{rest}")
    } else {
        trimmed.to_string()
    }
}

fn is_default_db_password(db_url: &str) -> bool {
    let normalized = normalize_database_url(db_url);
    if normalized == DEFAULT_DATABASE_URL {
        return true;
    }
    if let Ok(parsed) = Url::parse(&normalized)
        && parsed.password() == Some("berry")
    {
        return true;
    }
    false
}

fn env_str(key: &str) -> Option<String> {
    env::var(key).ok().and_then(|v| {
        let trimmed = v.trim().to_string();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed)
        }
    })
}

fn env_parse<T: std::str::FromStr>(key: &str) -> Result<Option<T>> {
    match env_str(key) {
        None => Ok(None),
        Some(v) => v
            .parse::<T>()
            .map(Some)
            .map_err(|_| AppError::validation(format!("Некорректное значение переменной {key}"))),
    }
}

fn env_bool(key: &str) -> Result<Option<bool>> {
    match env_str(key) {
        None => Ok(None),
        Some(v) => match v.to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => Ok(Some(true)),
            "0" | "false" | "no" | "off" => Ok(Some(false)),
            _ => Err(AppError::validation(format!(
                "Некорректное булево значение переменной {key}"
            ))),
        },
    }
}

fn parse_string_list(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    if trimmed.starts_with('[')
        && let Ok(parsed) = serde_json::from_str::<Vec<String>>(trimmed)
    {
        return parsed;
    }
    trimmed
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_asyncpg_url() {
        assert_eq!(
            normalize_database_url("postgresql+asyncpg://u:p@host:5432/db"),
            "postgresql://u:p@host:5432/db"
        );
    }

    #[test]
    fn production_validation_enforces_hardening() {
        let mut s = Settings {
            environment: "production".to_string(),
            ..Default::default()
        };
        assert!(s.validate().is_err());

        s.master_key = Some(CryptoKeyring::generate_key_b64());
        s.session_cookie_secure = true;
        s.database_url = "postgresql://berry:StrongProdPass123!@pg:5432/berry".to_string();
        s.sandbox_uid = Some(10001);
        s.sandbox_gid = Some(10001);
        s.sandbox_docker_mode = "rootless".to_string();
        assert!(s.validate().is_ok());

        // При заданном egress-прокси в production обязателен выделенный HMAC-секрет политики.
        s.sandbox_egress_proxy_url = Some("http://egress-proxy:3128".to_string());
        assert!(s.validate().is_err());
        s.sandbox_egress_proxy_policy_secret = Some("   ".to_string());
        assert!(s.validate().is_err());
        s.sandbox_egress_proxy_policy_secret = Some("prod-egress-policy-secret-32b".to_string());
        assert!(s.validate().is_ok());

        s.sandbox_docker_mode = "local_rootful".to_string();
        assert!(s.validate().is_err());
    }

    #[test]
    fn wildcard_cors_origin_is_rejected_in_validate() {
        let mut s = Settings::default();
        assert!(s.validate().is_ok());

        s.cors_origins = vec!["*".to_string()];
        let err = s
            .validate()
            .expect_err("wildcard '*' must be rejected in cors_origins");
        assert!(err.message.contains("Wildcard '*'"));

        s.cors_origins = vec!["https://app.example.com".to_string(), " * ".to_string()];
        assert!(s.validate().is_err());
    }

    #[test]
    fn settings_debug_redacts_all_secret_fields() {
        let s = Settings {
            database_url: "postgresql://berry:UltraSecretDbPass@db:5432/berry".to_string(),
            retention_database_url: Some(
                "postgresql://berry_retention:UltraSecretRetPass@db:5432/berry".to_string(),
            ),
            master_key: Some("MasterKeySecretMaterial1234567890".to_string()),
            master_keys: Some("k1:RotatedKeySecretMaterial9876543210".to_string()),
            sandbox_docker_host: Some(
                "https://docker-user:DockerSecret@docker.internal:2376".to_string(),
            ),
            sandbox_egress_proxy_url: Some(
                "http://proxyuser:ProxySecret999@egress.internal:3128".to_string(),
            ),
            sandbox_egress_proxy_policy_secret: Some("EgressPolicySecretMaterial777".to_string()),
            ..Default::default()
        };

        let dbg = format!("{s:?}");
        for secret in [
            "UltraSecretDbPass",
            "UltraSecretRetPass",
            "MasterKeySecretMaterial1234567890",
            "RotatedKeySecretMaterial9876543210",
            "DockerSecret",
            "ProxySecret999",
            "EgressPolicySecretMaterial777",
        ] {
            assert!(
                !dbg.contains(secret),
                "Settings Debug leaked secret '{secret}': {dbg}"
            );
        }
        assert!(dbg.contains("[REDACTED]"));
    }
}
