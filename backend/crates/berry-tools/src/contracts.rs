//! Контракты слоя тулзов `berry-tools`: правила команд, трейты обработчиков, провайдеров
//! и обратных хуков (`ApprovalBackend`, `TaskGitHook`, `SubagentSpawner`), а также общие
//! константы статусов, транспортов, провайдеров и доменных событий.

use std::collections::{BTreeMap, HashSet};
use std::future::Future;
use std::pin::Pin;
use std::sync::{Arc, LazyLock};

use async_trait::async_trait;
use berry_agent::{RoleContext, ToolDefinition, ToolMode, ToolSpec};
use berry_core::{AppError, Result};
use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::git::{GitToolService, PullRequest};
use crate::mcp::McpToolService;
use crate::sandbox::manager::SandboxManagerImpl;

// --- Константы статусов подтверждений, песочницы, MCP, git и проектных сред ---

/// Подтверждение ожидает решения человека.
pub const APPROVAL_PENDING: &str = "pending";
/// Подтверждение одобрено человеком.
pub const APPROVAL_APPROVED: &str = "approved";
/// Подтверждение отклонено человеком.
pub const APPROVAL_DENIED: &str = "denied";
/// Срок ожидания подтверждения истёк.
pub const APPROVAL_EXPIRED: &str = "expired";
/// Подтверждение отменено.
pub const APPROVAL_CANCELLED: &str = "cancelled";
/// Все допустимые статусы подтверждений.
pub const APPROVAL_STATUSES: &[&str] = &[
    APPROVAL_PENDING,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
];

/// Песочница создаётся.
pub const SANDBOX_CREATING: &str = "creating";
/// Песочница запущена и готова к командам.
pub const SANDBOX_RUNNING: &str = "running";
/// Песочница останавливается.
pub const SANDBOX_STOPPING: &str = "stopping";
/// Песочница остановлена.
pub const SANDBOX_STOPPED: &str = "stopped";
/// Запуск песочницы завершился ошибкой.
pub const SANDBOX_FAILED: &str = "failed";
/// Все допустимые статусы `sandbox_runs`.
pub const SANDBOX_STATUSES: &[&str] = &[
    SANDBOX_CREATING,
    SANDBOX_RUNNING,
    SANDBOX_STOPPING,
    SANDBOX_STOPPED,
    SANDBOX_FAILED,
];
/// Активные (живые) статусы песочницы.
pub const LIVE_SANDBOX_STATUSES: &[&str] = &[SANDBOX_CREATING, SANDBOX_RUNNING, SANDBOX_STOPPING];

/// Режим Docker: локальный rootful сокет (только dev/test).
pub const SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL: &str = "local_rootful";
/// Режим Docker: локальный rootless демон.
pub const SANDBOX_DOCKER_MODE_ROOTLESS: &str = "rootless";
/// Режим Docker: удалённый демон по TLS.
pub const SANDBOX_DOCKER_MODE_REMOTE: &str = "remote";
/// Режим Docker: ограниченный socket proxy (только dev/test).
pub const SANDBOX_DOCKER_MODE_PROXY: &str = "proxy";
/// Неизвестный режим демона (legacy-записи).
pub const SANDBOX_DOCKER_MODE_UNKNOWN: &str = "unknown";
/// Все допустимые режимы Docker-демона песочницы.
pub const SANDBOX_DOCKER_MODES: &[&str] = &[
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SANDBOX_DOCKER_MODE_ROOTLESS,
    SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_PROXY,
];

/// HTTP/SSE транспорт MCP-сервера.
pub const MCP_TRANSPORT_HTTP: &str = "http";
/// Изолированный контейнерный stdio транспорт MCP-сервера.
pub const MCP_TRANSPORT_STDIO: &str = "stdio";
/// Допустимые транспорты MCP.
pub const MCP_TRANSPORTS: &[&str] = &[MCP_TRANSPORT_HTTP, MCP_TRANSPORT_STDIO];

