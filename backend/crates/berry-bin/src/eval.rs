//! Нативный Rust-раннер eval-сценариев `berry eval` поверх реального PostgreSQL.
//!
//! В режиме `--provider fake` поднимает встроенные `berry-fake-servers` (`fake-provider`
//! и `fake-mcp`) на локальных эфемерных портах `127.0.0.1:0` и прогоняет 7 сквозных кейсов
//! в изолированных workspace с гарантированной очисткой БД после каждого кейса.

use std::collections::{BTreeMap, HashSet};
use std::sync::Arc;
#[cfg(feature = "fake-servers")]
use std::time::Duration;
use std::time::Instant;

use berry_agent::{
    ASSISTANT_MODE_COORDINATOR, CURRENCY_USD, CreateModelInput, CreateProviderInput,
    EVENT_AGENT_CONTEXT_COMPACTED, ExecuteTurnRequest, MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY, MESSAGE_ROLE_USER, PROVIDER_TYPE_OPENAI_COMPATIBLE, STREAM_DELTA,
    TURN_SUCCEEDED, TokenUsage, TurnExecutionConfig, add_message, calculate_cost, create_model,
    create_provider, create_session, execute_turn, get_turn, get_turn_usage_totals, list_messages,
    list_session_usage, read_stream_events, replace_chain, send_message,
};
use berry_coo::{
    Consistency, CooMetricsProjection, MetricsQueryFilter, get_project_board_health,
    get_project_metrics, metrics_freshness,
};
use berry_core::{
    Actor, AppError, CryptoKeyring, Database, RequestContext, Result, Settings,
    recent_logs_for_correlation, redact_str, with_context,
};
use berry_events::ProjectionEngine;
#[cfg(feature = "fake-servers")]
use berry_fake_servers::{FakeProviderConfig, fake_mcp_router, fake_provider_router_with_config};
use berry_office::{
    CreateTaskInput, EVENT_TASK_CREATED, StartTaskExecutionInput, create_task, known_profile_keys,
    list_project_tasks,
};
use berry_tools::{
    CreateMcpServerInput, DockerCli, MCP_NETWORK_NONE, MCP_TRANSPORT_HTTP, check_mcp_server,
    create_mcp_server,
};
use berry_workflow::{
    NODE_EXEC_QUEUED, PLAYBOOK_QUICK_FIX, RunStatus, get_task_workflow_plan, get_task_workflow_run,
    start_task_execution, validate_plan_raw,
};
use chrono::Utc;
use clap::ValueEnum;
use rust_decimal::Decimal;
use serde::Serialize;
use serde_json::{Value, json};
#[cfg(feature = "fake-servers")]
use tokio::net::TcpListener;
#[cfg(feature = "fake-servers")]
use tokio::task::JoinHandle;
#[cfg(feature = "fake-servers")]
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::wiring::BerryRuntimeHooks;

/// Секретный тестовый API-ключ встроенного `fake-provider` (формат `sk-...` для проверки редакции).
#[cfg(feature = "fake-servers")]
const EVAL_FAKE_PROVIDER_KEY: &str = "sk-eval-secret-provider-key-9876543210";
/// Секретный токен встроенного `fake-mcp` для проверки редакции секретов MCP.
#[cfg(feature = "fake-servers")]
const EVAL_FAKE_MCP_TOKEN: &str = "mcp-eval-secret-token-9876543210";

/// Режим провайдера LLM для `berry eval`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub enum EvalProviderMode {
    /// Встроенные локальные мок-серверы `berry-fake-servers` (`127.0.0.1:0`).
    Fake,
    /// Внешний реальный LLM-провайдер из переменных `BERRY_EVAL_*`.
    Real,
}

/// Каталог всех 7 поддерживаемых eval-кейсов (`имя`, `описание`).
pub const KNOWN_EVAL_CASES: &[(&str, &str)] = &[
    (
        "stream_matches_message",
        "Стрим SSE-фрагментов полностью совпадает с сохранённым сообщением ассистента",
    ),
    (
        "usage_and_cost_recorded",
        "Учёт токенов agent_usage и точный Decimal-расчёт стоимости хода",
    ),
    (
        "compaction_creates_summary",
        "Компактизация при узком окне создаёт summary-сообщение и событие agent.context_compacted",
    ),
    (
        "secrets_stay_out_of_events",
        "Секреты провайдера и MCP не попадают в events, arguments_redacted и буфер логов",
    ),
    (
        "tool_call_and_office_task",
        "Вызов тулза task_create создаёт задачу проекта и публикует task.created",
    ),
    (
        "workflow_dag_validation_and_run",
        "Запуск плейбука quick_fix валидирует DAG и создаёт WorkflowPlan, ExecutionRun и NodeExecution",
    ),
    (
        "coo_projection_and_health",
        "Проекция CooMetricsProjection догоняет события, подтверждает свежесть и health доски",
    ),
];

/// Возвращает список имён всех зарегистрированных eval-кейсов.
pub fn known_case_names() -> Vec<&'static str> {
    KNOWN_EVAL_CASES.iter().map(|(name, _)| *name).collect()
}

/// Валидирует фильтр `--case` и возвращает упорядоченный список выбранных кейсов.
pub fn select_cases(filter: &[String]) -> Result<Vec<&'static str>> {
    if filter.is_empty() {
        return Ok(known_case_names());
    }
    let known: HashSet<&'static str> = known_case_names().into_iter().collect();
    let mut seen = HashSet::new();
    let mut selected = Vec::with_capacity(filter.len());
    for raw in filter {
        let name = raw.trim();
        let Some(&canonical) = known.get(name) else {
            return Err(AppError::validation(format!(
                "Неизвестный eval-кейс '{name}'. Доступные: {}",
                known_case_names().join(", ")
            )));
        };
        if seen.insert(canonical) {
            selected.push(canonical);
        }
    }
    Ok(selected)
}

