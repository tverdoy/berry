//! Исполнитель батча вызовов тулзов хода (`ToolExecutorImpl` -> `berry_agent::TurnToolExecutor`):
//! - сборка `TurnToolRegistry` из `ToolProvider`ов + обнаруженных MCP-тулзов + `ProjectToolPolicy`
//!   + фильтра `RoleContext`;
//! - предзапись батча в `agent_tool_calls` (`arguments` и `arguments_redacted`);
//! - валидация аргументов через `jsonschema` Draft 2020-12 со сбором всех ошибок;
//! - параллельное исполнение смежных срезов (`>= 2`) `read_only && allowed` через `join_all`;
//! - durable suspend (`ToolBatchOutcome.suspended`) и `resume_batch` без повторного исполнения
//!   уже завершённых вызовов;
//! - маскирование секретов текущего проекта + `redact_str` + spillover в
//!   `<sandbox_root>/spills/<turn_id>/<call_id>.log` (40%/60% для `shell_exec`);
//! - публикация `tool.call_started` / `tool.call_completed`, потоковых событий и метрик Prometheus.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::Instant;

use async_trait::async_trait;
use berry_agent::{
    AgentToolCall, RoleContext, STREAM_TOOL_CALL_COMPLETED, STREAM_TOOL_CALL_STARTED,
    STREAM_TOOL_OUTPUT_CHUNK, SuspendTrigger, TERMINAL_TOOL_CALL_STATUSES, TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED, TOOL_CALL_FAILED, TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_QUEUED,
    TOOL_CALL_RUNNING, TOOL_CALL_SUCCEEDED, ToolBatchOutcome, ToolCallInput, ToolCallOutput,
    ToolDefinition, ToolKind, ToolMode, ToolSpec, TurnToolExecutor, append_stream_event,
    next_session_seq, tool_call_completed_data, tool_call_started_data, tool_output_chunk_data,
};
use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, CryptoKeyring, Result, Settings, redact_str, redact_value};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use futures::future::join_all;
use regex::Regex;
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};
use tokio::sync::OnceCell;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::builtin::CoreToolProvider;
use crate::catalog::SHELL_EXEC_TOOL_NAME;
use crate::contracts::{
    APPROVAL_APPROVED, APPROVAL_CANCELLED, APPROVAL_DENIED, APPROVAL_EXPIRED, APPROVAL_PENDING,
    ApprovalBackend, EVENT_TOOL_CALL_COMPLETED, EVENT_TOOL_CALL_STARTED, OutputChunkSink,
    ToolBinding, ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolProvider,
    ToolRegistryBuilder, ToolServices,
};
use crate::git::{decrypt_repository_config, decrypt_webhook_secret, get_repository};
use crate::mcp::{
    decrypt_server_env, decrypt_server_headers, discover_mcp_tools_detached, list_mcp_servers,
};
use crate::policy::{
    ProjectToolPolicy, load_project_policies, resolve_policy_from_cache, resolve_shell_mode,
};
use crate::sandbox::agent_client::truncate_head_tail;
use crate::sandbox::daemon::DockerCli;
use crate::sandbox::manager::REASON_WAITING_HUMAN;

/// Код ошибки: тулз не найден в реестре хода.
pub const ERROR_TOOL_NOT_FOUND: &str = "tool_not_found";
/// Код ошибки: тулз отключён политикой проекта.
pub const ERROR_TOOL_DISABLED: &str = "tool_disabled";
/// Код ошибки: аргументы не прошли проверку JSON Schema.
pub const ERROR_INVALID_ARGUMENTS: &str = "invalid_arguments";
/// Код ошибки: модель передала невалидный JSON аргументов.
pub const ERROR_INVALID_JSON_ARGUMENTS: &str = "invalid_json_arguments";
/// Код ошибки: вызов отклонён человеком.
pub const ERROR_APPROVAL_DENIED: &str = "approval_denied";
/// Код ошибки: срок ожидания подтверждения истёк.
pub const ERROR_APPROVAL_TIMEOUT: &str = "approval_timeout";
/// Код ошибки: срок ожидания ответа на вопрос истёк.
pub const ERROR_QUESTION_TIMEOUT: &str = "question_timeout";
/// Код ошибки: саб-агент не поддерживает интерактивное подтверждение.
pub const ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED: &str = "subagent_approval_not_supported";
/// Код ошибки: внутренняя ошибка исполнения тулза.
pub const ERROR_TOOL_FAILED: &str = "tool_failed";
/// Код ошибки по умолчанию при невалидном или небезопасном `error_code`.
pub const ERROR_CODE_FALLBACK: &str = "tool_error";

static ERROR_CODE_ALLOWLIST_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z0-9_.-]{1,64}$").expect("valid error code regex"));

/// Санитизирует `error_code` строгим allowlist `^[a-z0-9_.-]{1,64}$` с fallback `"tool_error"`,
/// чтобы сырой вывод или секреты никогда не попадали в БД, события и потоки.
pub fn sanitize_error_code(raw: Option<&str>) -> Option<String> {
    let code = raw?;
    if ERROR_CODE_ALLOWLIST_RE.is_match(code) {
        Some(code.to_string())
    } else {
        Some(ERROR_CODE_FALLBACK.to_string())
    }
}

/// Минимальная длина секрета для точного маскирования.
pub const MIN_SECRET_LENGTH: usize = 4;
/// Максимальный размер одного spill-файла с полным выводом тулза (2 MiB).
pub const MAX_SPILL_BYTES: usize = 2 * 1024 * 1024;
/// Максимальный размер одного потокового чанка вывода команды.
pub const MAX_STREAM_CHUNK_CHARS: usize = 8192;

// --- Реестр тулзов одного хода (`TurnToolRegistry`) ---

/// Сформированный реестр тулзов для конкретного хода с учётом роли, политики и MCP.
#[derive(Debug, Clone)]
pub struct TurnToolRegistry {
    order: Vec<String>,
    bindings: HashMap<String, ToolBinding>,
    policies: HashMap<String, ProjectToolPolicy>,
}

impl TurnToolRegistry {
    /// Собирает реестр из набора привязок и кэша политик проекта.
    pub fn new(bindings: Vec<ToolBinding>, policies: HashMap<String, ProjectToolPolicy>) -> Self {
        let mut order = Vec::with_capacity(bindings.len());
        let mut map = HashMap::with_capacity(bindings.len());
        for binding in bindings {
            let name = binding.spec.name.clone();
            if !map.contains_key(&name) {
                order.push(name.clone());
            }
            map.insert(name, binding);
        }
        Self {
            order,
            bindings: map,
            policies,
        }
    }

    /// Возвращает привязку тулза по имени.
    pub fn get(&self, name: &str) -> Option<&ToolBinding> {
        self.bindings.get(name)
    }

    /// Описания видимых (не `Disabled`) тулзов для отправки модели.
    pub fn definitions(&self) -> Vec<ToolDefinition> {
        self.order
            .iter()
            .filter_map(|name| {
                let binding = self.bindings.get(name)?;
                let decision = resolve_policy_from_cache(&binding.spec, &self.policies);
                if decision.mode == ToolMode::Disabled {
                    return None;
                }
                Some(binding.to_definition())
            })
            .collect()
    }

    /// Все известные реестру имена тулзов (включая отключённые).
    pub fn known_tool_names(&self) -> Vec<String> {
        self.order.clone()
    }

    /// Эффективный режим политики для тулза (с учётом `command_rules` для `shell_exec`).
    pub fn effective_mode(&self, spec: &ToolSpec, arguments: Option<&Value>) -> ToolMode {
        let decision = resolve_policy_from_cache(spec, &self.policies);
        if spec.name == SHELL_EXEC_TOOL_NAME
            && let Some(command) = arguments
                .and_then(|a| a.get("command"))
                .and_then(Value::as_str)
        {
            return resolve_shell_mode(decision.mode, command, decision.command_rules.as_ref());
        }
        decision.mode
    }
}

/// Параметры построения `ToolExecutorImpl` для одного хода.
pub struct ToolExecutorBuildInput {
    pub pool: PgPool,
    pub settings: Arc<Settings>,
    pub keyring: Arc<CryptoKeyring>,
    pub docker: Arc<DockerCli>,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub role_context: RoleContext,
    pub task_id: Option<Uuid>,
    pub step_id: Option<Uuid>,
    pub deadline: Option<DateTime<Utc>>,
    pub is_subagent: bool,
    pub allowed_tools: Option<Vec<String>>,
    pub providers: Vec<Arc<dyn ToolProvider>>,
    pub services: Arc<ToolServices>,
    pub approval_backend: Option<Arc<dyn ApprovalBackend>>,
}