/// Сетевой режим stdio MCP: без сети (`--network none`).
pub const MCP_NETWORK_NONE: &str = "none";
/// Сетевой режим stdio MCP: выход только через Berry Egress Proxy.
pub const MCP_NETWORK_EGRESS_PROXY: &str = "egress_proxy";
/// Допустимые сетевые режимы stdio MCP.
pub const MCP_NETWORK_MODES: &[&str] = &[MCP_NETWORK_NONE, MCP_NETWORK_EGRESS_PROXY];

/// Git-провайдер GitHub / GitHub Enterprise.
pub const GIT_PROVIDER_GITHUB: &str = "github";
/// Git-провайдер GitLab.
pub const GIT_PROVIDER_GITLAB: &str = "gitlab";
/// Git-провайдер Gitea / Forgejo.
pub const GIT_PROVIDER_GITEA: &str = "gitea";
/// Все поддерживаемые git-провайдеры.
pub const GIT_PROVIDERS: &[&str] = &[GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB, GIT_PROVIDER_GITEA];

/// Статус сборки среды: не запускалась.
pub const ENV_BUILD_IDLE: &str = "idle";
/// Статус сборки среды: идёт сборка.
pub const ENV_BUILD_BUILDING: &str = "building";
/// Статус сборки среды: образ готов.
pub const ENV_BUILD_READY: &str = "ready";
/// Статус сборки среды: сборка завершилась ошибкой.
pub const ENV_BUILD_FAILED: &str = "failed";
/// Допустимые статусы `project_environments.build_status`.
pub const ENV_BUILD_STATUSES: &[&str] = &[
    ENV_BUILD_IDLE,
    ENV_BUILD_BUILDING,
    ENV_BUILD_READY,
    ENV_BUILD_FAILED,
];

// --- Типы доменных событий слоя tools (соответствуют `berry-events`) ---

pub const EVENT_TOOL_CALL_STARTED: &str = "tool.call_started";
pub const EVENT_TOOL_CALL_COMPLETED: &str = "tool.call_completed";
pub const EVENT_TOOL_POLICY_UPDATED: &str = "tool.policy_updated";
pub const EVENT_SANDBOX_RUN_STARTED: &str = "sandbox.run_started";
pub const EVENT_SANDBOX_RUN_STOPPED: &str = "sandbox.run_stopped";
pub const EVENT_SANDBOX_RUN_FAILED: &str = "sandbox.run_failed";
pub const EVENT_REPOSITORY_CONFIGURED: &str = "repository.configured";
pub const EVENT_REPOSITORY_UPDATED: &str = "repository.updated";
pub const EVENT_REPOSITORY_REMOVED: &str = "repository.removed";
pub const EVENT_GIT_PULL_REQUEST_OPENED: &str = "git.pull_request_opened";
pub const EVENT_GIT_PULL_REQUEST_UPDATED: &str = "git.pull_request_updated";
pub const EVENT_ENVIRONMENT_CONFIGURED: &str = "environment.configured";
pub const EVENT_ENVIRONMENT_BUILT: &str = "environment.built";
pub const EVENT_MCP_SERVER_CREATED: &str = "mcp.server_created";
pub const EVENT_MCP_SERVER_UPDATED: &str = "mcp.server_updated";
pub const EVENT_MCP_SERVER_DELETED: &str = "mcp.server_deleted";

// --- Ограничения правил команд `shell_exec` ---

/// Максимум regex-шаблонов в одной корзине (`allow`/`approval`/`deny`).
pub const MAX_COMMAND_PATTERNS_PER_BUCKET: usize = 32;
/// Максимальная длина одного regex-шаблона команды (в символах).
pub const MAX_COMMAND_PATTERN_LENGTH: usize = 256;

/// Эвристика отсечения ReDoS с вложенными квантификаторами вида `(a+)+`, `(.+)*`, `(.*){2,}`.
static REDOS_NESTED_QUANTIFIER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\([^)]*[+*][^)]*\)[+*?{]").expect("valid ReDoS heuristic regex"));

/// Набор regex-правил фильтрации команд для `shell_exec`.
///
/// Приоритет вычисления режима:
/// 1. `ToolMode::Disabled` (тулз отключён) -> `Disabled`.
/// 2. Совпадение с `deny_patterns` -> `Disabled`.
/// 3. Совпадение с `approval_patterns` -> `ApprovalRequired`.
/// 4. Совпадение с `allow_patterns` -> `Allowed`.
/// 5. Иначе действует `base_mode`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CommandRules {
    #[serde(default)]
    pub allow_patterns: Vec<String>,
    #[serde(default)]
    pub approval_patterns: Vec<String>,
    #[serde(default)]
    pub deny_patterns: Vec<String>,
}