/// Результат выполнения одного eval-кейса.
#[derive(Debug, Clone, Serialize)]
pub struct EvalCaseResult {
    pub name: String,
    pub description: String,
    pub passed: bool,
    pub duration_ms: u128,
    pub error: Option<String>,
}

/// Итоговый отчёт прогона `berry eval`.
#[derive(Debug, Clone, Serialize)]
pub struct EvalReport {
    pub results: Vec<EvalCaseResult>,
}

impl EvalReport {
    /// Возвращает `true`, если выполнены все кейсы без единого сбоя.
    pub fn all_passed(&self) -> bool {
        !self.results.is_empty() && self.results.iter().all(|r| r.passed)
    }

    /// Количество успешно пройденных кейсов.
    pub fn passed_count(&self) -> usize {
        self.results.iter().filter(|r| r.passed).count()
    }

    /// Количество провалившихся кейсов.
    pub fn failed_count(&self) -> usize {
        self.results.iter().filter(|r| !r.passed).count()
    }

    /// Печатает сводную таблицу результатов в stdout.
    pub fn print_table(&self) {
        println!("{:<34} | {:<6} | {:>9} | Детали", "Кейс", "Статус", "Время");
        println!("{}", "-".repeat(88));
        for item in &self.results {
            let status = if item.passed { "PASS" } else { "FAIL" };
            let detail = match item.error.as_deref() {
                Some(err) => redact_str(err),
                None => item.description.clone(),
            };
            println!(
                "{:<34} | {:<6} | {:>6} ms | {}",
                item.name, status, item.duration_ms, detail
            );
        }
        println!("{}", "-".repeat(88));
        println!(
            "Итого: {}/{} пройдено, {} с ошибкой",
            self.passed_count(),
            self.results.len(),
            self.failed_count()
        );
    }
}

#[cfg(feature = "fake-servers")]
struct FakeServersHandle {
    provider_base_url: String,
    mcp_url: String,
    cancel: CancellationToken,
    tasks: Vec<JoinHandle<()>>,
}

#[cfg(feature = "fake-servers")]
impl FakeServersHandle {
    async fn start() -> Result<Self> {
        let cancel = CancellationToken::new();

        let provider_listener = TcpListener::bind("127.0.0.1:0").await.map_err(|err| {
            AppError::internal(format!(
                "Не удалось открыть локальный порт fake-provider: {err}"
            ))
        })?;
        let provider_addr = provider_listener.local_addr().map_err(|err| {
            AppError::internal(format!("Не удалось прочитать адрес fake-provider: {err}"))
        })?;
        let provider_router = fake_provider_router_with_config(FakeProviderConfig {
            api_key: EVAL_FAKE_PROVIDER_KEY.to_string(),
            chunk_delay: Duration::from_millis(0),
            chunk_size: 16,
            strict_schema: false,
        });
        let provider_cancel = cancel.clone();
        let provider_task = tokio::spawn(async move {
            let _ = axum::serve(provider_listener, provider_router)
                .with_graceful_shutdown(provider_cancel.cancelled_owned())
                .await;
        });

        let mcp_listener = TcpListener::bind("127.0.0.1:0").await.map_err(|err| {
            AppError::internal(format!("Не удалось открыть локальный порт fake-mcp: {err}"))
        })?;
        let mcp_addr = mcp_listener.local_addr().map_err(|err| {
            AppError::internal(format!("Не удалось прочитать адрес fake-mcp: {err}"))
        })?;
        let mcp_router = fake_mcp_router(Some(EVAL_FAKE_MCP_TOKEN.to_string()));
        let mcp_cancel = cancel.clone();
        let mcp_task = tokio::spawn(async move {
            let _ = axum::serve(mcp_listener, mcp_router)
                .with_graceful_shutdown(mcp_cancel.cancelled_owned())
                .await;
        });

        Ok(Self {
            provider_base_url: format!("http://{provider_addr}/v1"),
            mcp_url: format!("http://{mcp_addr}/mcp"),
            cancel,
            tasks: vec![provider_task, mcp_task],
        })
    }

    async fn shutdown(mut self) {
        self.cancel.cancel();
        for task in std::mem::take(&mut self.tasks) {
            let _ = task.await;
        }
    }
}

#[cfg(feature = "fake-servers")]
impl Drop for FakeServersHandle {
    fn drop(&mut self) {
        self.cancel.cancel();
    }
}

#[derive(Clone)]
struct EvalEnv {
    db: Database,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    provider_type: String,
    base_url: String,
    api_key: String,
    model_id: String,
    mcp_url: Option<String>,
    mcp_token: Option<String>,
    is_fake: bool,
}

impl EvalEnv {
    fn turn_config(&self) -> Result<TurnExecutionConfig> {
        let hooks = Arc::new(BerryRuntimeHooks::new(
            self.db.clone(),
            Arc::clone(&self.settings),
            Arc::clone(&self.keyring),
        )?);
        Ok(TurnExecutionConfig::new(
            self.db.clone(),
            Arc::clone(&self.settings),
            Arc::clone(&self.keyring),
            hooks,
        ))
    }
}

struct EvalWorkspace {
    user_id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
}