/// Подготовленный вызов тулза из текущей итерации.
#[derive(Debug, Clone)]
struct PreparedCall {
    call_id: Uuid,
    provider_call_id: String,
    name: String,
    arguments: Value,
    arguments_redacted: Value,
    iteration: i32,
    arguments_error: Option<String>,
}

/// Основная реализация `berry_agent::TurnToolExecutor` для ходов и саб-агентов.
pub struct ToolExecutorImpl {
    pool: PgPool,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    workspace_id: Uuid,
    project_id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    role_context: RoleContext,
    deadline: Option<DateTime<Utc>>,
    is_subagent: bool,
    registry: TurnToolRegistry,
    services: Arc<ToolServices>,
    approval_backend: Option<Arc<dyn ApprovalBackend>>,
    secrets_cache: OnceCell<Vec<String>>,
    suspended: AtomicBool,
    closed: AtomicBool,
}

impl std::fmt::Debug for ToolExecutorImpl {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ToolExecutorImpl")
            .field("project_id", &self.project_id)
            .field("session_id", &self.session_id)
            .field("turn_id", &self.turn_id)
            .field("is_subagent", &self.is_subagent)
            .field("tools_count", &self.registry.known_tool_names().len())
            .finish()
    }
}

impl ToolExecutorImpl {
    /// Собирает `ToolExecutorImpl`: загружает `ProjectToolPolicy`, регистрирует `CoreToolProvider`
    /// и переданные доменные `ToolProvider`ы, при необходимости обнаруживает MCP-тулзы (вне БД tx)
    /// и применяет фильтры `RoleContext` / `allowed_tools`.
    pub async fn build(input: ToolExecutorBuildInput) -> Result<Self> {
        let bootstrap = ToolBootstrapContext {
            workspace_id: input.workspace_id,
            project_id: input.project_id,
            session_id: input.session_id,
            turn_id: input.turn_id,
            role_context: input.role_context.clone(),
            task_id: input.task_id,
            step_id: input.step_id,
            is_subagent: input.is_subagent,
        };

        let mut builder = ToolRegistryBuilder::new();
        CoreToolProvider
            .register_tools(&mut builder, &bootstrap)
            .await?;
        for provider in &input.providers {
            if provider.name() == "core" {
                continue;
            }
            provider.register_tools(&mut builder, &bootstrap).await?;
        }

        let mut excluded: HashSet<String> = builder.excluded().clone();
        for ex in &input.role_context.excluded_tools {
            excluded.insert(ex.clone());
        }
        let role_allow: Option<HashSet<String>> = input
            .role_context
            .allowed_tool_names
            .as_ref()
            .map(|list| list.iter().cloned().collect());
        let subagent_allow: Option<HashSet<String>> = input
            .allowed_tools
            .as_ref()
            .map(|list| list.iter().cloned().collect());

        let mut bindings = Vec::new();
        for spec in builder.specs() {
            if !is_tool_permitted(
                &spec.name,
                &excluded,
                role_allow.as_ref(),
                subagent_allow.as_ref(),
            ) {
                continue;
            }
            if let Some(handler) = builder.handlers().get(&spec.name) {
                bindings.push(ToolBinding::from_handler(Arc::clone(handler)));
            }
        }

        // Обнаружение MCP-тулзов (вне транзакции БД), если разрешено ролью.
        let allow_mcp = input.role_context.allow_mcp || input.role_context.role_key.is_none();
        if allow_mcp {
            let mcp_bindings = discover_mcp_tools_detached(
                &input.pool,
                input.project_id,
                &input.keyring,
                Arc::clone(&input.docker),
                &input.settings,
            )
            .await
            .unwrap_or_default();
            for mb in mcp_bindings {
                if is_tool_permitted(
                    &mb.spec.name,
                    &excluded,
                    role_allow.as_ref(),
                    subagent_allow.as_ref(),
                ) {
                    bindings.push(mb);
                }
            }
        }

        let policies = {
            let mut conn = input.pool.acquire().await?;
            load_project_policies(&mut conn, input.project_id).await?
        };

        let registry = TurnToolRegistry::new(bindings, policies);
        Ok(Self::from_registry(
            input.pool,
            input.settings,
            input.keyring,
            input.workspace_id,
            input.project_id,
            input.session_id,
            input.turn_id,
            input.role_context,
            input.deadline,
            input.is_subagent,
            registry,
            input.services,
            input.approval_backend,
        ))
    }

    /// Создаёт исполнитель напрямую из уже собранного `TurnToolRegistry` (удобно для тестов).
    #[allow(clippy::too_many_arguments)]
    pub fn from_registry(
        pool: PgPool,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        workspace_id: Uuid,
        project_id: Uuid,
        session_id: Uuid,
        turn_id: Uuid,
        role_context: RoleContext,
        deadline: Option<DateTime<Utc>>,
        is_subagent: bool,
        registry: TurnToolRegistry,
        services: Arc<ToolServices>,
        approval_backend: Option<Arc<dyn ApprovalBackend>>,
    ) -> Self {
        Self {
            pool,
            settings,
            keyring,
            workspace_id,
            project_id,
            session_id,
            turn_id,
            role_context,
            deadline,
            is_subagent,
            registry,
            services,
            approval_backend,
            secrets_cache: OnceCell::new(),
            suspended: AtomicBool::new(false),
            closed: AtomicBool::new(false),
        }
    }

    /// Возвращает ссылку на реестр тулзов текущего хода.
    pub fn registry(&self) -> &TurnToolRegistry {
        &self.registry
    }

    async fn project_secrets(&self) -> &[String] {
        self.secrets_cache
            .get_or_init(|| async {
                let Ok(mut conn) = self.pool.acquire().await else {
                    return Vec::new();
                };
                collect_project_secrets(&mut conn, self.project_id, &self.keyring)
                    .await
                    .unwrap_or_default()
            })
            .await
    }

    async fn prepare_batch(
        &self,
        calls: &[ToolCallInput],
        iteration: i32,
    ) -> Result<Vec<PreparedCall>> {
        if calls.is_empty() {
            return Ok(Vec::new());
        }
        let secrets = self.project_secrets().await;
        let mut prepared = Vec::with_capacity(calls.len());
        let mut tx = self.pool.begin().await?;
        let now = Utc::now();

        for req in calls {
            let binding = self.registry.get(&req.name);
            let kind = binding
                .map(|b| b.spec.kind.as_str())
                .unwrap_or(ToolKind::Builtin.as_str());
            let mcp_server_id = binding.and_then(|b| b.mcp_server_id);
            let seq = next_session_seq(&mut tx, self.session_id).await?;
            let call_id = Uuid::new_v4();
            let redacted_args = redact_arguments(&req.arguments, secrets);

            sqlx::query(
                "INSERT INTO agent_tool_calls \
                 (id, session_id, turn_id, seq, iteration, \"position\", provider_call_id, \
                  name, kind, arguments, arguments_redacted, status, is_error, mcp_server_id, created_at) \
                 VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, FALSE, $13, $14)",
            )
            .bind(call_id)
            .bind(self.session_id)
            .bind(self.turn_id)
            .bind(seq)
            .bind(iteration)
            .bind(req.position)
            .bind(&req.provider_call_id)
            .bind(&req.name)
            .bind(kind)
            .bind(&req.arguments)
            .bind(&redacted_args)
            .bind(TOOL_CALL_QUEUED)
            .bind(mcp_server_id)
            .bind(now)
            .execute(&mut *tx)
            .await?;

            prepared.push(PreparedCall {
                call_id,
                provider_call_id: req.provider_call_id.clone(),
                name: req.name.clone(),
                arguments: req.arguments.clone(),
                arguments_redacted: redacted_args,
                iteration,
                arguments_error: req.arguments_error.clone(),
            });
        }
        tx.commit().await?;
        Ok(prepared)
    }

    fn is_parallel_eligible(&self, call: &PreparedCall) -> bool {
        if call.arguments_error.is_some() {
            return false;
        }
        let Some(binding) = self.registry.get(&call.name) else {
            return false;
        };
        if !binding.spec.read_only {
            return false;
        }
        let mode = self
            .registry
            .effective_mode(&binding.spec, Some(&call.arguments));
        if mode != ToolMode::Allowed {
            return false;
        }
        validate_arguments(&call.arguments, &binding.spec.parameters).is_none()
    }