impl CommandRules {
    /// Возвращает `true`, если ни в одной корзине нет правил.
    pub fn is_empty(&self) -> bool {
        self.allow_patterns.is_empty()
            && self.approval_patterns.is_empty()
            && self.deny_patterns.is_empty()
    }

    /// Проверяет и нормализует все шаблоны правил команд:
    /// - не более 32 шаблонов на корзину;
    /// - каждый шаблон непустой и длиной <= 256 символов;
    /// - отклоняет ReDoS-паттерны с вложенными квантификаторами;
    /// - проверяет синтаксис через `regex::Regex::new`.
    ///
    /// Возвращает `Ok(None)`, если все корзины пусты.
    pub fn validate(&self) -> Result<Option<Self>> {
        let allow_patterns = validate_bucket("allow_patterns", &self.allow_patterns)?;
        let approval_patterns = validate_bucket("approval_patterns", &self.approval_patterns)?;
        let deny_patterns = validate_bucket("deny_patterns", &self.deny_patterns)?;

        let normalized = Self {
            allow_patterns,
            approval_patterns,
            deny_patterns,
        };
        if normalized.is_empty() {
            Ok(None)
        } else {
            Ok(Some(normalized))
        }
    }

    /// Разбирает и строго валидирует JSON-значение `command_rules` (отклоняя неизвестные ключи).
    pub fn from_json_validated(raw: Option<&Value>) -> Result<Option<Self>> {
        let Some(val) = raw else {
            return Ok(None);
        };
        if val.is_null() {
            return Ok(None);
        }
        let Some(obj) = val.as_object() else {
            return Err(AppError::validation(
                "command_rules должен быть JSON-объектом",
            ));
        };
        let allowed_keys: HashSet<&str> =
            HashSet::from(["allow_patterns", "approval_patterns", "deny_patterns"]);
        let mut unknown: Vec<&str> = obj
            .keys()
            .map(String::as_str)
            .filter(|k| !allowed_keys.contains(k))
            .collect();
        if !unknown.is_empty() {
            unknown.sort_unstable();
            return Err(AppError::validation(format!(
                "Неизвестные ключи в command_rules: {}",
                unknown.join(", ")
            )));
        }

        let allow_patterns = extract_string_list(obj, "allow_patterns")?;
        let approval_patterns = extract_string_list(obj, "approval_patterns")?;
        let deny_patterns = extract_string_list(obj, "deny_patterns")?;

        Self {
            allow_patterns,
            approval_patterns,
            deny_patterns,
        }
        .validate()
    }

    /// Разбирает сохранённый JSONB из БД без строгой ошибки при пустых значениях.
    pub fn from_stored_json(raw: Option<&Value>) -> Option<Self> {
        let obj = raw?.as_object()?;
        let extract = |key: &str| -> Vec<String> {
            obj.get(key)
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default()
        };
        let rules = Self {
            allow_patterns: extract("allow_patterns"),
            approval_patterns: extract("approval_patterns"),
            deny_patterns: extract("deny_patterns"),
        };
        if rules.is_empty() { None } else { Some(rules) }
    }

    /// Преобразует правила в JSONB-объект.
    pub fn to_json_value(&self) -> Value {
        json!({
            "allow_patterns": self.allow_patterns,
            "approval_patterns": self.approval_patterns,
            "deny_patterns": self.deny_patterns,
        })
    }

    /// Вычисляет эффективный режим для конкретной команды `shell_exec`.
    ///
    /// Приоритет: `Disabled` > `deny_patterns` > `approval_patterns` > `allow_patterns` > `base_mode`.
    pub fn evaluate(&self, base_mode: ToolMode, command: &str) -> ToolMode {
        if base_mode == ToolMode::Disabled {
            return ToolMode::Disabled;
        }
        if matches_any_pattern(&self.deny_patterns, command) {
            return ToolMode::Disabled;
        }
        if matches_any_pattern(&self.approval_patterns, command) {
            return ToolMode::ApprovalRequired;
        }
        if matches_any_pattern(&self.allow_patterns, command) {
            return ToolMode::Allowed;
        }
        base_mode
    }
}

