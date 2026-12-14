//! Доменные модели и константы реестра провайдеров, назначений моделей и agent runtime.

use std::collections::BTreeMap;
use std::fmt;

use chrono::{DateTime, Utc};
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

// --- Константы провайдеров и назначений ---

/// Тип провайдера OpenAI-compatible (`/chat/completions`).
pub const PROVIDER_TYPE_OPENAI_COMPATIBLE: &str = "openai_compatible";
/// Тип провайдера Anthropic (`/v1/messages`).
pub const PROVIDER_TYPE_ANTHROPIC: &str = "anthropic";
/// Допустимые типы провайдеров моделей.
pub const PROVIDER_TYPES: &[&str] = &[PROVIDER_TYPE_OPENAI_COMPATIBLE, PROVIDER_TYPE_ANTHROPIC];

/// Фиксированная валюта тарификации моделей.
pub const CURRENCY_USD: &str = "USD";
/// Максимальная длина fallback-цепочки моделей в назначении.
pub const MAX_CHAIN_LENGTH: usize = 5;

/// Область назначения моделей на уровень workspace.
pub const SCOPE_WORKSPACE: &str = "workspace";
/// Область назначения моделей на уровень проекта.
pub const SCOPE_PROJECT: &str = "project";
/// Область назначения моделей на роль внутри проекта.
pub const SCOPE_ROLE: &str = "role";

// --- Константы сессий, сообщений, ходов, потока, usage и tool calls ---

pub const SESSION_ACTIVE: &str = "active";
pub const SESSION_ARCHIVED: &str = "archived";

pub const SESSION_KIND_MAIN: &str = "main";
pub const SESSION_KIND_SUBAGENT: &str = "subagent";
pub const SESSION_KIND_ROLE: &str = "role";
pub const SESSION_KINDS: &[&str] = &[SESSION_KIND_MAIN, SESSION_KIND_SUBAGENT, SESSION_KIND_ROLE];

pub const ASSISTANT_MODE_COORDINATOR: &str = "coordinator";
pub const ASSISTANT_MODE_PAIR: &str = "pair";
pub const ASSISTANT_MODES: &[&str] = &[ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODE_PAIR];

pub const MESSAGE_ROLE_USER: &str = "user";
pub const MESSAGE_ROLE_ASSISTANT: &str = "assistant";
pub const MESSAGE_ROLE_SUMMARY: &str = "summary";
pub const MESSAGE_ROLE_TOOL: &str = "tool";
pub const MESSAGE_ROLES: &[&str] = &[
    MESSAGE_ROLE_USER,
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
];

pub const TURN_QUEUED: &str = "queued";
pub const TURN_RUNNING: &str = "running";
pub const TURN_WAITING_HUMAN: &str = "waiting_human";
pub const TURN_SUCCEEDED: &str = "succeeded";
pub const TURN_FAILED: &str = "failed";
pub const TURN_CANCELLED: &str = "cancelled";

pub const ACTIVE_TURN_STATUSES: &[&str] = &[TURN_QUEUED, TURN_RUNNING, TURN_WAITING_HUMAN];
pub const FINAL_TURN_STATUSES: &[&str] = &[TURN_SUCCEEDED, TURN_FAILED, TURN_CANCELLED];

// --- Все 17 типов событий потока сессии (agent_stream_events) ---

pub const STREAM_TURN_STARTED: &str = "turn_started";
pub const STREAM_DELTA: &str = "delta";
pub const STREAM_THINKING_DELTA: &str = "thinking_delta";
pub const STREAM_TURN_WAITING_HUMAN: &str = "turn_waiting_human";
pub const STREAM_TURN_COMPLETED: &str = "turn_completed";
pub const STREAM_TURN_FAILED: &str = "turn_failed";
pub const STREAM_TURN_CANCELLED: &str = "turn_cancelled";
pub const STREAM_TOOL_CALL_STARTED: &str = "tool_call_started";
pub const STREAM_TOOL_CALL_COMPLETED: &str = "tool_call_completed";
pub const STREAM_APPROVAL_REQUESTED: &str = "approval_requested";
pub const STREAM_APPROVAL_RESOLVED: &str = "approval_resolved";
pub const STREAM_SUBAGENT_STARTED: &str = "subagent_started";
pub const STREAM_SUBAGENT_COMPLETED: &str = "subagent_completed";
pub const STREAM_QUESTION_ASKED: &str = "question_asked";
pub const STREAM_QUESTION_ANSWERED: &str = "question_answered";
pub const STREAM_SURFACE_OPEN: &str = "surface_open";
pub const STREAM_TOOL_OUTPUT_CHUNK: &str = "tool_output_chunk";