    async fn run_prepared_slice(
        &self,
        prepared: &[PreparedCall],
        allow_durable_suspend: bool,
        cancel: &CancellationToken,
        outputs: &mut Vec<ToolCallOutput>,
        executed_count: &mut usize,
    ) -> Result<SliceOutcome> {
        let flags: Vec<bool> = prepared
            .iter()
            .map(|c| self.is_parallel_eligible(c))
            .collect();
        let groups = partition_parallel_batches(&flags);

        for group in groups {
            if cancel.is_cancelled() {
                return Ok(SliceOutcome::Cancelled);
            }
            if group.parallel {
                let futs = group
                    .indices
                    .iter()
                    .map(|&idx| self.execute_single(&prepared[idx], allow_durable_suspend, cancel));
                let results = join_all(futs).await;
                for res in results {
                    match res? {
                        SingleOutcome::Completed(out) => {
                            *executed_count += 1;
                            outputs.push(out);
                        }
                        SingleOutcome::Suspended(trigger) => {
                            return Ok(SliceOutcome::Suspended(trigger));
                        }
                        SingleOutcome::Fatal(code) => {
                            return Ok(SliceOutcome::Fatal(code));
                        }
                    }
                }
            } else {
                for idx in group.indices {
                    if cancel.is_cancelled() {
                        return Ok(SliceOutcome::Cancelled);
                    }
                    match self
                        .execute_single(&prepared[idx], allow_durable_suspend, cancel)
                        .await?
                    {
                        SingleOutcome::Completed(out) => {
                            *executed_count += 1;
                            outputs.push(out);
                        }
                        SingleOutcome::Suspended(trigger) => {
                            return Ok(SliceOutcome::Suspended(trigger));
                        }
                        SingleOutcome::Fatal(code) => {
                            return Ok(SliceOutcome::Fatal(code));
                        }
                    }
                }
            }
        }
        Ok(SliceOutcome::Done)
    }

    async fn execute_single(
        &self,
        call: &PreparedCall,
        allow_durable_suspend: bool,
        cancel: &CancellationToken,
    ) -> Result<SingleOutcome> {
        let binding = self.registry.get(&call.name);
        let kind = binding
            .map(|b| b.spec.kind.as_str())
            .unwrap_or(ToolKind::Builtin.as_str());
        let mcp_server_id = binding.and_then(|b| b.mcp_server_id);

        if let Some(json_err) = &call.arguments_error {
            let msg = format!(
                "Невалидный JSON аргументов вызова {}: {json_err}. Исправь JSON и повтори вызов.",
                call.name
            );
            let out = self
                .reject_existing(
                    call,
                    kind,
                    ERROR_INVALID_JSON_ARGUMENTS,
                    &msg,
                    mcp_server_id,
                )
                .await?;
            return Ok(SingleOutcome::Completed(out));
        }

        let Some(binding) = binding else {
            let msg = format!("Тулз {} не найден в реестре хода", call.name);
            let out = self
                .reject_existing(
                    call,
                    ToolKind::Builtin.as_str(),
                    ERROR_TOOL_NOT_FOUND,
                    &msg,
                    None,
                )
                .await?;
            return Ok(SingleOutcome::Completed(out));
        };

        let mode = self
            .registry
            .effective_mode(&binding.spec, Some(&call.arguments));
        if mode == ToolMode::Disabled {
            let msg = format!("Тулз {} отключён политикой проекта", call.name);
            let out = self
                .reject_existing(call, kind, ERROR_TOOL_DISABLED, &msg, mcp_server_id)
                .await?;
            return Ok(SingleOutcome::Completed(out));
        }

        if let Some(problem) = validate_arguments(&call.arguments, &binding.spec.parameters) {
            let out = self
                .reject_existing(call, kind, ERROR_INVALID_ARGUMENTS, &problem, mcp_server_id)
                .await?;
            return Ok(SingleOutcome::Completed(out));
        }

        if mode == ToolMode::ApprovalRequired {
            if self.is_subagent || !allow_durable_suspend {
                let msg = format!(
                    "Саб-агент не поддерживает интерактивное подтверждение для {}; \
                     верни запрос родительскому агенту.",
                    call.name
                );
                let out = self
                    .reject_existing(
                        call,
                        kind,
                        ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
                        &msg,
                        mcp_server_id,
                    )
                    .await?;
                return Ok(SingleOutcome::Completed(out));
            }
            return Ok(SingleOutcome::Suspended(SuspendTrigger {
                kind: "tool_call".to_string(),
                tool_call_id: call.call_id,
                tool_name: call.name.clone(),
                payload: call.arguments_redacted.clone(),
            }));
        }

        self.activate_call(call, kind, TOOL_CALL_RUNNING).await?;
        self.invoke_binding(call, binding, allow_durable_suspend, cancel)
            .await
    }

    async fn invoke_binding(
        &self,
        call: &PreparedCall,
        binding: &ToolBinding,
        allow_durable_suspend: bool,
        cancel: &CancellationToken,
    ) -> Result<SingleOutcome> {
        let started = Instant::now();
        let kind = binding.spec.kind.as_str();
        // Прогреваем кэш секретов проекта до создания exec_ctx, чтобы потоковые чанки shell_exec всегда маскировались.
        let secrets = self.project_secrets().await;
        let exec_ctx = self.make_exec_context(call.call_id, &call.name, cancel.clone());

        let result: ToolExecResult = if let Some(handler) = &binding.handler {
            match handler.execute(&exec_ctx, call.arguments.clone()).await {
                Ok(r) => r,
                Err(err) => ToolExecResult::error(err.code, err.message),
            }
        } else if let (Some(server_id), Some(mcp_name)) =
            (binding.mcp_server_id, binding.mcp_tool_name.as_deref())
        {
            match &self.services.mcp {
                Some(mcp) => {
                    mcp.call_tool(&exec_ctx, server_id, mcp_name, call.arguments.clone())
                        .await
                }
                None => ToolExecResult::error("mcp_unavailable", "Сервис MCP недоступен")
                    .with_mcp_server_id(server_id),
            }
        } else {
            ToolExecResult::error(ERROR_TOOL_FAILED, "Обработчик тулза не зарегистрирован")
        };

        if let Some(fatal) = result.fatal_error_code {
            let safe_fatal = sanitize_error_code(Some(&fatal))
                .unwrap_or_else(|| ERROR_CODE_FALLBACK.to_string());
            let duration_ms = started.elapsed().as_millis().min(i32::MAX as u128) as i32;
            let (content, full_len, truncated) = self
                .sanitize_and_truncate(&result.content, call.call_id, false)
                .await;
            self.finish_call(
                call,
                kind,
                TOOL_CALL_FAILED,
                &content,
                true,
                Some(&safe_fatal),
                duration_ms,
                full_len,
                truncated,
                result.sandbox_run_id,
                result.subagent_session_id,
                result.mcp_server_id.or(binding.mcp_server_id),
            )
            .await?;
            return Ok(SingleOutcome::Fatal(safe_fatal));
        }

        if let Some(suspend) = result.suspend {
            if self.is_subagent || !allow_durable_suspend {
                let msg = format!(
                    "Саб-агент не поддерживает интерактивное ожидание для {}",
                    call.name
                );
                let out = self
                    .reject_existing(
                        call,
                        kind,
                        ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
                        &msg,
                        binding.mcp_server_id,
                    )
                    .await?;
                return Ok(SingleOutcome::Completed(out));
            }
            let safe_payload = redact_arguments(&suspend.payload, secrets);
            return Ok(SingleOutcome::Suspended(SuspendTrigger {
                kind: suspend.kind,
                tool_call_id: call.call_id,
                tool_name: call.name.clone(),
                payload: safe_payload,
            }));
        }

        let duration_ms = started.elapsed().as_millis().min(i32::MAX as u128) as i32;
        let preserve_tail = result.preserve_tail || call.name == SHELL_EXEC_TOOL_NAME;
        let (content, full_len, truncated) = self
            .sanitize_and_truncate(&result.content, call.call_id, preserve_tail)
            .await;
        let status = if result.is_error {
            TOOL_CALL_FAILED
        } else {
            TOOL_CALL_SUCCEEDED
        };
        let eff_mcp_id = result.mcp_server_id.or(binding.mcp_server_id);
        let safe_error_code = sanitize_error_code(result.error_code.as_deref());

        self.finish_call(
            call,
            kind,
            status,
            &content,
            result.is_error,
            safe_error_code.as_deref(),
            duration_ms,
            full_len,
            truncated || result.truncated,
            result.sandbox_run_id,
            result.subagent_session_id,
            eff_mcp_id,
        )
        .await?;

        record_tool_metrics(&call.name, kind, status, started.elapsed().as_secs_f64());

        Ok(SingleOutcome::Completed(ToolCallOutput {
            tool_call_id: call.call_id,
            provider_call_id: call.provider_call_id.clone(),
            name: call.name.clone(),
            status: status.to_string(),
            content,
            is_error: result.is_error,
            error_code: safe_error_code,
            duration_ms: Some(duration_ms),
            approval_id: None,
            sandbox_run_id: result.sandbox_run_id,
            subagent_session_id: result.subagent_session_id,
            mcp_server_id: eff_mcp_id,
        }))
    }