/// Вычисляет эффективный режим `shell_exec` с опциональными правилами `CommandRules`.
pub fn evaluate_command_mode(
    base_mode: ToolMode,
    command: &str,
    rules: Option<&CommandRules>,
) -> ToolMode {
    match rules {
        Some(r) => r.evaluate(base_mode, command),
        None => base_mode,
    }
}

/// Проверяет наличие подозрительных вложенных квантификаторов (ReDoS).
pub fn has_redos_nested_quantifier(pattern: &str) -> bool {
    REDOS_NESTED_QUANTIFIER_RE.is_match(pattern)
}

fn extract_string_list(obj: &Map<String, Value>, key: &str) -> Result<Vec<String>> {
    let Some(raw) = obj.get(key) else {
        return Ok(Vec::new());
    };
    if raw.is_null() {
        return Ok(Vec::new());
    }
    let Some(arr) = raw.as_array() else {
        return Err(AppError::validation(format!(
            "Поле command_rules.{key} должно быть списком строк"
        )));
    };
    let mut out = Vec::with_capacity(arr.len());
    for (idx, item) in arr.iter().enumerate() {
        let Some(s) = item.as_str() else {
            return Err(AppError::validation(format!(
                "command_rules.{key}[{idx}] должна быть непустой строкой"
            )));
        };
        out.push(s.to_string());
    }
    Ok(out)
}

fn validate_bucket(key: &str, raw: &[String]) -> Result<Vec<String>> {
    if raw.len() > MAX_COMMAND_PATTERNS_PER_BUCKET {
        return Err(AppError::validation(format!(
            "Слишком много шаблонов в command_rules.{key} (максимум {MAX_COMMAND_PATTERNS_PER_BUCKET})"
        )));
    }
    let mut cleaned = Vec::with_capacity(raw.len());
    for (idx, item) in raw.iter().enumerate() {
        let pattern = item.trim();
        if pattern.is_empty() {
            return Err(AppError::validation(format!(
                "command_rules.{key}[{idx}] должна быть непустой строкой"
            )));
        }
        if pattern.chars().count() > MAX_COMMAND_PATTERN_LENGTH {
            return Err(AppError::validation(format!(
                "Шаблон command_rules.{key}[{idx}] длиннее {MAX_COMMAND_PATTERN_LENGTH} символов"
            )));
        }
        if has_redos_nested_quantifier(pattern) {
            return Err(AppError::validation(format!(
                "Шаблон command_rules.{key}[{idx}] отклонён защитой от ReDoS"
            )));
        }
        if let Err(err) = Regex::new(pattern) {
            return Err(AppError::validation(format!(
                "Некорректное регулярное выражение в command_rules.{key}[{idx}]: {err}"
            )));
        }
        cleaned.push(pattern.to_string());
    }
    Ok(cleaned)
}

fn matches_any_pattern(patterns: &[String], text: &str) -> bool {
    patterns
        .iter()
        .any(|p| Regex::new(p).is_ok_and(|re| re.is_match(text)))
}

// --- Контекст исполнения, результаты и трейты тулзов ---

/// Асинхронный колбэк потоковой доставки чанков вывода команды `(stream_name, chunk_text)`.
pub type OutputChunkSink =
    Arc<dyn Fn(String, String) -> Pin<Box<dyn Future<Output = ()> + Send>> + Send + Sync>;

/// Запрос двухфазной приостановки хода от HITL-тулза (`ask_human`, `request_acceptance`, `tool_call`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SuspendRequest {
    /// Вид ожидания: `"tool_call"`, `"question"`, `"task_acceptance"`.
    pub kind: String,
    /// Полезная нагрузка ожидания (аргументы вызова, текст вопроса, summary приёмки).
    pub payload: Value,
}

