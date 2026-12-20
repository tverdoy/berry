//! Абстракции подключения тулзов и доменных хуков к `berry-agent` без циклических зависимостей.
//!
//! `berry-tools`, `berry-office`, `berry-workflow` и `berry-coo` реализуют трейты
//! `TurnToolExecutor` и `TurnRuntimeHooks`, передавая их в рантайм хода через DI.

use std::sync::Arc;

use async_trait::async_trait;
use berry_core::Result;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::models::{
    AgentSession, AgentToolCall, AgentTurn, AgentUsage, TOOL_CALL_CANCELLED,
    TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_QUEUED, TOOL_CALL_RUNNING,
};

/// Описание тулза для передачи в запрос к модели (JSON Schema параметров).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolDefinition {
    pub name: String,
    pub description: String,
    pub parameters: Value,
}

/// Вид тулза: встроенный, внешний MCP-сервер или порождение саб-агента.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolKind {
    Builtin,
    Mcp,
    Subagent,
}

impl ToolKind {
    /// Каноническое строковое имя вида тулза в БД и событиях.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Builtin => "builtin",
            Self::Mcp => "mcp",
            Self::Subagent => "subagent",
        }
    }
}

/// Политика допуска тулза для проекта или роли.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolMode {
    Allowed,
    ApprovalRequired,
    Disabled,
}

impl ToolMode {
    /// Каноническое строковое имя режима политики тулза.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Allowed => "allowed",
            Self::ApprovalRequired => "approval_required",
            Self::Disabled => "disabled",
        }
    }
}

/// Полная спецификация тулза для каталога, политики проекта и модели.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolSpec {
    pub name: String,
    pub description: String,
    pub parameters: Value,
    pub kind: ToolKind,
    pub default_mode: ToolMode,
    pub approval_mandatory: bool,
    pub requires_sandbox: bool,
    pub read_only: bool,
}

impl ToolSpec {
    /// Преобразует спецификацию в `ToolDefinition` для запроса к модели.
    pub fn to_definition(&self) -> ToolDefinition {
        ToolDefinition {
            name: self.name.clone(),
            description: self.description.clone(),
            parameters: self.parameters.clone(),
        }
    }
}

/// Разрешённый доменный контекст роли/профиля/DAG-узла для исполнения хода.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct RoleContext {
    pub role_key: Option<String>,
    pub fallback_role_keys: Vec<String>,
    pub system_prompt: Option<String>,
    pub allowed_tool_names: Option<Vec<String>>,
    pub excluded_tools: Vec<String>,
    pub allow_mcp: bool,
    pub in_workflow_run: bool,
    pub node_execution_id: Option<Uuid>,
    pub allowed_outcomes: Vec<String>,
    pub output_schema: Option<Value>,
}

/// Входной вызов тулза, полученный от модели в текущей итерации хода.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCallInput {
    pub provider_call_id: String,
    pub name: String,
    pub arguments: Value,
    pub iteration: i32,
    pub position: i32,
    pub arguments_error: Option<String>,
}

/// Результат исполнения одного вызова тулза.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCallOutput {
    pub tool_call_id: Uuid,
    pub provider_call_id: String,
    pub name: String,
    pub status: String,
    pub content: String,
    pub is_error: bool,
    pub error_code: Option<String>,
    pub duration_ms: Option<i32>,
    pub approval_id: Option<Uuid>,
    pub sandbox_run_id: Option<Uuid>,
    pub subagent_session_id: Option<Uuid>,
    pub mcp_server_id: Option<Uuid>,
}

/// Триггер двухфазной приостановки хода (`waiting_human`: подтверждение, вопрос, приёмка).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SuspendTrigger {
    /// Вид ожидания: `"tool_call"`, `"question"`, `"task_acceptance"`.
    pub kind: String,
    /// Идентификатор строки `agent_tool_calls`, на которой приостановлен батч.
    pub tool_call_id: Uuid,
    /// Имя вызванного тулза.
    pub tool_name: String,
    /// Параметры ожидания (аргументы тулза, текст вопроса, summary приёмки и т.д.).
    pub payload: Value,
}

/// Итог исполнения или возобновления батча вызовов тулзов одной итерации хода.
#[derive(Debug, Clone, Default)]
pub struct ToolBatchOutcome {
    pub outputs: Vec<ToolCallOutput>,
    pub executed_count: usize,
    pub cancelled: bool,
    pub suspended: Option<SuspendTrigger>,
    pub failure_code: Option<String>,
}