    async fn resume_pending_call(
        &self,
        row: &AgentToolCall,
        allow_durable_suspend: bool,
        cancel: &CancellationToken,
    ) -> Result<ResumeCallOutcome> {
        let backend = self.approval_backend.as_deref().ok_or_else(|| {
            AppError::service_unavailable("approval_unavailable", "Бэкенд подтверждений недоступен")
        })?;
        let secrets = self.project_secrets().await;
        let prepared = prepared_from_row(row, secrets);
        let binding = self.registry.get(&row.name);
        let kind = binding.map(|b| b.spec.kind.as_str()).unwrap_or(&row.kind);

        if row.name == "ask_human" {
            let decision = {
                let mut tx = self.pool.begin().await?;
                let info = backend
                    .check_question(&mut tx, self.workspace_id, row.turn_id)
                    .await?;
                tx.commit().await?;
                info
            }
            .ok_or_else(|| {
                AppError::service_unavailable(
                    "approval_unavailable",
                    "Вопрос для возобновления вызова не найден",
                )
            })?;

            if decision.status == APPROVAL_PENDING {
                return Ok(ResumeCallOutcome::StillSuspended(SuspendTrigger {
                    kind: "question".to_string(),
                    tool_call_id: row.id,
                    tool_name: row.name.clone(),
                    payload: prepared.arguments_redacted.clone(),
                }));
            }
            if decision.status == APPROVAL_EXPIRED {
                self.finish_call(
                    &prepared,
                    kind,
                    TOOL_CALL_FAILED,
                    "Срок ожидания ответа на вопрос истёк",
                    true,
                    Some(ERROR_QUESTION_TIMEOUT),
                    0,
                    0,
                    false,
                    None,
                    None,
                    row.mcp_server_id,
                )
                .await?;
                return Ok(ResumeCallOutcome::Fatal(ERROR_QUESTION_TIMEOUT.to_string()));
            }
            if decision.status == APPROVAL_CANCELLED {
                self.finish_call(
                    &prepared,
                    kind,
                    TOOL_CALL_CANCELLED,
                    "Вызов отменён вместе с ходом",
                    true,
                    None,
                    0,
                    0,
                    false,
                    None,
                    None,
                    row.mcp_server_id,
                )
                .await?;
                return Ok(ResumeCallOutcome::Cancelled);
            }

            let raw = serde_json::to_string(&json!({
                "question_id": decision.id.to_string(),
                "answer": decision.answer.unwrap_or_default(),
                "answered_by": decision.answered_by.map(|u| u.to_string()),
            }))
            .unwrap_or_default();
            let (content, full_len, truncated) =
                self.sanitize_and_truncate(&raw, row.id, false).await;
            self.finish_call(
                &prepared,
                kind,
                TOOL_CALL_SUCCEEDED,
                &content,
                false,
                None,
                0,
                full_len,
                truncated,
                None,
                None,
                row.mcp_server_id,
            )
            .await?;
            record_tool_metrics(&row.name, kind, TOOL_CALL_SUCCEEDED, 0.0);
            return Ok(ResumeCallOutcome::Completed(ToolCallOutput {
                tool_call_id: row.id,
                provider_call_id: prepared.provider_call_id,
                name: row.name.clone(),
                status: TOOL_CALL_SUCCEEDED.to_string(),
                content,
                is_error: false,
                error_code: None,
                duration_ms: Some(0),
                approval_id: row.approval_id,
                sandbox_run_id: None,
                subagent_session_id: None,
                mcp_server_id: row.mcp_server_id,
            }));
        }

        let approval_id = row.approval_id.ok_or_else(|| {
            AppError::service_unavailable(
                "approval_unavailable",
                "Запись approval для возобновления вызова не найдена",
            )
        })?;

        let decision = {
            let mut tx = self.pool.begin().await?;
            let info = backend
                .check_tool_approval(&mut tx, self.workspace_id, approval_id)
                .await?;
            tx.commit().await?;
            info
        }
        .ok_or_else(|| {
            AppError::service_unavailable("approval_unavailable", "Запрос подтверждения не найден")
        })?;

        if decision.status == APPROVAL_PENDING {
            let kind_str = if row.name == "request_acceptance" {
                "task_acceptance"
            } else {
                "tool_call"
            };
            return Ok(ResumeCallOutcome::StillSuspended(SuspendTrigger {
                kind: kind_str.to_string(),
                tool_call_id: row.id,
                tool_name: row.name.clone(),
                payload: prepared.arguments_redacted.clone(),
            }));
        }
        if decision.status == APPROVAL_EXPIRED {
            self.finish_call(
                &prepared,
                kind,
                TOOL_CALL_FAILED,
                "Срок ожидания подтверждения истёк",
                true,
                Some(ERROR_APPROVAL_TIMEOUT),
                0,
                0,
                false,
                None,
                None,
                row.mcp_server_id,
            )
            .await?;
            return Ok(ResumeCallOutcome::Fatal(ERROR_APPROVAL_TIMEOUT.to_string()));
        }
        if decision.status == APPROVAL_CANCELLED {
            self.finish_call(
                &prepared,
                kind,
                TOOL_CALL_CANCELLED,
                "Вызов отменён вместе с ходом",
                true,
                None,
                0,
                0,
                false,
                None,
                None,
                row.mcp_server_id,
            )
            .await?;
            return Ok(ResumeCallOutcome::Cancelled);
        }

        if row.name == "request_acceptance" {
            let payload = {
                let mut tx = self.pool.begin().await?;
                let val = backend
                    .finalize_acceptance_decision(&mut tx, self.workspace_id, approval_id)
                    .await?;
                tx.commit().await?;
                val
            };
            let raw = serde_json::to_string(&payload).unwrap_or_default();
            let (content, full_len, truncated) =
                self.sanitize_and_truncate(&raw, row.id, false).await;
            let approved = decision.status == APPROVAL_APPROVED;
            let status = if approved {
                TOOL_CALL_SUCCEEDED
            } else {
                TOOL_CALL_FAILED
            };
            let error_code = if approved {
                None
            } else {
                Some("acceptance_denied")
            };
            self.finish_call(
                &prepared,
                kind,
                status,
                &content,
                !approved,
                error_code,
                0,
                full_len,
                truncated,
                None,
                None,
                row.mcp_server_id,
            )
            .await?;
            record_tool_metrics(&row.name, kind, status, 0.0);
            return Ok(ResumeCallOutcome::Completed(ToolCallOutput {
                tool_call_id: row.id,
                provider_call_id: prepared.provider_call_id,
                name: row.name.clone(),
                status: status.to_string(),
                content,
                is_error: !approved,
                error_code: error_code.map(ToString::to_string),
                duration_ms: Some(0),
                approval_id: Some(approval_id),
                sandbox_run_id: None,
                subagent_session_id: None,
                mcp_server_id: row.mcp_server_id,
            }));
        }

        if decision.status == APPROVAL_DENIED {
            let comment = decision
                .comment
                .as_deref()
                .filter(|s| !s.is_empty())
                .unwrap_or("Вызов отклонён человеком");
            let (content, full_len, truncated) =
                self.sanitize_and_truncate(comment, row.id, false).await;
            self.finish_call(
                &prepared,
                kind,
                TOOL_CALL_DENIED,
                &content,
                true,
                Some(ERROR_APPROVAL_DENIED),
                0,
                full_len,
                truncated,
                None,
                None,
                row.mcp_server_id,
            )
            .await?;
            record_tool_metrics(&row.name, kind, TOOL_CALL_DENIED, 0.0);
            return Ok(ResumeCallOutcome::Completed(ToolCallOutput {
                tool_call_id: row.id,
                provider_call_id: prepared.provider_call_id,
                name: row.name.clone(),
                status: TOOL_CALL_DENIED.to_string(),
                content,
                is_error: true,
                error_code: Some(ERROR_APPROVAL_DENIED.to_string()),
                duration_ms: Some(0),
                approval_id: Some(approval_id),
                sandbox_run_id: None,
                subagent_session_id: None,
                mcp_server_id: row.mcp_server_id,
            }));
        }

        // APPROVED -> переводим в running и исполняем тулз.
        let Some(binding) = binding else {
            let msg = format!("Тулз {} не найден в реестре при возобновлении", row.name);
            let out = self
                .reject_existing(
                    &prepared,
                    kind,
                    ERROR_TOOL_NOT_FOUND,
                    &msg,
                    row.mcp_server_id,
                )
                .await?;
            return Ok(ResumeCallOutcome::Completed(out));
        };

        sqlx::query(
            "UPDATE agent_tool_calls SET status = $1, started_at = COALESCE(started_at, $2) WHERE id = $3",
        )
        .bind(TOOL_CALL_RUNNING)
        .bind(Utc::now())
        .bind(row.id)
        .execute(&self.pool)
        .await?;

        match self
            .invoke_binding(&prepared, binding, allow_durable_suspend, cancel)
            .await?
        {
            SingleOutcome::Completed(mut out) => {
                out.approval_id = Some(approval_id);
                Ok(ResumeCallOutcome::Completed(out))
            }
            SingleOutcome::Suspended(trigger) => Ok(ResumeCallOutcome::StillSuspended(trigger)),
            SingleOutcome::Fatal(code) => Ok(ResumeCallOutcome::Fatal(code)),
        }
    }