/// Результат исполнения одного вызова тулза обработчиком `ToolHandler`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolExecResult {
    pub content: String,
    pub is_error: bool,
    pub error_code: Option<String>,
    pub truncated: bool,
    pub full_length: Option<usize>,
    pub preserve_tail: bool,
    pub output_ref: Option<String>,
    /// Если задано — исполнитель прерывает батч и переводит ход в durable `waiting_human`.
    pub suspend: Option<SuspendRequest>,
    /// Если задано — фатальная ошибка, завершающая ход целиком (`approval_timeout`, `question_timeout`).
    pub fatal_error_code: Option<String>,
    pub sandbox_run_id: Option<Uuid>,
    pub subagent_session_id: Option<Uuid>,
    pub mcp_server_id: Option<Uuid>,
}

impl ToolExecResult {
    /// Успешный текстовый результат тулза.
    pub fn ok(content: impl Into<String>) -> Self {
        Self {
            content: content.into(),
            is_error: false,
            error_code: None,
            truncated: false,
            full_length: None,
            preserve_tail: false,
            output_ref: None,
            suspend: None,
            fatal_error_code: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id: None,
        }
    }

    /// Неуспешный результат тулза (возвращается модели, не роняет ход).
    pub fn error(code: impl Into<String>, content: impl Into<String>) -> Self {
        Self {
            content: content.into(),
            is_error: true,
            error_code: Some(code.into()),
            truncated: false,
            full_length: None,
            preserve_tail: false,
            output_ref: None,
            suspend: None,
            fatal_error_code: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id: None,
        }
    }

    /// Сигнал двухфазной приостановки хода (`waiting_human`).
    pub fn suspend(kind: impl Into<String>, payload: Value) -> Self {
        Self {
            content: String::new(),
            is_error: false,
            error_code: None,
            truncated: false,
            full_length: None,
            preserve_tail: false,
            output_ref: None,
            suspend: Some(SuspendRequest {
                kind: kind.into(),
                payload,
            }),
            fatal_error_code: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id: None,
        }
    }

    /// Помечает результат флагом `preserve_tail` (40% начало + 60% хвост при усечении).
    pub fn with_preserve_tail(mut self, preserve_tail: bool) -> Self {
        self.preserve_tail = preserve_tail;
        self
    }

    /// Задаёт признак усечения и исходную длину.
    pub fn with_truncation(mut self, truncated: bool, full_length: Option<usize>) -> Self {
        self.truncated = truncated;
        self.full_length = full_length;
        self
    }

    /// Привязывает идентификатор запуска песочницы.
    pub fn with_sandbox_run_id(mut self, id: Uuid) -> Self {
        self.sandbox_run_id = Some(id);
        self
    }

    /// Привязывает идентификатор дочерней сессии саб-агента.
    pub fn with_subagent_session_id(mut self, id: Uuid) -> Self {
        self.subagent_session_id = Some(id);
        self
    }

    /// Привязывает идентификатор MCP-сервера.
    pub fn with_mcp_server_id(mut self, id: Uuid) -> Self {
        self.mcp_server_id = Some(id);
        self
    }
}

/// Контракт порождения дочернего саб-агента (подключается композиционным корнем).
#[async_trait]
pub trait SubagentSpawner: Send + Sync {
    /// Запускает саб-агента по заданию и списку разрешённых тулзов.
    async fn spawn(
        &self,
        ctx: &ToolExecContext,
        task: String,
        allowed_tools: Option<Vec<String>>,
    ) -> Result<ToolExecResult>;
}

/// Набор сервисов, доступных тулзам в рамках хода.
#[derive(Default)]
pub struct ToolServices {
    pub sandbox: Option<Arc<SandboxManagerImpl>>,
    pub git: Option<Arc<GitToolService>>,
    pub mcp: Option<Arc<McpToolService>>,
    pub subagent: Option<Arc<dyn SubagentSpawner>>,
    pub task_git_hook: Option<Arc<dyn TaskGitHook>>,
}

impl std::fmt::Debug for ToolServices {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ToolServices")
            .field("has_sandbox", &self.sandbox.is_some())
            .field("has_git", &self.git.is_some())
            .field("has_mcp", &self.mcp.is_some())
            .field("has_subagent", &self.subagent.is_some())
            .field("has_task_git_hook", &self.task_git_hook.is_some())
            .finish()
    }
}