/// Полный канонический перечень всех 17 типов событий потока `agent_stream_events`.
pub const STREAM_EVENT_TYPES: &[&str] = &[
    STREAM_TURN_STARTED,
    STREAM_DELTA,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_CANCELLED,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    STREAM_SUBAGENT_STARTED,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_QUESTION_ASKED,
    STREAM_QUESTION_ANSWERED,
    STREAM_SURFACE_OPEN,
    STREAM_TOOL_OUTPUT_CHUNK,
    STREAM_THINKING_DELTA,
    STREAM_TURN_WAITING_HUMAN,
];

pub const USAGE_PURPOSE_TURN: &str = "turn";
pub const USAGE_PURPOSE_COMPACTION: &str = "compaction";
pub const USAGE_PURPOSE_SUBAGENT: &str = "subagent";
pub const USAGE_PURPOSES: &[&str] = &[
    USAGE_PURPOSE_TURN,
    USAGE_PURPOSE_COMPACTION,
    USAGE_PURPOSE_SUBAGENT,
];

pub const TOOL_CALL_QUEUED: &str = "queued";
pub const TOOL_CALL_PENDING_APPROVAL: &str = "pending_approval";
pub const TOOL_CALL_RUNNING: &str = "running";
pub const TOOL_CALL_SUCCEEDED: &str = "succeeded";
pub const TOOL_CALL_FAILED: &str = "failed";
pub const TOOL_CALL_DENIED: &str = "denied";
pub const TOOL_CALL_CANCELLED: &str = "cancelled";
pub const TERMINAL_TOOL_CALL_STATUSES: &[&str] = &[
    TOOL_CALL_SUCCEEDED,
    TOOL_CALL_FAILED,
    TOOL_CALL_DENIED,
    TOOL_CALL_CANCELLED,
];

// --- Типы доменных событий (совпадают с `berry-events` registry) ---

pub const EVENT_PROVIDER_CREATED: &str = "provider.created";
pub const EVENT_PROVIDER_UPDATED: &str = "provider.updated";
pub const EVENT_PROVIDER_DELETED: &str = "provider.deleted";
pub const EVENT_PROVIDER_MODEL_CREATED: &str = "provider.model_created";
pub const EVENT_PROVIDER_MODEL_UPDATED: &str = "provider.model_updated";
pub const EVENT_PROVIDER_MODEL_DELETED: &str = "provider.model_deleted";
pub const EVENT_MODEL_ASSIGNMENT_UPDATED: &str = "model.assignment_updated";

pub const EVENT_AGENT_SESSION_CREATED: &str = "agent.session_created";
pub const EVENT_AGENT_SESSION_ARCHIVED: &str = "agent.session_archived";
pub const EVENT_AGENT_MESSAGE_ADDED: &str = "agent.message_added";
pub const EVENT_AGENT_TURN_STARTED: &str = "agent.turn_started";
pub const EVENT_AGENT_TURN_WAITING_HUMAN: &str = "agent.turn_waiting_human";
pub const EVENT_AGENT_TURN_COMPLETED: &str = "agent.turn_completed";
pub const EVENT_AGENT_TURN_FAILED: &str = "agent.turn_failed";
pub const EVENT_AGENT_TURN_CANCELLED: &str = "agent.turn_cancelled";
pub const EVENT_AGENT_CONTEXT_COMPACTED: &str = "agent.context_compacted";
pub const EVENT_AGENT_USAGE_RECORDED: &str = "agent.usage_recorded";
pub const EVENT_TOOL_CALL_STARTED: &str = "tool.call_started";
pub const EVENT_SUBAGENT_STARTED: &str = "subagent.started";
pub const EVENT_SUBAGENT_COMPLETED: &str = "subagent.completed";

/// Провайдер моделей workspace (`model_providers`).
///
/// Зашифрованные поля `encrypted_key` и `encrypted_proxy_url` исключены из `Serialize` и `Debug`,
/// чтобы секреты не попадали в ответы API и логи.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ModelProvider {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub name: String,
    #[sqlx(rename = "type")]
    #[serde(rename = "type")]
    pub provider_type: String,
    pub base_url: String,
    #[serde(skip_serializing, default)]
    pub encrypted_key: String,
    pub key_mask: String,
    #[serde(skip_serializing, default)]
    pub encrypted_proxy_url: Option<String>,
    pub proxy_url_mask: Option<String>,
    #[sqlx(json)]
    pub extra_headers: BTreeMap<String, String>,
    pub enabled: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl fmt::Debug for ModelProvider {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ModelProvider")
            .field("id", &self.id)
            .field("workspace_id", &self.workspace_id)
            .field("name", &self.name)
            .field("provider_type", &self.provider_type)
            .field("base_url", &self.base_url)
            .field("key_mask", &self.key_mask)
            .field("proxy_url_mask", &self.proxy_url_mask)
            .field("enabled", &self.enabled)
            .finish()
    }
}