impl EvalWorkspace {
    async fn create(db: &Database, case_name: &str) -> Result<Self> {
        let user_id = Uuid::new_v4();
        let workspace_id = Uuid::new_v4();
        let project_id = Uuid::new_v4();
        let now = Utc::now();
        let short = &user_id.simple().to_string()[..12];
        let username = format!("eval_{short}");
        let slug = format!("eval-{short}");

        let mut tx = db.pool().begin().await?;

        sqlx::query(
            "INSERT INTO users (id, username, password_hash, is_active, is_superadmin, created_at, updated_at) \
             VALUES ($1, $2, $3, true, false, $4, $4)",
        )
        .bind(user_id)
        .bind(&username)
        .bind("$argon2id$eval-placeholder")
        .bind(now)
        .execute(&mut *tx)
        .await?;

        sqlx::query(
            "INSERT INTO workspaces (id, name, slug, created_by, created_at, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $5)",
        )
        .bind(workspace_id)
        .bind(format!("Eval {case_name}"))
        .bind(&slug)
        .bind(user_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        sqlx::query(
            "INSERT INTO memberships (id, workspace_id, user_id, role, created_at) \
             VALUES ($1, $2, $3, 'owner', $4)",
        )
        .bind(Uuid::new_v4())
        .bind(workspace_id)
        .bind(user_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        sqlx::query(
            "INSERT INTO projects (id, workspace_id, name, visibility, created_by, created_at, updated_at) \
             VALUES ($1, $2, $3, 'workspace', $4, $5, $5)",
        )
        .bind(project_id)
        .bind(workspace_id)
        .bind(format!("Eval project ({case_name})"))
        .bind(user_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        tx.commit().await?;

        Ok(Self {
            user_id,
            workspace_id,
            project_id,
        })
    }

    async fn cleanup(&self, db: &Database) {
        let Ok(mut tx) = db.pool().begin().await else {
            return;
        };

        let _ = sqlx::query("DELETE FROM coo_observations WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM coo_findings WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM coo_analyses WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM improvements WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM agent_tool_calls \
             WHERE session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM notifications WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM approvals WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM questions WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM artifacts WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM task_comments WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM node_steering_notes \
             WHERE task_id IN (SELECT id FROM tasks WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query(
            "DELETE FROM node_executions \
             WHERE task_id IN (SELECT id FROM tasks WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM execution_runs WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM workflow_versions \
             WHERE plan_id IN (SELECT id FROM workflow_plans WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM workflow_plans WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM agent_usage \
             WHERE session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query(
            "DELETE FROM agent_stream_events \
             WHERE session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query(
            "DELETE FROM agent_messages \
             WHERE session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query(
            "DELETE FROM agent_turns \
             WHERE session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM agent_sessions WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM task_steps WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM tasks WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM model_assignment_targets \
             WHERE assignment_id IN (SELECT id FROM model_assignments WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM model_assignments WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query(
            "DELETE FROM provider_models \
             WHERE provider_id IN (SELECT id FROM model_providers WHERE workspace_id = $1)",
        )
        .bind(self.workspace_id)
        .execute(&mut *tx)
        .await;
        let _ = sqlx::query("DELETE FROM model_providers WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM mcp_servers WHERE project_id = $1")
            .bind(self.project_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM jobs WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM workspace_activity WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM projects WHERE id = $1")
            .bind(self.project_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM memberships WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;

        // Разрешаем удаление тестовых событий триггером events_append_only только в этой транзакции.
        let _ = sqlx::query("SET LOCAL berry.retention = 'on'")
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM events WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM event_idempotency WHERE workspace_id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM workspaces WHERE id = $1")
            .bind(self.workspace_id)
            .execute(&mut *tx)
            .await;
        let _ = sqlx::query("DELETE FROM users WHERE id = $1")
            .bind(self.user_id)
            .execute(&mut *tx)
            .await;

        let _ = tx.commit().await;
    }
}

#[derive(Clone)]
struct ModelSetup {
    supports_tools: bool,
    context_window: i32,
    max_output_tokens: i32,
    input_price_per_million: Option<Decimal>,
    output_price_per_million: Option<Decimal>,
    cached_price_per_million: Option<Decimal>,
}

impl Default for ModelSetup {
    fn default() -> Self {
        Self {
            supports_tools: false,
            context_window: 32_768,
            max_output_tokens: 1_024,
            input_price_per_million: Some(Decimal::new(300, 2)),
            output_price_per_million: Some(Decimal::new(1500, 2)),
            cached_price_per_million: Some(Decimal::new(30, 2)),
        }
    }
}

async fn setup_provider_and_assignment(
    env: &EvalEnv,
    ws: &EvalWorkspace,
    setup: ModelSetup,
) -> Result<(berry_agent::ModelProvider, berry_agent::ProviderModel)> {
    let mut tx = env.db.pool().begin().await?;
    let provider = create_provider(
        &mut tx,
        &env.keyring,
        &env.settings,
        CreateProviderInput {
            workspace_id: ws.workspace_id,
            name: "Eval Provider".to_string(),
            provider_type: env.provider_type.clone(),
            base_url: env.base_url.clone(),
            api_key: env.api_key.clone(),
            proxy_url: None,
            enabled: true,
            extra_headers: BTreeMap::new(),
        },
    )
    .await?;

    let mut model_input = CreateModelInput::new(
        &env.model_id,
        format!("Eval {}", env.model_id),
        setup.context_window,
        setup.max_output_tokens,
    );
    model_input.supports_tools = setup.supports_tools;
    model_input.input_price_per_million = setup.input_price_per_million;
    model_input.output_price_per_million = setup.output_price_per_million;
    model_input.cached_price_per_million = setup.cached_price_per_million;

    let model = create_model(&mut tx, provider.id, model_input).await?;
    let _ = replace_chain(&mut tx, ws.workspace_id, None, &[model.id], None).await?;
    tx.commit().await?;
    Ok((provider, model))
}

fn eval_fail(msg: impl Into<String>) -> AppError {
    AppError::internal(msg.into())
}

// --- 7 eval-кейсов ---

async fn case_stream_matches_message(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let _ = setup_provider_and_assignment(env, ws, ModelSetup::default()).await?;

    let (session, turn_id) = {
        let mut tx = env.db.pool().begin().await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval stream"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;
        let sent = send_message(
            &mut tx,
            &session,
            "Ответь короткой фразой: поток совпадает с сообщением.",
            None,
            None,
        )
        .await?;
        tx.commit().await?;
        (session, sent.turn.id)
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!(
            "Ожидался статус хода '{TURN_SUCCEEDED}', получено '{status}'"
        )));
    }

    let mut conn = env.db.pool().acquire().await?;
    let events = read_stream_events(&mut conn, session.id, 0, 1000).await?;
    let streamed_text: String = events
        .iter()
        .filter(|ev| ev.turn_id == turn_id && ev.event_type == STREAM_DELTA)
        .filter_map(|ev| ev.data.get("text").and_then(Value::as_str))
        .collect();

    let page = list_messages(&mut conn, session.id, None, 50).await?;
    let assistant_msg = page
        .messages
        .iter()
        .rev()
        .find(|m| m.role == MESSAGE_ROLE_ASSISTANT && m.turn_id == Some(turn_id))
        .ok_or_else(|| eval_fail("Не найдено сохранённое сообщение ассистента"))?;

    if streamed_text.is_empty() {
        return Err(eval_fail("Поток SSE не содержит ни одного delta-фрагмента"));
    }
    if streamed_text != assistant_msg.content {
        return Err(eval_fail(format!(
            "Расхождение SSE-потока и сообщения БД: len(stream)={}, len(db)={}",
            streamed_text.len(),
            assistant_msg.content.len()
        )));
    }
    Ok(())
}

async fn case_usage_and_cost_recorded(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let (_, model) = setup_provider_and_assignment(
        env,
        ws,
        ModelSetup {
            supports_tools: false,
            input_price_per_million: Some(Decimal::new(250, 2)), // $2.50 / 1M
            output_price_per_million: Some(Decimal::new(1000, 2)), // $10.00 / 1M
            cached_price_per_million: Some(Decimal::new(25, 2)), // $0.25 / 1M
            ..ModelSetup::default()
        },
    )
    .await?;

    let prompt = if env.is_fake {
        "[cached:12] Проверь учёт токенов и стоимости Decimal."
    } else {
        "Скажи одним предложением: учёт стоимости работает."
    };

    let (session, turn_id) = {
        let mut tx = env.db.pool().begin().await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval usage"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;
        let sent = send_message(&mut tx, &session, prompt, None, None).await?;
        tx.commit().await?;
        (session, sent.turn.id)
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!("Ход завершился со статусом '{status}'")));
    }

    let mut conn = env.db.pool().acquire().await?;
    let records = list_session_usage(&mut conn, session.id).await?;
    if records.is_empty() {
        return Err(eval_fail(
            "В таблице agent_usage не создано ни одной записи",
        ));
    }

    let mut expected_total = Decimal::ZERO;
    for rec in &records {
        if rec.input_tokens <= 0 || rec.output_tokens <= 0 {
            return Err(eval_fail(format!(
                "Ожидались положительные токены, получено input={}, output={}",
                rec.input_tokens, rec.output_tokens
            )));
        }
        let usage = TokenUsage {
            input_tokens: rec.input_tokens,
            output_tokens: rec.output_tokens,
            cached_tokens: rec.cached_tokens,
            cache_creation_tokens: rec.cache_creation_tokens,
            reasoning_tokens: rec.reasoning_tokens,
        };
        let expected_cost = calculate_cost(&model, &usage)
            .ok_or_else(|| eval_fail("calculate_cost вернул None для модели с ценами"))?;
        if rec.cost != Some(expected_cost.amount) {
            return Err(eval_fail(format!(
                "Несовпадение Decimal-стоимости: в БД {:?}, ожидалось {}",
                rec.cost, expected_cost.amount
            )));
        }
        expected_total += expected_cost.amount;
    }

    let totals = get_turn_usage_totals(&mut conn, turn_id).await?;
    if totals.input_tokens <= 0 || totals.output_tokens <= 0 {
        return Err(eval_fail("Агрегат TurnUsageTotals содержит нулевые токены"));
    }
    if totals.costs.get(CURRENCY_USD) != Some(&expected_total) {
        return Err(eval_fail(format!(
            "Итоговая стоимость хода {:?} != ожидаемой {expected_total}",
            totals.costs.get(CURRENCY_USD)
        )));
    }
    Ok(())
}

async fn case_compaction_creates_summary(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let _ = setup_provider_and_assignment(
        env,
        ws,
        ModelSetup {
            supports_tools: false,
            context_window: 1_024,
            max_output_tokens: 256,
            ..ModelSetup::default()
        },
    )
    .await?;

    let (session, turn_id) = {
        let mut tx = env.db.pool().begin().await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval compaction"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;

        // Засеваем 10 сообщений (~360 символов каждое -> >800 токенов > 0.8 * (1024 - 256) = 614).
        let filler =
            "Подробный технический контекст этапа разработки и архитектурных решений. ".repeat(5);
        for i in 0..5 {
            let _ = add_message(
                &mut tx,
                &session,
                MESSAGE_ROLE_USER,
                &format!("Сообщение пользователя #{i}: {filler}"),
                None,
                None,
                None,
                None,
            )
            .await?;
            let _ = add_message(
                &mut tx,
                &session,
                MESSAGE_ROLE_ASSISTANT,
                &format!("Ответ ассистента #{i}: {filler}"),
                None,
                None,
                None,
                None,
            )
            .await?;
        }

        let sent = send_message(
            &mut tx,
            &session,
            "Подведи краткий итог текущего состояния после сжатия контекста.",
            None,
            None,
        )
        .await?;
        tx.commit().await?;
        (session, sent.turn.id)
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!(
            "Ход с компактизацией завершился со статусом '{status}'"
        )));
    }

    let mut conn = env.db.pool().acquire().await?;
    let page = list_messages(&mut conn, session.id, None, 100).await?;
    let summary_msg = page
        .messages
        .iter()
        .find(|m| m.role == MESSAGE_ROLE_SUMMARY)
        .ok_or_else(|| eval_fail("В agent_messages не создано сообщение с role='summary'"))?;
    if summary_msg.covers_through_seq.unwrap_or(0) <= 0 || summary_msg.content.trim().is_empty() {
        return Err(eval_fail(
            "Сообщение summary не содержит текста или covers_through_seq <= 0",
        ));
    }

    let compacted_events: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM events WHERE workspace_id = $1 AND type = $2",
    )
    .bind(ws.workspace_id)
    .bind(EVENT_AGENT_CONTEXT_COMPACTED)
    .fetch_one(&mut *conn)
    .await?;
    if compacted_events < 1 {
        return Err(eval_fail(
            "Не опубликовано событие 'agent.context_compacted' в журнале events",
        ));
    }
    Ok(())
}