/// Контекст исполнения одного вызова тулза.
#[derive(Clone)]
pub struct ToolExecContext {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub tool_call_id: Uuid,
    pub deadline: Option<DateTime<Utc>>,
    pub is_subagent: bool,
    pub role_context: RoleContext,
    pub services: Arc<ToolServices>,
    pub emit_output_chunk: Option<OutputChunkSink>,
    pub cancel: CancellationToken,
}

impl std::fmt::Debug for ToolExecContext {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ToolExecContext")
            .field("workspace_id", &self.workspace_id)
            .field("project_id", &self.project_id)
            .field("session_id", &self.session_id)
            .field("turn_id", &self.turn_id)
            .field("tool_call_id", &self.tool_call_id)
            .field("is_subagent", &self.is_subagent)
            .finish()
    }
}

impl ToolExecContext {
    /// Отправляет потоковый чанк вывода команды, если подключён колбэк `emit_output_chunk`.
    pub async fn emit_chunk(&self, stream: &str, chunk: &str) {
        if let Some(sink) = &self.emit_output_chunk {
            (sink)(stream.to_string(), chunk.to_string()).await;
        }
    }
}

/// Контракт обработчика встроенного или доменного тулза.
#[async_trait]
pub trait ToolHandler: Send + Sync {
    /// Полная спецификация тулза (имя, описание, JSON Schema параметров, политика).
    fn spec(&self) -> ToolSpec;

    /// Исполняет вызов тулза с проверенными аргументами.
    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult>;
}

/// Привязка тулза в реестре хода: встроенный/доменный `ToolHandler` либо MCP-тулз.
#[derive(Clone)]
pub struct ToolBinding {
    pub spec: ToolSpec,
    pub handler: Option<Arc<dyn ToolHandler>>,
    pub mcp_server_id: Option<Uuid>,
    pub mcp_tool_name: Option<String>,
}

impl std::fmt::Debug for ToolBinding {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ToolBinding")
            .field("name", &self.spec.name)
            .field("kind", &self.spec.kind)
            .field("has_handler", &self.handler.is_some())
            .field("mcp_server_id", &self.mcp_server_id)
            .field("mcp_tool_name", &self.mcp_tool_name)
            .finish()
    }
}

impl ToolBinding {
    /// Привязка встроенного/доменного обработчика.
    pub fn from_handler(handler: Arc<dyn ToolHandler>) -> Self {
        let spec = handler.spec();
        Self {
            spec,
            handler: Some(handler),
            mcp_server_id: None,
            mcp_tool_name: None,
        }
    }

    /// Привязка внешнего MCP-тулза.
    pub fn from_mcp(spec: ToolSpec, server_id: Uuid, mcp_tool_name: String) -> Self {
        Self {
            spec,
            handler: None,
            mcp_server_id: Some(server_id),
            mcp_tool_name: Some(mcp_tool_name),
        }
    }

    /// Преобразует привязку в `ToolDefinition` для запроса к модели.
    pub fn to_definition(&self) -> ToolDefinition {
        self.spec.to_definition()
    }
}

/// Контекст сборки реестра тулзов хода для `ToolProvider` (инверсия зависимостей).
#[derive(Debug, Clone)]
pub struct ToolBootstrapContext {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub role_context: RoleContext,
    pub task_id: Option<Uuid>,
    pub step_id: Option<Uuid>,
    pub is_subagent: bool,
}

/// Сборщик спецификаций, обработчиков и исключений для одного хода.
#[derive(Default)]
pub struct ToolRegistryBuilder {
    order: Vec<String>,
    specs: BTreeMap<String, ToolSpec>,
    handlers: BTreeMap<String, Arc<dyn ToolHandler>>,
    excluded: HashSet<String>,
}

impl ToolRegistryBuilder {
    /// Создаёт пустой сборщик реестра тулзов.
    pub fn new() -> Self {
        Self::default()
    }