/// Модель провайдера с capability-флагами, лимитами и ценами (`provider_models`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ProviderModel {
    pub id: Uuid,
    pub provider_id: Uuid,
    pub model_id: String,
    pub display_name: String,
    pub supports_streaming: bool,
    pub supports_tools: bool,
    pub supports_images: bool,
    pub supports_prompt_caching: bool,
    pub supports_extended_thinking: bool,
    pub supports_stream_options: bool,
    pub supports_temperature: bool,
    pub max_tokens_param: String,
    pub context_window: i32,
    pub max_output_tokens: i32,
    pub input_price_per_million: Option<Decimal>,
    pub output_price_per_million: Option<Decimal>,
    pub cached_price_per_million: Option<Decimal>,
    pub cache_creation_price_per_million: Option<Decimal>,
    pub reasoning_price_per_million: Option<Decimal>,
    pub currency: String,
    pub enabled: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Назначение fallback-цепочки моделей на `workspace`, `project` или `role` (`model_assignments`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ModelAssignment {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub scope: String,
    pub role_key: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Позиция модели (`1..=5`) в цепочке назначения (`model_assignment_targets`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ModelAssignmentTarget {
    pub assignment_id: Uuid,
    pub position: i32,
    pub model_id: Uuid,
}

/// Готовая к вызову пара: включённая модель и её провайдер.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedModel {
    pub model: ProviderModel,
    pub provider: ModelProvider,
}

/// Сессия агента (`agent_sessions`: `main`, `subagent`, `role`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentSession {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub status: String,
    pub kind: String,
    pub assistant_mode: String,
    pub parent_session_id: Option<Uuid>,
    pub parent_turn_id: Option<Uuid>,
    pub role_key: Option<String>,
    pub task_id: Option<Uuid>,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub created_by: Option<Uuid>,
    pub last_stream_seq: i64,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Запись одной попытки вызова модели в массиве `agent_turns.attempts`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TurnAttemptRecord {
    pub model_id: Option<String>,
    pub provider_type: String,
    pub model_identifier: String,
    pub served_model: Option<String>,
    pub result: String,
    pub error_code: Option<String>,
}

/// Ход агента (`agent_turns`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentTurn {
    pub id: Uuid,
    pub session_id: Uuid,
    pub status: String,
    pub model_id: Option<Uuid>,
    pub served_model: Option<String>,
    pub job_id: Option<Uuid>,
    pub lease_owner: Option<String>,
    pub lease_expires_at: Option<DateTime<Utc>>,
    pub current_iteration: i32,
    pub active_elapsed_ms: i32,
    pub wip_ref: Option<String>,
    #[sqlx(json)]
    pub attempts: Vec<TurnAttemptRecord>,
    pub error_code: Option<String>,
    pub error_message: Option<String>,
    pub cancel_requested: bool,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Сообщение сессии (`agent_messages`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentMessage {
    pub id: Uuid,
    pub session_id: Uuid,
    pub role: String,
    pub content: String,
    #[sqlx(json(nullable))]
    pub blocks: Option<Vec<Value>>,
    pub seq: i64,
    pub client_message_id: Option<String>,
    pub covers_through_seq: Option<i64>,
    pub turn_id: Option<Uuid>,
    pub created_at: DateTime<Utc>,
}

/// Событие потока сессии (`agent_stream_events`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentStreamEvent {
    pub id: i64,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub seq: i64,
    #[sqlx(rename = "type")]
    #[serde(rename = "type")]
    pub event_type: String,
    pub data: Value,
    pub created_at: DateTime<Utc>,
}

/// Запись расхода токенов и стоимости одного вызова модели (`agent_usage`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentUsage {
    pub id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Option<Uuid>,
    pub model_id: Option<Uuid>,
    pub provider_type: String,
    pub model_identifier: String,
    pub served_model_identifier: Option<String>,
    pub input_tokens: i32,
    pub output_tokens: i32,
    pub cached_tokens: i32,
    pub cache_creation_tokens: i32,
    pub reasoning_tokens: i32,
    pub cost: Option<Decimal>,
    pub currency: Option<String>,
    pub purpose: String,
    pub subagent_session_id: Option<Uuid>,
    pub created_at: DateTime<Utc>,
}

/// Запись вызова тулза в ходе (`agent_tool_calls`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentToolCall {
    pub id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub seq: i64,
    pub iteration: i32,
    pub position: i32,
    pub provider_call_id: Option<String>,
    pub name: String,
    pub kind: String,
    pub arguments: Value,
    pub arguments_redacted: Option<Value>,
    pub status: String,
    pub result: Option<String>,
    pub is_error: bool,
    pub error_code: Option<String>,
    pub duration_ms: Option<i32>,
    pub approval_id: Option<Uuid>,
    pub sandbox_run_id: Option<Uuid>,
    pub subagent_session_id: Option<Uuid>,
    pub mcp_server_id: Option<Uuid>,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
}

/// Сводные итоги использования моделей по сессии (токены и стоимость по валютам).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SessionTotals {
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cached_tokens: i64,
    pub cache_creation_tokens: i64,
    pub reasoning_tokens: i64,
    pub costs: BTreeMap<String, Decimal>,
}