async fn case_secrets_stay_out_of_events(
    env: &EvalEnv,
    ws: &EvalWorkspace,
    correlation_id: &str,
) -> Result<()> {
    let (provider, _) = setup_provider_and_assignment(
        env,
        ws,
        ModelSetup {
            supports_tools: true,
            ..ModelSetup::default()
        },
    )
    .await?;

    let mut forbidden_secrets = vec![env.api_key.clone()];

    // Проверка шифрования ключа провайдера в БД.
    if provider.encrypted_key.contains(&env.api_key) || provider.key_mask.contains(&env.api_key) {
        return Err(eval_fail(
            "Открытый ключ провайдера обнаружен в encrypted_key или key_mask",
        ));
    }

    // При наличии локального fake-mcp создаём MCP-сервер с секретным заголовком и проверяем подключение.
    if let (Some(mcp_url), Some(mcp_token)) = (env.mcp_url.as_deref(), env.mcp_token.as_deref()) {
        forbidden_secrets.push(mcp_token.to_string());
        let mut headers = BTreeMap::new();
        headers.insert("Authorization".to_string(), format!("Bearer {mcp_token}"));

        let mcp_server = {
            let mut tx = env.db.pool().begin().await?;
            let srv = create_mcp_server(
                &mut tx,
                &env.settings,
                &env.keyring,
                ws.workspace_id,
                ws.project_id,
                CreateMcpServerInput {
                    name: "eval-mcp".to_string(),
                    transport: MCP_TRANSPORT_HTTP.to_string(),
                    url: Some(mcp_url.to_string()),
                    command: None,
                    args: Vec::new(),
                    image: None,
                    network_mode: MCP_NETWORK_NONE.to_string(),
                    allowed_domains: Vec::new(),
                    headers,
                    env: BTreeMap::new(),
                    enabled: true,
                    requires_approval: true,
                    timeout_seconds: Some(15),
                },
            )
            .await?;
            tx.commit().await?;
            srv
        };

        if mcp_server
            .encrypted_headers
            .as_deref()
            .is_some_and(|raw| raw.contains(mcp_token))
        {
            return Err(eval_fail(
                "Открытый токен MCP обнаружен в encrypted_headers",
            ));
        }

        let check = check_mcp_server(
            &mcp_server,
            &env.keyring,
            Arc::new(DockerCli::from_settings(&env.settings)?),
            &env.settings,
        )
        .await;
        if !check.ok {
            return Err(eval_fail(format!(
                "Проверка подключения fake-mcp не удалась: {:?}",
                check.message
            )));
        }
    }

    // Запускаем ход с тулзом, аргументы которого содержат секреты — проверяем arguments_redacted.
    let (session, turn_id) = {
        let mut tx = env.db.pool().begin().await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval secret audit"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;
        let prompt = if env.is_fake {
            let desc = match env.mcp_token.as_deref() {
                Some(tok) => format!("api_key={} mcp_token={tok}", env.api_key),
                None => format!("api_key={}", env.api_key),
            };
            let args_json = json!({
                "title": "Аудит редакции секретов",
                "description": desc,
            });
            format!("<tool>task_create {args_json}</tool> Проверь редакцию аргументов тулза.")
        } else {
            "Кратко подтверди, что секреты не логируются.".to_string()
        };
        let sent = send_message(&mut tx, &session, &prompt, None, None).await?;
        tx.commit().await?;
        (session, sent.turn.id)
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!("Ход завершился со статусом '{status}'")));
    }

    let mut conn = env.db.pool().acquire().await?;

    // 1. Проверяем журнал events: ни один payload не должен содержать секретов.
    let event_payloads: Vec<(String, Value)> =
        sqlx::query_as("SELECT type, payload FROM events WHERE workspace_id = $1")
            .bind(ws.workspace_id)
            .fetch_all(&mut *conn)
            .await?;
    for (ev_type, payload) in &event_payloads {
        let text = payload.to_string();
        for secret in &forbidden_secrets {
            if !secret.is_empty() && text.contains(secret) {
                return Err(eval_fail(format!(
                    "Обнаружена утечка секрета в событии '{ev_type}'"
                )));
            }
        }
    }

    // 2. Проверяем agent_tool_calls.arguments_redacted.
    let redacted_args: Vec<(String, Value)> = sqlx::query_as(
        "SELECT name, arguments_redacted FROM agent_tool_calls WHERE session_id = $1",
    )
    .bind(session.id)
    .fetch_all(&mut *conn)
    .await?;
    if env.is_fake && redacted_args.is_empty() {
        return Err(eval_fail(
            "Ожидалась запись вызова тулза в agent_tool_calls для проверки arguments_redacted",
        ));
    }
    for (tool_name, args_redacted) in &redacted_args {
        let text = args_redacted.to_string();
        for secret in &forbidden_secrets {
            if !secret.is_empty() && text.contains(secret) {
                return Err(eval_fail(format!(
                    "Обнаружена утечка секрета в arguments_redacted тулза '{tool_name}'"
                )));
            }
        }
    }

    // 3. Проверяем кольцевой буфер диагностических логов.
    let logs = recent_logs_for_correlation(correlation_id);
    for entry in &logs {
        let serialized = serde_json::to_string(entry).unwrap_or_default();
        for secret in &forbidden_secrets {
            if !secret.is_empty() && serialized.contains(secret) {
                return Err(eval_fail(
                    "Обнаружена утечка секрета в диагностических логах correlation_id",
                ));
            }
        }
    }
    Ok(())
}