    async fn activate_call(&self, call: &PreparedCall, kind: &str, status: &str) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        let now = Utc::now();
        sqlx::query(
            "UPDATE agent_tool_calls SET status = $1, started_at = COALESCE(started_at, $2) WHERE id = $3",
        )
        .bind(status)
        .bind(now)
        .bind(call.call_id)
        .execute(&mut *tx)
        .await?;

        let _ = publish_event(
            &mut tx,
            &PublishInput::new(
                EVENT_TOOL_CALL_STARTED,
                format!("tool_call:{}:started", call.call_id),
                json!({
                    "entity_id": call.call_id.to_string(),
                    "session_id": self.session_id.to_string(),
                    "turn_id": self.turn_id.to_string(),
                    "name": call.name,
                    "kind": kind,
                    "iteration": call.iteration,
                }),
            )
            .with_workspace_id(self.workspace_id)
            .with_project_id(self.project_id),
        )
        .await?;

        let _ = append_stream_event(
            &mut tx,
            self.session_id,
            self.turn_id,
            STREAM_TOOL_CALL_STARTED,
            tool_call_started_data(
                call.call_id,
                self.turn_id,
                &call.name,
                kind,
                call.iteration,
                Some(status),
            ),
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    async fn reject_existing(
        &self,
        call: &PreparedCall,
        kind: &str,
        error_code: &str,
        message: &str,
        mcp_server_id: Option<Uuid>,
    ) -> Result<ToolCallOutput> {
        let safe_code = sanitize_error_code(Some(error_code))
            .unwrap_or_else(|| ERROR_CODE_FALLBACK.to_string());
        let (content, full_len, truncated) = self
            .sanitize_and_truncate(message, call.call_id, false)
            .await;
        self.finish_call(
            call,
            kind,
            TOOL_CALL_FAILED,
            &content,
            true,
            Some(&safe_code),
            0,
            full_len,
            truncated,
            None,
            None,
            mcp_server_id,
        )
        .await?;
        record_tool_metrics(&call.name, kind, TOOL_CALL_FAILED, 0.0);
        Ok(ToolCallOutput {
            tool_call_id: call.call_id,
            provider_call_id: call.provider_call_id.clone(),
            name: call.name.clone(),
            status: TOOL_CALL_FAILED.to_string(),
            content,
            is_error: true,
            error_code: Some(safe_code),
            duration_ms: Some(0),
            approval_id: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id,
        })
    }

    #[allow(clippy::too_many_arguments)]
    async fn finish_call(
        &self,
        call: &PreparedCall,
        kind: &str,
        status: &str,
        content: &str,
        is_error: bool,
        error_code: Option<&str>,
        duration_ms: i32,
        full_result_length: usize,
        truncated: bool,
        sandbox_run_id: Option<Uuid>,
        subagent_session_id: Option<Uuid>,
        mcp_server_id: Option<Uuid>,
    ) -> Result<()> {
        let safe_error_code = sanitize_error_code(error_code);
        let mut tx = self.pool.begin().await?;
        let now = Utc::now();
        sqlx::query(
            "UPDATE agent_tool_calls \
             SET status = $1, result = $2, is_error = $3, error_code = $4, duration_ms = $5, \
                 sandbox_run_id = COALESCE($6, sandbox_run_id), \
                 subagent_session_id = COALESCE($7, subagent_session_id), \
                 mcp_server_id = COALESCE($8, mcp_server_id), \
                 finished_at = $9 \
             WHERE id = $10",
        )
        .bind(status)
        .bind(content)
        .bind(is_error)
        .bind(safe_error_code.as_deref())
        .bind(duration_ms)
        .bind(sandbox_run_id)
        .bind(subagent_session_id)
        .bind(mcp_server_id)
        .bind(now)
        .bind(call.call_id)
        .execute(&mut *tx)
        .await?;

        let result_len = content.chars().count();
        let _ = publish_event(
            &mut tx,
            &PublishInput::new(
                EVENT_TOOL_CALL_COMPLETED,
                format!("tool_call:{}:completed", call.call_id),
                json!({
                    "entity_id": call.call_id.to_string(),
                    "session_id": self.session_id.to_string(),
                    "turn_id": self.turn_id.to_string(),
                    "name": call.name,
                    "kind": kind,
                    "status": status,
                    "duration_ms": duration_ms,
                    "result_length": result_len,
                    "full_result_length": full_result_length,
                    "truncated": truncated,
                    "error_code": safe_error_code.as_deref(),
                }),
            )
            .with_workspace_id(self.workspace_id)
            .with_project_id(self.project_id),
        )
        .await?;

        let _ = append_stream_event(
            &mut tx,
            self.session_id,
            self.turn_id,
            STREAM_TOOL_CALL_COMPLETED,
            tool_call_completed_data(
                call.call_id,
                self.turn_id,
                &call.name,
                kind,
                status,
                Some(duration_ms),
                Some(result_len),
                Some(full_result_length),
                Some(truncated),
                safe_error_code.as_deref(),
            ),
        )
        .await?;

        tx.commit().await?;
        Ok(())
    }

    fn make_exec_context(
        &self,
        tool_call_id: Uuid,
        tool_name: &str,
        cancel: CancellationToken,
    ) -> ToolExecContext {
        let emit_output_chunk = if tool_name == SHELL_EXEC_TOOL_NAME {
            let pool = self.pool.clone();
            let session_id = self.session_id;
            let turn_id = self.turn_id;
            let name = tool_name.to_string();
            let secrets = self.secrets_cache.get().cloned().unwrap_or_default();
            let sink: OutputChunkSink = Arc::new(move |stream: String, chunk: String| {
                let pool = pool.clone();
                let name = name.clone();
                let secrets = secrets.clone();
                Box::pin(async move {
                    let masked = redact_str_with_secrets(&chunk, &secrets);
                    let clipped: String = masked.chars().take(MAX_STREAM_CHUNK_CHARS).collect();
                    if clipped.is_empty() {
                        return;
                    }
                    if let Ok(mut tx) = pool.begin().await {
                        let _ = append_stream_event(
                            &mut tx,
                            session_id,
                            turn_id,
                            STREAM_TOOL_OUTPUT_CHUNK,
                            tool_output_chunk_data(tool_call_id, turn_id, &name, &stream, &clipped),
                        )
                        .await;
                        let _ = tx.commit().await;
                    }
                })
            });
            Some(sink)
        } else {
            None
        };

        ToolExecContext {
            workspace_id: self.workspace_id,
            project_id: self.project_id,
            session_id: self.session_id,
            turn_id: self.turn_id,
            tool_call_id,
            deadline: self.deadline,
            is_subagent: self.is_subagent,
            role_context: self.role_context.clone(),
            services: Arc::clone(&self.services),
            emit_output_chunk,
            cancel,
        }
    }

    async fn sanitize_and_truncate(
        &self,
        content: &str,
        call_id: Uuid,
        preserve_tail: bool,
    ) -> (String, usize, bool) {
        let secrets = self.project_secrets().await;
        let cleaned = redact_str_with_secrets(content, secrets);
        let full_length = cleaned.chars().count();
        let max_bytes = self.settings.tool_result_max_bytes;
        if cleaned.len() <= max_bytes {
            return (cleaned, full_length, false);
        }
        let spill_ref = spill_output_to_disk(
            Path::new(&self.settings.sandbox_root),
            self.turn_id,
            call_id,
            &cleaned,
        );
        let (truncated, _was_cut) =
            truncate_result_explicit(&cleaned, max_bytes, preserve_tail, spill_ref.as_deref());
        (truncated, full_length, true)
    }
}

#[async_trait]
impl TurnToolExecutor for ToolExecutorImpl {
    fn definitions(&self) -> Vec<ToolDefinition> {
        self.registry.definitions()
    }

    fn tool_mode(&self, name: &str) -> Option<ToolMode> {
        let binding = self.registry.get(name)?;
        Some(self.registry.effective_mode(&binding.spec, None))
    }

    fn known_tool_names(&self) -> Vec<String> {
        self.registry.known_tool_names()
    }