/// Параметры построения исполнителя тулзов для одного хода или дочернего саб-агента.
#[derive(Debug, Clone)]
pub struct TurnExecutorBuildRequest {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub role_context: RoleContext,
    pub deadline: Option<DateTime<Utc>>,
    pub is_subagent: bool,
    pub allowed_tools: Option<Vec<String>>,
}

/// Идентификаторы созданных записей ожидания в фазе 2 durable suspend.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct WaitingHumanRecord {
    pub approval_id: Option<Uuid>,
    pub question_id: Option<Uuid>,
}

/// Контракт исполнителя батча вызовов тулзов одного хода.
#[async_trait]
pub trait TurnToolExecutor: Send + Sync {
    /// Описания тулзов, передаваемые в запрос к модели.
    fn definitions(&self) -> Vec<ToolDefinition>;

    /// Возвращает эффективный режим политики для тулза (если известен).
    fn tool_mode(&self, _name: &str) -> Option<ToolMode> {
        None
    }

    /// Возвращает все известные реестру имена тулзов (включая скрытые/отключённые).
    fn known_tool_names(&self) -> Vec<String> {
        self.definitions().into_iter().map(|d| d.name).collect()
    }

    /// Исполняет новый батч вызовов тулзов текущей итерации.
    async fn execute_batch(
        &self,
        calls: Vec<ToolCallInput>,
        iteration: i32,
        allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome>;

    /// Возобновляет ранее приостановленный батч `(turn_id, iteration)` без повторения
    /// уже завершённых вызовов `0..k-1`.
    async fn resume_batch(
        &self,
        existing_calls: Vec<AgentToolCall>,
        iteration: i32,
        allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome>;

    /// Фаза 1 durable suspend: сохраняет WIP-снимок рабочей копии (git ref или tarball).
    async fn snapshot_wip(&self) -> Result<Option<String>> {
        Ok(None)
    }

    /// Фаза 1 durable suspend: останавливает контейнер песочницы и закрывает MCP-соединения.
    async fn suspend_resources(&self) -> Result<()> {
        Ok(())
    }

    /// Освобождает все ресурсы исполнителя при завершении хода.
    async fn close(&self) -> Result<()> {
        Ok(())
    }
}

/// Пустой исполнитель тулзов: не предоставляет модели тулзов.
#[derive(Debug, Default)]
pub struct EmptyToolExecutor;

#[async_trait]
impl TurnToolExecutor for EmptyToolExecutor {
    fn definitions(&self) -> Vec<ToolDefinition> {
        Vec::new()
    }

    async fn execute_batch(
        &self,
        _calls: Vec<ToolCallInput>,
        _iteration: i32,
        _allow_durable_suspend: bool,
        _cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        Ok(ToolBatchOutcome {
            failure_code: Some(crate::errors::UNEXPECTED_TOOL_CALL_CODE.to_string()),
            ..ToolBatchOutcome::default()
        })
    }

    async fn resume_batch(
        &self,
        _existing_calls: Vec<AgentToolCall>,
        _iteration: i32,
        _allow_durable_suspend: bool,
        _cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        Ok(ToolBatchOutcome {
            failure_code: Some(crate::errors::UNEXPECTED_TOOL_CALL_CODE.to_string()),
            ..ToolBatchOutcome::default()
        })
    }
}

/// Точка расширения рантайма хода для слоёв `tools`, `office`, `workflow` и `coo`.
#[async_trait]
pub trait TurnRuntimeHooks: Send + Sync {
    /// Разрешает доменный контекст сессии (профиль роли, системный промпт, DAG-ограничения).
    async fn resolve_role_context(
        &self,
        _conn: &mut PgConnection,
        agent_session: &AgentSession,
    ) -> Result<RoleContext> {
        Ok(RoleContext {
            role_key: agent_session.role_key.clone(),
            ..RoleContext::default()
        })
    }

    /// Возвращает канонический ключ роли и список fallback-алиасов для `resolve_chain`.
    fn role_aliases(&self, role_key: Option<&str>) -> (Option<String>, Vec<String>) {
        (role_key.map(str::to_string), Vec::new())
    }

    /// Атомарно забирает и помечает доставленными live steering-заметки узла для хода.
    async fn pop_steering_notes(
        &self,
        _conn: &mut PgConnection,
        _turn_id: Uuid,
    ) -> Result<Vec<String>> {
        Ok(Vec::new())
    }

    /// Вызывается в той же транзакции после сохранения записи `agent_usage` (учёт бюджетов workflow).
    async fn on_usage_recorded(
        &self,
        _conn: &mut PgConnection,
        _agent_session: &AgentSession,
        _turn: Option<&AgentTurn>,
        _usage: &AgentUsage,
    ) -> Result<()> {
        Ok(())
    }

    /// Фаза 2 durable suspend (внутри единой транзакции БД): создаёт запись `Approval`/`Question`
    /// и обновляет доменное состояние шага/узла.
    async fn on_turn_waiting_human(
        &self,
        _conn: &mut PgConnection,
        _agent_session: &AgentSession,
        _turn: &AgentTurn,
        _trigger: &SuspendTrigger,
    ) -> Result<WaitingHumanRecord> {
        Ok(WaitingHumanRecord::default())
    }

    /// Вызывается при возобновлении хода из `waiting_human` в `running`.
    async fn on_turn_resumed(&self, _conn: &mut PgConnection, _turn_id: Uuid) -> Result<()> {
        Ok(())
    }

    /// Вызывается в транзакции финализации хода (`succeeded` / `failed` / `cancelled`).
    async fn on_turn_finished(
        &self,
        _conn: &mut PgConnection,
        _agent_session: &AgentSession,
        _turn: &AgentTurn,
        _final_status: &str,
    ) -> Result<()> {
        Ok(())
    }

    /// Отменяет открытые вызовы тулзов, ожидающие approvals и pending questions хода.
    async fn on_turn_cancelled_cleanup(
        &self,
        conn: &mut PgConnection,
        _workspace_id: Uuid,
        _session_id: Uuid,
        turn_id: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()> {
        default_cancel_turn_artifacts(conn, turn_id, now).await
    }

    /// Удаляет WIP-снимок рабочей копии (`refs/berry/wip/<turn_id>` или tarball) вне транзакции БД.
    async fn cleanup_wip_snapshot(&self, _project_id: Uuid, _wip_ref: &str) -> Result<()> {
        Ok(())
    }

    /// Строит `TurnToolExecutor` для хода (или саб-агента).
    async fn build_tool_executor(
        &self,
        _req: TurnExecutorBuildRequest,
    ) -> Result<Option<Arc<dyn TurnToolExecutor>>> {
        Ok(None)
    }
}

/// Стандартная реализация `TurnRuntimeHooks` без внешних интеграций (удобна в тестах и базовом режиме).
#[derive(Debug, Default)]
pub struct NoopRuntimeHooks;

#[async_trait]
impl TurnRuntimeHooks for NoopRuntimeHooks {}

/// Базовая SQL-отмена открытых вызовов тулзов, подтверждений и вопросов хода.
pub async fn default_cancel_turn_artifacts(
    conn: &mut PgConnection,
    turn_id: Uuid,
    now: DateTime<Utc>,
) -> Result<()> {
    sqlx::query(
        "UPDATE agent_tool_calls \
         SET status = $1, finished_at = COALESCE(finished_at, $2) \
         WHERE turn_id = $3 \
           AND status IN ($4, $5, $6)",
    )
    .bind(TOOL_CALL_CANCELLED)
    .bind(now)
    .bind(turn_id)
    .bind(TOOL_CALL_QUEUED)
    .bind(TOOL_CALL_PENDING_APPROVAL)
    .bind(TOOL_CALL_RUNNING)
    .execute(&mut *conn)
    .await?;

    sqlx::query(
        "UPDATE approvals \
         SET status = 'cancelled', decided_at = COALESCE(decided_at, $1) \
         WHERE turn_id = $2 AND status = 'pending'",
    )
    .bind(now)
    .bind(turn_id)
    .execute(&mut *conn)
    .await?;

    sqlx::query(
        "UPDATE questions \
         SET status = 'cancelled', answered_at = COALESCE(answered_at, $1) \
         WHERE turn_id = $2 AND status = 'pending'",
    )
    .bind(now)
    .bind(turn_id)
    .execute(&mut *conn)
    .await?;

    Ok(())
}