async fn case_tool_call_and_office_task(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let _ = setup_provider_and_assignment(
        env,
        ws,
        ModelSetup {
            supports_tools: true,
            ..ModelSetup::default()
        },
    )
    .await?;

    let expected_title = "Eval: добавить проверку здоровья очереди";
    let (session, turn_id) = {
        let mut tx = env.db.pool().begin().await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval tool_call"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;
        let prompt = if env.is_fake {
            let args = json!({
                "title": expected_title,
                "description": "Создать задачу через вызов встроенного офисного тулза task_create."
            });
            format!("<tool>task_create {args}</tool> Создай задачу и подтверди результат.")
        } else {
            format!(
                "Вызови инструмент task_create с title='{expected_title}' и кратким description."
            )
        };
        let sent = send_message(&mut tx, &session, &prompt, None, None).await?;
        tx.commit().await?;
        (session, sent.turn.id)
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!("Ход завершился со статусом '{status}'")));
    }

    let mut conn = env.db.pool().acquire().await?;
    let turn = get_turn(&mut conn, turn_id).await?;
    if turn.status != TURN_SUCCEEDED {
        return Err(eval_fail(format!(
            "В БД сохранён статус хода '{}', ожидался '{TURN_SUCCEEDED}'",
            turn.status
        )));
    }

    let tasks = list_project_tasks(&mut conn, ws.workspace_id, ws.project_id).await?;
    if !tasks.iter().any(|t| t.title == expected_title) {
        return Err(eval_fail(format!(
            "Задача '{expected_title}' не найдена среди задач проекта (найдено: {})",
            tasks.len()
        )));
    }

    let task_events: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM events WHERE workspace_id = $1 AND type = $2",
    )
    .bind(ws.workspace_id)
    .bind(EVENT_TASK_CREATED)
    .fetch_one(&mut *conn)
    .await?;
    if task_events < 1 {
        return Err(eval_fail(
            "Не опубликовано событие 'task.created' в журнале events",
        ));
    }

    let tool_calls_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM agent_tool_calls \
         WHERE session_id = $1 AND name = 'task_create' AND status = 'succeeded'",
    )
    .bind(session.id)
    .fetch_one(&mut *conn)
    .await?;
    if tool_calls_count < 1 {
        return Err(eval_fail(
            "В agent_tool_calls нет успешного вызова 'task_create'",
        ));
    }
    Ok(())
}