    async fn execute_batch(
        &self,
        calls: Vec<ToolCallInput>,
        iteration: i32,
        allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        let prepared = self.prepare_batch(&calls, iteration).await?;
        let mut outputs = Vec::with_capacity(prepared.len());
        let mut executed_count = 0usize;

        match self
            .run_prepared_slice(
                &prepared,
                allow_durable_suspend,
                &cancel,
                &mut outputs,
                &mut executed_count,
            )
            .await?
        {
            SliceOutcome::Done => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: None,
                failure_code: None,
            }),
            SliceOutcome::Cancelled => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: true,
                suspended: None,
                failure_code: None,
            }),
            SliceOutcome::Suspended(trigger) => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: Some(trigger),
                failure_code: None,
            }),
            SliceOutcome::Fatal(code) => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: None,
                failure_code: Some(code),
            }),
        }
    }

    async fn resume_batch(
        &self,
        existing_calls: Vec<AgentToolCall>,
        _iteration: i32,
        allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        // Прогреваем секреты проекта заранее, чтобы возобновлённый shell_exec маскировал потоковые чанки.
        let secrets = self.project_secrets().await;
        let mut outputs = Vec::with_capacity(existing_calls.len());
        let mut executed_count = 0usize;
        let mut queued_tail: Vec<PreparedCall> = Vec::new();

        for call in existing_calls {
            if cancel.is_cancelled() {
                return Ok(ToolBatchOutcome {
                    outputs,
                    executed_count,
                    cancelled: true,
                    suspended: None,
                    failure_code: None,
                });
            }
            if TERMINAL_TOOL_CALL_STATUSES.contains(&call.status.as_str()) {
                // Уже завершённый вызов `0..k-1` никогда не исполняется повторно!
                outputs.push(output_from_terminal_row(&call));
                continue;
            }
            if call.status == TOOL_CALL_PENDING_APPROVAL {
                match self
                    .resume_pending_call(&call, allow_durable_suspend, &cancel)
                    .await?
                {
                    ResumeCallOutcome::Completed(out) => {
                        executed_count += 1;
                        outputs.push(out);
                    }
                    ResumeCallOutcome::StillSuspended(trigger) => {
                        return Ok(ToolBatchOutcome {
                            outputs,
                            executed_count,
                            cancelled: false,
                            suspended: Some(trigger),
                            failure_code: None,
                        });
                    }
                    ResumeCallOutcome::Cancelled => {
                        return Ok(ToolBatchOutcome {
                            outputs,
                            executed_count,
                            cancelled: true,
                            suspended: None,
                            failure_code: None,
                        });
                    }
                    ResumeCallOutcome::Fatal(code) => {
                        return Ok(ToolBatchOutcome {
                            outputs,
                            executed_count,
                            cancelled: false,
                            suspended: None,
                            failure_code: Some(code),
                        });
                    }
                }
                continue;
            }
            queued_tail.push(prepared_from_row(&call, secrets));
        }

        if queued_tail.is_empty() {
            return Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: None,
                failure_code: None,
            });
        }

        match self
            .run_prepared_slice(
                &queued_tail,
                allow_durable_suspend,
                &cancel,
                &mut outputs,
                &mut executed_count,
            )
            .await?
        {
            SliceOutcome::Done => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: None,
                failure_code: None,
            }),
            SliceOutcome::Cancelled => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: true,
                suspended: None,
                failure_code: None,
            }),
            SliceOutcome::Suspended(trigger) => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: Some(trigger),
                failure_code: None,
            }),
            SliceOutcome::Fatal(code) => Ok(ToolBatchOutcome {
                outputs,
                executed_count,
                cancelled: false,
                suspended: None,
                failure_code: Some(code),
            }),
        }
    }

    async fn snapshot_wip(&self) -> Result<Option<String>> {
        let Some(sandbox) = self.services.sandbox.as_ref() else {
            return Ok(None);
        };
        sandbox.snapshot_wip(self.turn_id).await
    }

    async fn suspend_resources(&self) -> Result<()> {
        self.suspended.store(true, Ordering::SeqCst);
        if let Some(mcp) = self.services.mcp.as_ref() {
            mcp.close().await;
        }
        if let Some(sandbox) = self.services.sandbox.as_ref() {
            let _ = sandbox.stop(REASON_WAITING_HUMAN).await;
        }
        Ok(())
    }

    async fn close(&self) -> Result<()> {
        if self.closed.swap(true, Ordering::SeqCst) {
            return Ok(());
        }
        if self.suspended.load(Ordering::SeqCst) {
            return Ok(());
        }
        if let Ok(mut tx) = self.pool.begin().await {
            let _ = cancel_open_tool_calls(
                &mut tx,
                self.workspace_id,
                self.project_id,
                self.session_id,
                self.turn_id,
            )
            .await;
            if let Some(backend) = self.approval_backend.as_deref() {
                let _ = backend
                    .cancel_tool_approvals(&mut tx, self.workspace_id, self.turn_id)
                    .await;
            }
            let _ = tx.commit().await;
        }
        if let Some(mcp) = self.services.mcp.as_ref() {
            mcp.close().await;
        }
        if let Some(sandbox) = self.services.sandbox.as_ref() {
            let _ = sandbox.stop("turn_finished").await;
        }
        Ok(())
    }
}

enum SingleOutcome {
    Completed(ToolCallOutput),
    Suspended(SuspendTrigger),
    Fatal(String),
}

enum SliceOutcome {
    Done,
    Cancelled,
    Suspended(SuspendTrigger),
    Fatal(String),
}

enum ResumeCallOutcome {
    Completed(ToolCallOutput),
    StillSuspended(SuspendTrigger),
    Cancelled,
    Fatal(String),
}

// --- Чистые функции валидации, разбиения батчей, секретов, spillover и усечения ---

/// Группа смежных вызовов в батче: `parallel = true` для срезов из `>= 2` read-only вызовов.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BatchGroup {
    pub parallel: bool,
    pub indices: Vec<usize>,
}

/// Разбивает батч вызовов на смежные группы: подряд идущие `eligible` длины `>= 2`
/// исполняются параллельно (`join_all`), одиночные и мутирующие — последовательно.
pub fn partition_parallel_batches(eligible: &[bool]) -> Vec<BatchGroup> {
    let mut groups = Vec::new();
    let mut i = 0usize;
    while i < eligible.len() {
        if eligible[i] {
            let start = i;
            while i < eligible.len() && eligible[i] {
                i += 1;
            }
            let len = i - start;
            if len >= 2 {
                groups.push(BatchGroup {
                    parallel: true,
                    indices: (start..i).collect(),
                });
            } else {
                groups.push(BatchGroup {
                    parallel: false,
                    indices: vec![start],
                });
            }
        } else {
            groups.push(BatchGroup {
                parallel: false,
                indices: vec![i],
            });
            i += 1;
        }
    }
    groups
}

/// Проверяет аргументы вызова тулза по JSON Schema Draft 2020-12.
///
/// Возвращает все найденные ошибки в отсортированном детерминированном виде либо `None`,
/// если аргументы валидны.
pub fn validate_arguments(arguments: &Value, schema: &Value) -> Option<String> {
    if !arguments.is_object() {
        return Some("аргументы должны быть JSON-объектом".to_string());
    }
    let validator = match jsonschema::draft202012::new(schema) {
        Ok(v) => v,
        Err(err) => return Some(format!("некорректная схема параметров тулза: {err}")),
    };
    let mut errors: Vec<(String, String)> = validator
        .iter_errors(arguments)
        .map(|err| {
            let path = err
                .instance_path
                .to_string()
                .trim_start_matches('/')
                .replace('/', ".");
            (path, err.to_string())
        })
        .collect();
    if errors.is_empty() {
        return None;
    }
    errors.sort();
    let joined: Vec<String> = errors
        .into_iter()
        .map(|(path, msg)| {
            if path.is_empty() {
                msg
            } else {
                format!("{path}: {msg}")
            }
        })
        .collect();
    Some(joined.join("; "))
}

/// Сохраняет полный отредактированный вывод в `<sandbox_root>/spills/<turn_id>/<call_id>.log`
/// (не более `MAX_SPILL_BYTES` = 2 MiB) и возвращает ссылку `spill://<turn_id>/<call_id>.log`.
pub fn spill_output_to_disk(
    sandbox_root: &Path,
    turn_id: Uuid,
    call_id: Uuid,
    redacted_content: &str,
) -> Option<String> {
    let base = fs::canonicalize(sandbox_root).unwrap_or_else(|_| PathBuf::from(sandbox_root));
    let spill_dir = base.join("spills").join(turn_id.to_string());
    fs::create_dir_all(&spill_dir).ok()?;
    let target = spill_dir.join(format!("{call_id}.log"));
    let bytes = redacted_content.as_bytes();
    let capped = &bytes[..bytes.len().min(MAX_SPILL_BYTES)];
    fs::write(&target, capped).ok()?;
    Some(format!("spill://{turn_id}/{call_id}.log"))
}