    /// Регистрирует обработчик тулза вместе с его спецификацией.
    pub fn register(&mut self, handler: Arc<dyn ToolHandler>) {
        let spec = handler.spec();
        let name = spec.name.clone();
        if !self.specs.contains_key(&name) {
            self.order.push(name.clone());
        }
        self.specs.insert(name.clone(), spec);
        self.handlers.insert(name, handler);
    }

    /// Регистрирует только спецификацию (например, для каталога).
    pub fn register_spec(&mut self, spec: ToolSpec) {
        let name = spec.name.clone();
        if !self.specs.contains_key(&name) {
            self.order.push(name.clone());
        }
        self.specs.insert(name, spec);
    }

    /// Исключает тулз из итогового реестра хода.
    pub fn exclude(&mut self, tool_name: impl Into<String>) {
        self.excluded.insert(tool_name.into());
    }

    /// Собранные спецификации в порядке регистрации.
    pub fn specs(&self) -> Vec<ToolSpec> {
        self.order
            .iter()
            .filter_map(|name| self.specs.get(name).cloned())
            .collect()
    }

    /// Карта обработчиков тулзов по имени.
    pub fn handlers(&self) -> &BTreeMap<String, Arc<dyn ToolHandler>> {
        &self.handlers
    }

    /// Множество исключённых имён тулзов.
    pub fn excluded(&self) -> &HashSet<String> {
        &self.excluded
    }
}

/// Провайдер тулзов доменного слоя (`berry-office`, `berry-workflow`, `berry-coo`),
/// регистрирующий свои тулзы в `ToolRegistryBuilder` без обратных зависимостей.
#[async_trait]
pub trait ToolProvider: Send + Sync {
    /// Уникальное имя провайдера (`core`, `office`, `workflow`, `coo`).
    fn name(&self) -> &str;

    /// Полный список спецификаций тулзов этого провайдера для каталога проекта.
    fn specs(&self) -> Vec<ToolSpec>;

    /// Подключает обработчики (и при необходимости исключения) тулзов к ходу.
    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        ctx: &ToolBootstrapContext,
    ) -> Result<()>;
}

// --- Бэкенд подтверждений и доменных хуков (реализуется в `berry-office`) ---

/// Состояние решения человека по запросу подтверждения.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ApprovalDecision {
    pub id: Uuid,
    pub status: String,
    pub comment: Option<String>,
    pub expires_at: Option<DateTime<Utc>>,
}

/// Состояние ответа человека на вопрос `ask_human`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct QuestionDecision {
    pub id: Uuid,
    pub status: String,
    pub answer: Option<String>,
    pub answered_by: Option<Uuid>,
    pub expires_at: Option<DateTime<Utc>>,
}

/// Входные данные для создания запроса подтверждения вызова тулза.
#[derive(Debug, Clone)]
pub struct ToolApprovalRequest {
    pub workspace_id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub tool_call_id: Uuid,
    pub tool_name: String,
    pub arguments: Value,
    pub deadline: Option<DateTime<Utc>>,
}

/// Контракт бэкенда подтверждений вызовов тулзов и HITL-ожиданий (`berry-office`).
#[async_trait]
pub trait ApprovalBackend: Send + Sync {
    /// Создаёт запись ожидания подтверждения вызова тулза и возвращает `approval_id`.
    async fn request_tool_approval(
        &self,
        conn: &mut PgConnection,
        req: ToolApprovalRequest,
    ) -> Result<Uuid>;

    /// Проверяет текущее состояние подтверждения (и протухает его при превышении `expires_at`).
    async fn check_tool_approval(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        approval_id: Uuid,
    ) -> Result<Option<ApprovalDecision>>;

    /// Отменяет все открытые подтверждения хода (возвращает число отменённых записей).
    async fn cancel_tool_approvals(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        turn_id: Uuid,
    ) -> Result<u64>;

    /// Проверяет состояние вопроса `ask_human` для возобновления хода (по умолчанию не поддерживается).
    async fn check_question(
        &self,
        _conn: &mut PgConnection,
        _workspace_id: Uuid,
        _turn_id: Uuid,
    ) -> Result<Option<QuestionDecision>> {
        Ok(None)
    }