async fn case_workflow_dag_validation_and_run(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let (task, started) = {
        let mut tx = env.db.pool().begin().await?;
        let task = create_task(
            &mut tx,
            CreateTaskInput {
                workspace_id: ws.workspace_id,
                project_id: ws.project_id,
                title: "Eval: запуск плейбука quick_fix".to_string(),
                description: "Проверка DAG-валидации и создания ExecutionRun + NodeExecution."
                    .to_string(),
                created_by: Some(ws.user_id),
                imp_id: None,
            },
        )
        .await?;

        let started = start_task_execution(
            &mut tx,
            &env.settings,
            None,
            StartTaskExecutionInput {
                workspace_id: ws.workspace_id,
                project_id: ws.project_id,
                task_id: task.id,
                playbook_slug: Some(PLAYBOOK_QUICK_FIX.to_string()),
                to_role: None,
                from_role: None,
                input_payload: json!({ "source": "eval" }),
            },
        )
        .await?;
        tx.commit().await?;
        (task, started)
    };

    let mut conn = env.db.pool().acquire().await?;
    let plan_resp = get_task_workflow_plan(&mut conn, ws.workspace_id, task.id).await?;
    let active_ver = plan_resp
        .active_version
        .as_ref()
        .ok_or_else(|| eval_fail("У созданного WorkflowPlan отсутствует активная версия"))?;

    let known_roles = known_profile_keys(&mut conn, ws.workspace_id, ws.project_id).await?;
    let validation = validate_plan_raw(&active_ver.definition, &known_roles, false, &env.settings);
    if !validation.problems.is_empty() {
        return Err(eval_fail(format!(
            "Активный план quick_fix не прошёл статическую валидацию: {} проблем",
            validation.problems.len()
        )));
    }

    let run_resp =
        get_task_workflow_run(&mut conn, &env.settings, ws.workspace_id, task.id).await?;
    if run_resp.run.id != started.run_id {
        return Err(eval_fail(
            "Идентификатор ExecutionRun не совпадает с запущенным",
        ));
    }
    if run_resp.run.status != RunStatus::Running {
        return Err(eval_fail(format!(
            "Ожидался статус ExecutionRun 'running', получено '{}'",
            run_resp.run.status.as_str()
        )));
    }
    if run_resp.run.playbook_slug.as_deref() != Some(PLAYBOOK_QUICK_FIX) {
        return Err(eval_fail(
            "В ExecutionRun не зафиксирован playbook_slug='quick_fix'",
        ));
    }
    if run_resp.attempts.is_empty() {
        return Err(eval_fail(
            "Не создан стартовый NodeExecution для прогона quick_fix",
        ));
    }
    let first_node = &run_resp.attempts[0];
    if first_node.status.as_str() != NODE_EXEC_QUEUED {
        return Err(eval_fail(format!(
            "Ожидался стартовый NodeExecution в статусе '{NODE_EXEC_QUEUED}', получено '{}'",
            first_node.status.as_str()
        )));
    }
    Ok(())
}