/// Явно усекает результат вызова тулза до `max_bytes` UTF-8 байт с маркером пропуска
/// (и сохранением 40% начала + 60% хвоста при `preserve_tail = true`, напр. для `shell_exec`)
/// и ссылкой на spill-файл.
pub fn truncate_result_explicit(
    content: &str,
    max_bytes: usize,
    preserve_tail: bool,
    spill_ref: Option<&str>,
) -> (String, bool) {
    if max_bytes == 0 {
        return (String::new(), !content.is_empty());
    }
    let data = content.as_bytes();
    let total_bytes = data.len();
    if total_bytes <= max_bytes {
        return (content.to_string(), false);
    }

    let ref_suffix = spill_ref.map(|r| format!("; full={r}")).unwrap_or_default();

    if preserve_tail && max_bytes >= 80 {
        let marker_reserve = (max_bytes / 2).min(96 + ref_suffix.len());
        let content_budget = max_bytes.saturating_sub(marker_reserve).max(16);
        let (mut rendered, _cut, omitted) = truncate_head_tail(data, content_budget);
        let old_marker = format!("[... omitted {omitted} bytes ...]");
        let new_marker = format!("[... truncated: omitted {omitted} bytes{ref_suffix} ...]");
        rendered = rendered.replacen(&old_marker, &new_marker, 1);
        return (rendered, true);
    }

    let short_marker = format!("\n[... truncated: omitted {total_bytes} bytes{ref_suffix} ...]");
    if short_marker.len() >= max_bytes {
        let compact = format!("[... truncated {total_bytes}B ...]");
        if compact.len() <= max_bytes {
            return (compact, true);
        }
        return (utf8_prefix(content, max_bytes).to_string(), true);
    }

    let prefix_budget = max_bytes - short_marker.len();
    let mut prefix = utf8_prefix(content, prefix_budget);
    let omitted = total_bytes.saturating_sub(prefix.len());
    let final_marker = format!("\n[... truncated: omitted {omitted} bytes{ref_suffix} ...]");
    let overflow = (prefix.len() + final_marker.len()).saturating_sub(max_bytes);
    if overflow > 0 {
        prefix = utf8_prefix(content, prefix_budget.saturating_sub(overflow));
    }
    (format!("{prefix}{final_marker}"), true)
}

fn utf8_prefix(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// Собирает секреты ТОЛЬКО текущего проекта: токен/webhook репозитория и секреты MCP-серверов.
/// Ключи провайдеров моделей всего workspace не расшифровываются (их закрывает `redact_str`).
pub async fn collect_project_secrets(
    conn: &mut PgConnection,
    project_id: Uuid,
    keyring: &CryptoKeyring,
) -> Result<Vec<String>> {
    let mut secrets = Vec::new();
    if let Some(repo) = get_repository(conn, project_id).await? {
        if let Ok(cfg) = decrypt_repository_config(&repo, keyring)
            && let Some(tok) = cfg.token
            && tok.len() >= MIN_SECRET_LENGTH
        {
            secrets.push(tok);
        }
        if let Ok(Some(wh)) = decrypt_webhook_secret(&repo, keyring)
            && wh.len() >= MIN_SECRET_LENGTH
        {
            secrets.push(wh);
        }
    }
    for server in list_mcp_servers(conn, project_id).await? {
        if let Ok(headers) = decrypt_server_headers(&server, keyring) {
            for val in headers.into_values() {
                if val.len() >= MIN_SECRET_LENGTH {
                    // Для заголовков вида `Bearer <token>` / `Basic <token>` / `Token <token>`
                    // регистрируем также голый токен, чтобы он маскировался вне контекста заголовка.
                    if let Some((scheme, cred)) = val.split_once(char::is_whitespace)
                        && matches!(
                            scheme.to_ascii_lowercase().as_str(),
                            "bearer" | "basic" | "token"
                        )
                    {
                        let trimmed = cred.trim();
                        if trimmed.len() >= MIN_SECRET_LENGTH {
                            secrets.push(trimmed.to_string());
                        }
                    }
                    secrets.push(val);
                }
            }
        }
        if let Ok(env) = decrypt_server_env(&server, keyring) {
            for val in env.into_values() {
                if val.len() >= MIN_SECRET_LENGTH {
                    secrets.push(val);
                }
            }
        }
    }
    Ok(secrets)
}

/// Редактирует секреты проекта и шаблоны секретов в отображаемой копии аргументов вызова.
pub fn redact_arguments(arguments: &Value, secrets: &[String]) -> Value {
    let base = redact_value(arguments);
    redact_value_strings(&base, secrets)
}

fn redact_value_strings(value: &Value, secrets: &[String]) -> Value {
    match value {
        Value::String(s) => {
            let masked = redact_str_with_secrets(s, secrets);
            Value::String(redact_str(&masked))
        }
        Value::Array(arr) => Value::Array(
            arr.iter()
                .map(|v| redact_value_strings(v, secrets))
                .collect(),
        ),
        Value::Object(map) => {
            let mut out = serde_json::Map::with_capacity(map.len());
            for (k, v) in map {
                out.insert(k.clone(), redact_value_strings(v, secrets));
            }
            Value::Object(out)
        }
        other => other.clone(),
    }
}

#[derive(sqlx::FromRow)]
struct OpenToolCallRow {
    id: Uuid,
    name: String,
    kind: String,
    duration_ms: Option<i32>,
    result: Option<String>,
    error_code: Option<String>,
}

/// Переводит все открытые вызовы хода (`queued`, `pending_approval`, `running`) в `cancelled`.
pub async fn cancel_open_tool_calls(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
) -> Result<usize> {
    let rows: Vec<OpenToolCallRow> = sqlx::query_as(
        "SELECT id, name, kind, duration_ms, result, error_code \
         FROM agent_tool_calls \
         WHERE session_id = $1 AND turn_id = $2 \
           AND status IN ($3, $4, $5)",
    )
    .bind(session_id)
    .bind(turn_id)
    .bind(TOOL_CALL_QUEUED)
    .bind(TOOL_CALL_PENDING_APPROVAL)
    .bind(TOOL_CALL_RUNNING)
    .fetch_all(&mut *conn)
    .await?;

    let now = Utc::now();
    for row in &rows {
        sqlx::query("UPDATE agent_tool_calls SET status = $1, finished_at = $2 WHERE id = $3")
            .bind(TOOL_CALL_CANCELLED)
            .bind(now)
            .bind(row.id)
            .execute(&mut *conn)
            .await?;

        let rlen = row.result.as_deref().map_or(0, |s| s.chars().count());
        let safe_code = sanitize_error_code(row.error_code.as_deref());
        let _ = publish_event(
            conn,
            &PublishInput::new(
                EVENT_TOOL_CALL_COMPLETED,
                format!("tool_call:{}:completed", row.id),
                json!({
                    "entity_id": row.id.to_string(),
                    "session_id": session_id.to_string(),
                    "turn_id": turn_id.to_string(),
                    "name": row.name,
                    "kind": row.kind,
                    "status": TOOL_CALL_CANCELLED,
                    "duration_ms": row.duration_ms,
                    "result_length": rlen,
                    "full_result_length": rlen,
                    "truncated": false,
                    "error_code": safe_code.as_deref(),
                }),
            )
            .with_workspace_id(workspace_id)
            .with_project_id(project_id),
        )
        .await?;

        let _ = append_stream_event(
            conn,
            session_id,
            turn_id,
            STREAM_TOOL_CALL_COMPLETED,
            tool_call_completed_data(
                row.id,
                turn_id,
                &row.name,
                &row.kind,
                TOOL_CALL_CANCELLED,
                row.duration_ms,
                Some(rlen),
                Some(rlen),
                Some(false),
                safe_code.as_deref(),
            ),
        )
        .await?;
    }
    Ok(rows.len())
}

fn is_tool_permitted(
    name: &str,
    excluded: &HashSet<String>,
    role_allow: Option<&HashSet<String>>,
    subagent_allow: Option<&HashSet<String>>,
) -> bool {
    if excluded.contains(name) {
        return false;
    }
    if let Some(allowed) = role_allow
        && !allowed.contains(name)
    {
        return false;
    }
    if let Some(allowed) = subagent_allow
        && !allowed.contains(name)
    {
        return false;
    }
    true
}

fn prepared_from_row(row: &AgentToolCall, secrets: &[String]) -> PreparedCall {
    let arguments_redacted = row
        .arguments_redacted
        .clone()
        .unwrap_or_else(|| redact_arguments(&row.arguments, secrets));
    PreparedCall {
        call_id: row.id,
        provider_call_id: row
            .provider_call_id
            .clone()
            .unwrap_or_else(|| row.id.to_string()),
        name: row.name.clone(),
        arguments: row.arguments.clone(),
        arguments_redacted,
        iteration: row.iteration,
        arguments_error: None,
    }
}

fn output_from_terminal_row(row: &AgentToolCall) -> ToolCallOutput {
    ToolCallOutput {
        tool_call_id: row.id,
        provider_call_id: row
            .provider_call_id
            .clone()
            .unwrap_or_else(|| row.id.to_string()),
        name: row.name.clone(),
        status: row.status.clone(),
        content: row.result.clone().unwrap_or_default(),
        is_error: row.is_error,
        error_code: row.error_code.clone(),
        duration_ms: row.duration_ms,
        approval_id: row.approval_id,
        sandbox_run_id: row.sandbox_run_id,
        subagent_session_id: row.subagent_session_id,
        mcp_server_id: row.mcp_server_id,
    }
}

/// Нормализует label `tool` для Prometheus-метрик (ограничивает кардинальность MCP/саб-агентов).
pub fn tool_metric_label<'a>(tool_name: &'a str, kind: &str) -> &'a str {
    match kind {
        "mcp" => "mcp",
        "subagent" => "subagent",
        _ => tool_name,
    }
}