    /// Финализирует решение приёмки `request_acceptance` и возвращает JSON-сводку.
    async fn finalize_acceptance_decision(
        &self,
        _conn: &mut PgConnection,
        _workspace_id: Uuid,
        _approval_id: Uuid,
    ) -> Result<Value> {
        Ok(json!({}))
    }
}

/// Хук интеграции git и песочницы с задачами и артефактами (реализуется в `berry-office`).
#[async_trait]
pub trait TaskGitHook: Send + Sync {
    /// Возвращает персистентную ветку задачи для сессии (`berry/task-<id>` или `berry/task-<id>/<node>`).
    async fn resolve_task_branch(
        &self,
        conn: &mut PgConnection,
        session_id: Uuid,
    ) -> Result<Option<String>>;

    /// Фиксирует новый коммит ветки задачи (`tasks.git_branch`, `tasks.head_commit_sha`).
    async fn on_commit_recorded(
        &self,
        conn: &mut PgConnection,
        session_id: Uuid,
        branch: &str,
        commit_sha: &str,
    ) -> Result<()>;

    /// Вызывается после создания/обновления записи `pull_requests` (создание артефакта шага).
    async fn on_pull_request_recorded(
        &self,
        conn: &mut PgConnection,
        pr: &PullRequest,
    ) -> Result<()>;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_rules_precedence_and_validation() {
        let rules = CommandRules {
            allow_patterns: vec![r"^cargo test".to_string(), r"^pytest\b".to_string()],
            approval_patterns: vec![r"^cargo publish".to_string(), r"rm\s+-rf".to_string()],
            deny_patterns: vec![r"rm\s+-rf\s+/".to_string()],
        };
        let validated = rules.validate().expect("valid rules").expect("non-empty");

        // Disabled base_mode всегда побеждает.
        assert_eq!(
            validated.evaluate(ToolMode::Disabled, "cargo test"),
            ToolMode::Disabled
        );
        // deny_patterns > approval_patterns > allow_patterns > base_mode.
        assert_eq!(
            validated.evaluate(ToolMode::Allowed, "rm -rf /"),
            ToolMode::Disabled
        );
        assert_eq!(
            validated.evaluate(ToolMode::Allowed, "rm -rf ./tmp"),
            ToolMode::ApprovalRequired
        );
        assert_eq!(
            validated.evaluate(ToolMode::ApprovalRequired, "cargo test --lib"),
            ToolMode::Allowed
        );
        assert_eq!(
            validated.evaluate(ToolMode::ApprovalRequired, "echo hello"),
            ToolMode::ApprovalRequired
        );
        assert_eq!(
            validated.evaluate(ToolMode::Allowed, "echo hello"),
            ToolMode::Allowed
        );
    }

    #[test]
    fn command_rules_rejects_redos_limits_and_invalid_regex() {
        // ReDoS nested quantifier
        let redos = CommandRules {
            allow_patterns: vec!["(a+)+".to_string()],
            ..Default::default()
        };
        assert!(redos.validate().is_err());

        let redos_star = CommandRules {
            deny_patterns: vec!["([a-z]*)*$".to_string()],
            ..Default::default()
        };
        assert!(redos_star.validate().is_err());

        // > 32 patterns
        let too_many = CommandRules {
            allow_patterns: (0..33).map(|i| format!("^cmd_{i}$")).collect(),
            ..Default::default()
        };
        assert!(too_many.validate().is_err());

        // > 256 chars
        let too_long = CommandRules {
            approval_patterns: vec!["a".repeat(257)],
            ..Default::default()
        };
        assert!(too_long.validate().is_err());

        // Invalid regex syntax
        let bad_regex = CommandRules {
            deny_patterns: vec!["[unclosed".to_string()],
            ..Default::default()
        };
        assert!(bad_regex.validate().is_err());

        // Empty bucket entry
        let empty_item = CommandRules {
            allow_patterns: vec!["   ".to_string()],
            ..Default::default()
        };
        assert!(empty_item.validate().is_err());

        // Unknown JSON key rejected
        let bad_json = json!({ "allow_patterns": [], "extra_key": [] });
        assert!(CommandRules::from_json_validated(Some(&bad_json)).is_err());

        // All empty returns None
        let empty = CommandRules::default();
        assert_eq!(empty.validate().unwrap(), None);
    }
}