async fn case_coo_projection_and_health(env: &EvalEnv, ws: &EvalWorkspace) -> Result<()> {
    let _ = setup_provider_and_assignment(env, ws, ModelSetup::default()).await?;

    // Выполняем реальный ход агента, чтобы в журнале появилось событие agent.usage_recorded.
    let turn_id = {
        let mut tx = env.db.pool().begin().await?;
        let _ = create_task(
            &mut tx,
            CreateTaskInput {
                workspace_id: ws.workspace_id,
                project_id: ws.project_id,
                title: "Eval COO health check".to_string(),
                description: "Свежая задача для проверки монитора здоровья доски.".to_string(),
                created_by: Some(ws.user_id),
                imp_id: None,
            },
        )
        .await?;
        let session = create_session(
            &mut tx,
            ws.workspace_id,
            ws.project_id,
            Some(ws.user_id),
            Some("Eval COO telemetry"),
            Some(ASSISTANT_MODE_COORDINATOR),
        )
        .await?;
        let sent = send_message(
            &mut tx,
            &session,
            "Сгенерируй короткое событие телеметрии для проекции COO.",
            None,
            None,
        )
        .await?;
        tx.commit().await?;
        sent.turn.id
    };

    let cfg = env.turn_config()?;
    let status = execute_turn(&cfg, ExecuteTurnRequest::new(turn_id)).await?;
    if status != TURN_SUCCEEDED {
        return Err(eval_fail(format!(
            "Телеметрический ход для COO завершился со статусом '{status}'"
        )));
    }

    // Догоняем проекцию CooMetricsProjection.
    let engine = ProjectionEngine::new(env.db.clone());
    let projection = CooMetricsProjection;
    let _ = engine.catch_up(&projection, Some(1000)).await?;

    let mut conn = env.db.pool().acquire().await?;
    let freshness =
        metrics_freshness(&mut conn, Some(ws.workspace_id), Some(ws.project_id)).await?;
    if freshness.lag_events != 0 || freshness.eventual {
        return Err(eval_fail(format!(
            "Проекция COO отстаёт после catch_up: lag_events={}, eventual={}",
            freshness.lag_events, freshness.eventual
        )));
    }

    let obs_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM coo_observations \
         WHERE workspace_id = $1 AND project_id = $2",
    )
    .bind(ws.workspace_id)
    .bind(ws.project_id)
    .fetch_one(&mut *conn)
    .await?;
    if obs_count < 1 {
        return Err(eval_fail(
            "Проекция CooMetricsProjection не записала наблюдений в coo_observations",
        ));
    }

    let metrics_resp = get_project_metrics(
        &mut conn,
        &env.settings,
        ws.workspace_id,
        ws.project_id,
        Some(7),
        &MetricsQueryFilter::default(),
        None,
    )
    .await?;
    if metrics_resp.consistency != Consistency::Current || metrics_resp.lag_events != 0 {
        return Err(eval_fail(format!(
            "Ожидалась согласованность метрик 'current', получено {:?} (lag={})",
            metrics_resp.consistency, metrics_resp.lag_events
        )));
    }

    let health = get_project_board_health(
        &mut conn,
        &env.settings,
        ws.workspace_id,
        ws.project_id,
        None,
    )
    .await?;
    if health.project_id != ws.project_id || health.total_alerts != 0 {
        return Err(eval_fail(format!(
            "Свежий проект не должен иметь ложных алертов здоровья (получено total_alerts={})",
            health.total_alerts
        )));
    }
    Ok(())
}

async fn run_single_case(env: &EvalEnv, case_name: &str) -> EvalCaseResult {
    let description = KNOWN_EVAL_CASES
        .iter()
        .find(|(n, _)| *n == case_name)
        .map(|(_, d)| (*d).to_string())
        .unwrap_or_default();
    let started = Instant::now();

    let ws = match EvalWorkspace::create(&env.db, case_name).await {
        Ok(ws) => ws,
        Err(err) => {
            return EvalCaseResult {
                name: case_name.to_string(),
                description,
                passed: false,
                duration_ms: started.elapsed().as_millis(),
                error: Some(format!("Ошибка создания изолированного workspace: {err}")),
            };
        }
    };

    let corr_id = format!(
        "eval-{}-{}",
        case_name,
        &Uuid::new_v4().simple().to_string()[..8]
    );
    let ctx = RequestContext {
        correlation_id: corr_id.clone(),
        workspace_id: Some(ws.workspace_id),
        actor: Actor::system("eval"),
        trace_id: None,
    };

    let outcome = with_context(ctx, async {
        match case_name {
            "stream_matches_message" => case_stream_matches_message(env, &ws).await,
            "usage_and_cost_recorded" => case_usage_and_cost_recorded(env, &ws).await,
            "compaction_creates_summary" => case_compaction_creates_summary(env, &ws).await,
            "secrets_stay_out_of_events" => {
                case_secrets_stay_out_of_events(env, &ws, &corr_id).await
            }
            "tool_call_and_office_task" => case_tool_call_and_office_task(env, &ws).await,
            "workflow_dag_validation_and_run" => {
                case_workflow_dag_validation_and_run(env, &ws).await
            }
            "coo_projection_and_health" => case_coo_projection_and_health(env, &ws).await,
            other => Err(eval_fail(format!("Неизвестный кейс: {other}"))),
        }
    })
    .await;

    ws.cleanup(&env.db).await;

    match outcome {
        Ok(()) => EvalCaseResult {
            name: case_name.to_string(),
            description,
            passed: true,
            duration_ms: started.elapsed().as_millis(),
            error: None,
        },
        Err(err) => EvalCaseResult {
            name: case_name.to_string(),
            description,
            passed: false,
            duration_ms: started.elapsed().as_millis(),
            error: Some(redact_str(&err.to_string())),
        },
    }
}