fn record_tool_metrics(tool_name: &str, kind: &str, result: &str, duration_secs: f64) {
    let label = tool_metric_label(tool_name, kind);
    let reg = metrics();
    reg.inc_counter(
        "agent_tool_calls_total",
        &[("tool", label), ("kind", kind), ("result", result)],
    );
    reg.observe_histogram(
        "agent_tool_call_duration_seconds",
        &[("tool", label), ("kind", kind)],
        duration_secs,
    );
}

/// Преобразует срез `ToolSpec` в отсортированный `BTreeMap` для удобства композиции.
pub fn index_specs(specs: Vec<ToolSpec>) -> BTreeMap<String, ToolSpec> {
    specs.into_iter().map(|s| (s.name.clone(), s)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::catalog::{read_file_spec, shell_exec_spec};

    #[test]
    fn json_schema_validation_collects_all_errors_and_rejects_extra_props() {
        let schema = read_file_spec().parameters;

        assert!(validate_arguments(&json!({ "path": "src/lib.rs" }), &schema).is_none());
        assert!(
            validate_arguments(
                &json!({ "path": "src/lib.rs", "offset_line": 10, "limit_lines": 50 }),
                &schema
            )
            .is_none()
        );

        let err = validate_arguments(
            &json!({ "offset_line": 0, "limit_lines": 99999, "extra": true }),
            &schema,
        )
        .expect("must fail validation");
        // Содержит ошибки по нескольким полям одновременно.
        assert!(err.contains("offset_line"));
        assert!(err.contains("limit_lines"));
        assert!(err.contains("path") || err.contains("extra"));

        let shell_schema = shell_exec_spec().parameters;
        assert!(
            validate_arguments(
                &json!({ "command": "cargo test", "timeout_seconds": 60 }),
                &shell_schema
            )
            .is_none()
        );
        assert!(validate_arguments(&json!("not-an-object"), &shell_schema).is_some());
    }

    #[test]
    fn spillover_truncation_preserves_head_and_tail_for_shell_and_writes_spill_file() {
        let tmp = tempfile::tempdir().unwrap();
        let turn_id = Uuid::new_v4();
        let call_id = Uuid::new_v4();
        let big = format!("HEAD_MARKER\n{}\nTAIL_TRACEBACK_MARKER", "x".repeat(4000));
        let spill_ref = spill_output_to_disk(tmp.path(), turn_id, call_id, &big)
            .expect("spill file must be created");
        assert_eq!(spill_ref, format!("spill://{turn_id}/{call_id}.log"));
        let disk_path = tmp
            .path()
            .join("spills")
            .join(turn_id.to_string())
            .join(format!("{call_id}.log"));
        assert_eq!(fs::read_to_string(&disk_path).unwrap(), big);

        let (shell_cut, was_cut) = truncate_result_explicit(&big, 300, true, Some(&spill_ref));
        assert!(was_cut);
        assert!(shell_cut.contains("HEAD_MARKER"));
        assert!(shell_cut.contains("TAIL_TRACEBACK_MARKER"));
        assert!(shell_cut.contains(&spill_ref));

        let (plain_cut, was_plain_cut) =
            truncate_result_explicit(&big, 300, false, Some(&spill_ref));
        assert!(was_plain_cut);
        assert!(plain_cut.contains("HEAD_MARKER"));
        assert!(!plain_cut.contains("TAIL_TRACEBACK_MARKER"));
        assert!(plain_cut.contains(&spill_ref));
        assert!(plain_cut.len() <= 300);
    }

    #[test]
    fn redact_arguments_masks_project_secrets_and_bearer_tokens() {
        let secrets = vec!["ghp_super_secret_token_12345".to_string()];
        let args = json!({
            "command": "curl -H 'Authorization: Bearer sk-live-secret999' https://api.example.com",
            "nested": { "token": "ghp_super_secret_token_12345" }
        });
        let redacted = redact_arguments(&args, &secrets);
        let s = serde_json::to_string(&redacted).unwrap();
        assert!(!s.contains("ghp_super_secret_token_12345"));
        assert!(!s.contains("sk-live-secret999"));
    }

    #[test]
    fn parallel_batch_partitioning_groups_contiguous_read_only_slices() {
        // [R, R, W, R, R, R, W, R] -> [par(0,1), seq(2), par(3,4,5), seq(6), seq(7)]
        let groups =
            partition_parallel_batches(&[true, true, false, true, true, true, false, true]);
        assert_eq!(
            groups,
            vec![
                BatchGroup {
                    parallel: true,
                    indices: vec![0, 1]
                },
                BatchGroup {
                    parallel: false,
                    indices: vec![2]
                },
                BatchGroup {
                    parallel: true,
                    indices: vec![3, 4, 5]
                },
                BatchGroup {
                    parallel: false,
                    indices: vec![6]
                },
                BatchGroup {
                    parallel: false,
                    indices: vec![7]
                },
            ]
        );
    }

    #[test]
    fn tool_metric_label_bounds_cardinality() {
        assert_eq!(tool_metric_label("read_file", "builtin"), "read_file");
        assert_eq!(tool_metric_label("mcp__gh__issues", "mcp"), "mcp");
        assert_eq!(tool_metric_label("subagent_spawn", "subagent"), "subagent");
    }

    #[test]
    fn sanitize_error_code_enforces_strict_allowlist_and_blocks_secrets() {
        assert_eq!(sanitize_error_code(None), None);
        assert_eq!(
            sanitize_error_code(Some("invalid_arguments")).as_deref(),
            Some("invalid_arguments")
        );
        assert_eq!(
            sanitize_error_code(Some("mcp.timeout-1")).as_deref(),
            Some("mcp.timeout-1")
        );
        // Сырой вывод / секрет / пробелы / длинные строки заменяются на "tool_error".
        assert_eq!(
            sanitize_error_code(Some("Код выхода: 1\nGH_TOKEN=ghp_secret1234567890")).as_deref(),
            Some("tool_error")
        );
        assert_eq!(
            sanitize_error_code(Some("UPPERCASE_CODE")).as_deref(),
            Some("tool_error")
        );
        assert_eq!(sanitize_error_code(Some("")).as_deref(), Some("tool_error"));
        let too_long = "a".repeat(65);
        assert_eq!(
            sanitize_error_code(Some(&too_long)).as_deref(),
            Some("tool_error")
        );
    }

    #[test]
    fn prepared_from_row_redacts_arguments_when_redacted_column_missing() {
        let now = Utc::now();
        let row = AgentToolCall {
            id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            turn_id: Uuid::new_v4(),
            seq: 1,
            iteration: 1,
            position: 0,
            provider_call_id: Some("call_1".to_string()),
            name: "shell_exec".to_string(),
            kind: "builtin".to_string(),
            arguments: json!({"command": "curl -H 'Authorization: Bearer super_secret_tok_999' https://example.com"}),
            arguments_redacted: None,
            status: TOOL_CALL_PENDING_APPROVAL.to_string(),
            result: None,
            is_error: false,
            error_code: None,
            duration_ms: None,
            approval_id: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id: None,
            started_at: None,
            finished_at: None,
            created_at: now,
        };
        let secrets = vec!["super_secret_tok_999".to_string()];
        let prepared = prepared_from_row(&row, &secrets);
        let payload_str = serde_json::to_string(&prepared.arguments_redacted).unwrap();
        assert!(!payload_str.contains("super_secret_tok_999"));
        // Исходные аргументы для реального исполнения после approve сохраняются.
        assert!(
            prepared
                .arguments
                .get("command")
                .and_then(Value::as_str)
                .unwrap()
                .contains("super_secret_tok_999")
        );
    }
}