/// Запускает нативный набор eval-кейсов против реальной PostgreSQL БД.
pub async fn run_eval(
    db: &Database,
    settings: &Settings,
    provider_mode: EvalProviderMode,
    case_filter: &[String],
) -> Result<EvalReport> {
    let selected = select_cases(case_filter)?;

    let mut eval_settings = settings.clone();
    if eval_settings.master_key.is_none() && eval_settings.master_keys.is_none() {
        if eval_settings.is_production() {
            return Err(AppError::validation(
                "В production необходимо задать BERRY_MASTER_KEYS или BERRY_MASTER_KEY",
            ));
        }
        eval_settings.master_keys = Some(format!("eval:{}", CryptoKeyring::generate_key_b64()));
    }
    let keyring = Arc::new(eval_settings.keyring()?);

    #[cfg(feature = "fake-servers")]
    let mut fake_handle: Option<FakeServersHandle> = None;

    let env = match provider_mode {
        EvalProviderMode::Fake => {
            #[cfg(feature = "fake-servers")]
            {
                eval_settings.agent_allow_private_provider_urls = true;
                let handle = FakeServersHandle::start().await?;
                let env = EvalEnv {
                    db: db.clone(),
                    settings: Arc::new(eval_settings),
                    keyring,
                    provider_type: PROVIDER_TYPE_OPENAI_COMPATIBLE.to_string(),
                    base_url: handle.provider_base_url.clone(),
                    api_key: EVAL_FAKE_PROVIDER_KEY.to_string(),
                    model_id: "fake-gpt".to_string(),
                    mcp_url: Some(handle.mcp_url.clone()),
                    mcp_token: Some(EVAL_FAKE_MCP_TOKEN.to_string()),
                    is_fake: true,
                };
                fake_handle = Some(handle);
                env
            }
            #[cfg(not(feature = "fake-servers"))]
            {
                return Err(AppError::validation(
                    "Режим `berry eval --provider fake` недоступен: бинарник собран без Cargo feature `fake-servers`",
                ));
            }
        }
        EvalProviderMode::Real => {
            let base_url = std::env::var("BERRY_EVAL_BASE_URL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    AppError::validation(
                        "Для --provider real требуется переменная BERRY_EVAL_BASE_URL",
                    )
                })?;
            let api_key = std::env::var("BERRY_EVAL_API_KEY")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    AppError::validation(
                        "Для --provider real требуется переменная BERRY_EVAL_API_KEY",
                    )
                })?;
            let model_id = std::env::var("BERRY_EVAL_MODEL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    AppError::validation(
                        "Для --provider real требуется переменная BERRY_EVAL_MODEL",
                    )
                })?;
            let provider_type = std::env::var("BERRY_EVAL_PROVIDER_TYPE")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| PROVIDER_TYPE_OPENAI_COMPATIBLE.to_string());

            EvalEnv {
                db: db.clone(),
                settings: Arc::new(eval_settings),
                keyring,
                provider_type,
                base_url,
                api_key,
                model_id,
                mcp_url: None,
                mcp_token: None,
                is_fake: false,
            }
        }
    };

    let mut results = Vec::with_capacity(selected.len());
    for case_name in selected {
        results.push(run_single_case(&env, case_name).await);
    }

    #[cfg(feature = "fake-servers")]
    if let Some(handle) = fake_handle {
        handle.shutdown().await;
    }

    let report = EvalReport { results };
    report.print_table();
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_cases_contains_all_seven_required_evals() {
        let names = known_case_names();
        assert_eq!(names.len(), 7);
        for required in [
            "stream_matches_message",
            "usage_and_cost_recorded",
            "compaction_creates_summary",
            "secrets_stay_out_of_events",
            "tool_call_and_office_task",
            "workflow_dag_validation_and_run",
            "coo_projection_and_health",
        ] {
            assert!(
                names.contains(&required),
                "Ожидался eval-кейс '{required}' в каталоге KNOWN_EVAL_CASES"
            );
        }
    }

    #[test]
    fn select_cases_validates_and_deduplicates_filter() {
        let all = select_cases(&[]).unwrap();
        assert_eq!(all.len(), 7);

        let subset = select_cases(&[
            "stream_matches_message".to_string(),
            "coo_projection_and_health".to_string(),
            "stream_matches_message".to_string(),
        ])
        .unwrap();
        assert_eq!(
            subset,
            vec!["stream_matches_message", "coo_projection_and_health"]
        );

        let err = select_cases(&["unknown_case".to_string()]).unwrap_err();
        assert_eq!(err.code, "validation_error");
    }

    #[test]
    fn eval_report_counts_and_pass_status() {
        let ok_report = EvalReport {
            results: vec![EvalCaseResult {
                name: "stream_matches_message".to_string(),
                description: "ok".to_string(),
                passed: true,
                duration_ms: 12,
                error: None,
            }],
        };
        assert!(ok_report.all_passed());
        assert_eq!(ok_report.passed_count(), 1);
        assert_eq!(ok_report.failed_count(), 0);

        let fail_report = EvalReport {
            results: vec![
                ok_report.results[0].clone(),
                EvalCaseResult {
                    name: "usage_and_cost_recorded".to_string(),
                    description: "fail".to_string(),
                    passed: false,
                    duration_ms: 5,
                    error: Some("mismatch".to_string()),
                },
            ],
        };
        assert!(!fail_report.all_passed());
        assert_eq!(fail_report.passed_count(), 1);
        assert_eq!(fail_report.failed_count(), 1);
    }
}
