//! Модели БД (`sqlx::FromRow`) и ответные DTO маршрутов workflow (`WorkflowPlanResponse`,
//! `WorkflowRunResponse`, `WorkflowBudgetResponse`), точно соответствующие
//! `sql_migrations/0001_initial_schema.sql`.

use chrono::{DateTime, Utc};
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::contracts::{NodeExecStatus, NodeType, RunStatus, VersionStatus};

pub(crate) const PLAYBOOK_COLUMNS: &str = "id, workspace_id, project_id, slug, name, description, \
    definition, is_builtin, enabled, created_at, updated_at";

pub(crate) const WORKFLOW_PLAN_COLUMNS: &str = "id, workspace_id, project_id, task_id, \
    created_at, updated_at";

pub(crate) const WORKFLOW_VERSION_COLUMNS: &str = "id, plan_id, version, status, definition, \
    created_by_step_id, created_by_execution_id, created_by_user_id, approval_id, decided_by, \
    created_at, decided_at";

pub(crate) const EXECUTION_RUN_COLUMNS: &str = "id, workspace_id, project_id, task_id, plan_id, \
    version_id, playbook_slug, status, current_node_key, current_execution_id, \
    waiting_nodes_count, iterations, rework_count, spent_cost_usd, spent_tokens, limits, \
    error_code, started_at, finished_at, created_at, updated_at";

pub(crate) const NODE_EXECUTION_COLUMNS: &str = "id, run_id, task_id, plan_version_id, node_key, \
    node_type, role_key, from_role, source, visit_seq, retry_seq, attempt, fanout_group_id, \
    parent_execution_id, git_branch, head_commit_sha, status, outcome, input_payload, \
    output_payload, error_code, session_id, turn_id, lease_owner, lease_expires_at, \
    heartbeat_at, deadline_at, started_at, finished_at, created_at";

pub(crate) const STEERING_NOTE_COLUMNS: &str = "id, workspace_id, task_id, run_id, \
    node_execution_id, turn_id, author_id, content, delivered_at, created_at";

/// Шаблон DAG-плейбука уровня workspace или проекта (`playbook_templates`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct PlaybookTemplate {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub slug: String,
    pub name: String,
    pub description: String,
    pub definition: Value,
    pub is_builtin: bool,
    pub enabled: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// План задачи (`workflow_plans`): у задачи не более одного плана.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct WorkflowPlan {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Неизменяемая версия DAG-плана задачи (`workflow_versions`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct WorkflowVersion {
    pub id: Uuid,
    pub plan_id: Uuid,
    pub version: i32,
    #[sqlx(try_from = "String")]
    pub status: VersionStatus,
    pub definition: Value,
    pub created_by_step_id: Option<Uuid>,
    pub created_by_execution_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
    pub approval_id: Option<Uuid>,
    pub decided_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub decided_at: Option<DateTime<Utc>>,
}

/// Единый DAG-прогон плана задачи (`execution_runs`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ExecutionRun {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub plan_id: Uuid,
    pub version_id: Uuid,
    pub playbook_slug: Option<String>,
    #[sqlx(try_from = "String")]
    pub status: RunStatus,
    pub current_node_key: Option<String>,
    pub current_execution_id: Option<Uuid>,
    pub waiting_nodes_count: i32,
    pub iterations: i32,
    pub rework_count: i32,
    pub spent_cost_usd: Decimal,
    pub spent_tokens: i64,
    pub limits: Value,
    pub error_code: Option<String>,
    pub started_at: DateTime<Utc>,
    pub finished_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Исполнение узла DAG (`node_executions`) с поддержкой параллелизма, ретраев и rework.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct NodeExecution {
    pub id: Uuid,
    pub run_id: Uuid,
    pub task_id: Uuid,
    pub plan_version_id: Option<Uuid>,
    pub node_key: String,
    #[sqlx(try_from = "String")]
    pub node_type: NodeType,
    pub role_key: Option<String>,
    pub from_role: Option<String>,
    pub source: String,
    pub visit_seq: i32,
    pub retry_seq: i32,
    pub attempt: i32,
    pub fanout_group_id: Option<Uuid>,
    pub parent_execution_id: Option<Uuid>,
    pub git_branch: Option<String>,
    pub head_commit_sha: Option<String>,
    #[sqlx(try_from = "String")]
    pub status: NodeExecStatus,
    pub outcome: Option<String>,
    pub input_payload: Value,
    pub output_payload: Option<Value>,
    pub error_code: Option<String>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub lease_owner: Option<String>,
    pub lease_expires_at: Option<DateTime<Utc>>,
    pub heartbeat_at: Option<DateTime<Utc>>,
    pub deadline_at: Option<DateTime<Utc>>,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
}

/// Направляющая заметка (`steering`) участника в активный узел без отмены прогона (`node_steering_notes`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct NodeSteeringNote {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub task_id: Uuid,
    pub run_id: Uuid,
    pub node_execution_id: Uuid,
    pub turn_id: Option<Uuid>,
    pub author_id: Option<Uuid>,
    pub content: String,
    pub delivered_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
}

// --- Ответные DTO маршрутов workflow и playbooks ---

/// Эффективный плейбук проекта (встроенный или переопределённый в БД).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResolvedPlaybook {
    pub id: Option<Uuid>,
    pub slug: String,
    pub name: String,
    pub description: String,
    pub definition: Value,
    pub is_builtin: bool,
    pub enabled: bool,
    pub scope: String,
}

/// Краткая сводка плана задачи для ответа `GET /tasks/{task_id}/workflow`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlanSummaryView {
    pub id: Uuid,
    pub task_id: Uuid,
    pub created_at: DateTime<Utc>,
}

/// Представление версии плана для API.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkflowVersionView {
    pub id: Uuid,
    pub version: i32,
    pub status: VersionStatus,
    pub definition: Value,
    pub created_at: DateTime<Utc>,
    pub decided_at: Option<DateTime<Utc>>,
    pub approval_id: Option<Uuid>,
    pub created_by_step_id: Option<Uuid>,
    pub created_by_execution_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
}

impl From<&WorkflowVersion> for WorkflowVersionView {
    fn from(v: &WorkflowVersion) -> Self {
        Self {
            id: v.id,
            version: v.version,
            status: v.status,
            definition: v.definition.clone(),
            created_at: v.created_at,
            decided_at: v.decided_at,
            approval_id: v.approval_id,
            created_by_step_id: v.created_by_step_id,
            created_by_execution_id: v.created_by_execution_id,
            created_by_user_id: v.created_by_user_id,
        }
    }
}

/// Ответ `GET /tasks/{task_id}/workflow`: план, активная версия и история версий.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkflowPlanResponse {
    pub plan: PlanSummaryView,
    pub active_version: Option<WorkflowVersionView>,
    pub versions: Vec<WorkflowVersionView>,
}

/// Представление прогона `ExecutionRun` в ответах API.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkflowRunView {
    pub id: Uuid,
    pub task_id: Uuid,
    pub plan_id: Uuid,
    pub version_id: Uuid,
    pub playbook_slug: Option<String>,
    pub status: RunStatus,
    pub current_node_key: Option<String>,
    pub waiting_nodes_count: i32,
    pub iterations: i32,
    pub rework_count: i32,
    pub spent_cost_usd: String,
    pub spent_tokens: i64,
    pub limits: Value,
    pub error_code: Option<String>,
    pub started_at: String,
    pub finished_at: Option<String>,
}

/// Представление исполнения узла `NodeExecution` в ответе прогона.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NodeExecutionView {
    pub id: Uuid,
    pub node_key: String,
    pub node_type: NodeType,
    pub role_key: Option<String>,
    pub attempt_number: i32,
    pub visit_seq: i32,
    pub retry_seq: i32,
    pub plan_version_id: Option<Uuid>,
    pub fanout_group_id: Option<Uuid>,
    pub git_branch: Option<String>,
    pub head_commit_sha: Option<String>,
    pub status: NodeExecStatus,
    pub outcome: Option<String>,
    pub error_code: Option<String>,
    pub step_id: Option<Uuid>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub started_at: Option<String>,
    pub finished_at: Option<String>,
}

impl From<&NodeExecution> for NodeExecutionView {
    fn from(ne: &NodeExecution) -> Self {
        Self {
            id: ne.id,
            node_key: ne.node_key.clone(),
            node_type: ne.node_type,
            role_key: ne.role_key.clone(),
            attempt_number: ne.attempt,
            visit_seq: ne.visit_seq,
            retry_seq: ne.retry_seq,
            plan_version_id: ne.plan_version_id,
            fanout_group_id: ne.fanout_group_id,
            git_branch: ne.git_branch.clone(),
            head_commit_sha: ne.head_commit_sha.clone(),
            status: ne.status,
            outcome: ne.outcome.clone(),
            error_code: ne.error_code.clone(),
            step_id: None,
            session_id: ne.session_id,
            turn_id: ne.turn_id,
            started_at: ne.started_at.map(|dt| dt.to_rfc3339()),
            finished_at: ne.finished_at.map(|dt| dt.to_rfc3339()),
        }
    }
}

/// Ответ `GET /tasks/{task_id}/workflow/run` и `POST /tasks/{task_id}/workflow/restart`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkflowRunResponse {
    pub run: WorkflowRunView,
    pub attempts: Vec<NodeExecutionView>,
}

/// Ответ `PUT /tasks/{task_id}/workflow/budget`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkflowBudgetResponse {
    pub run: WorkflowRunView,
}

/// Представление заметки steering для API.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SteeringNoteView {
    pub id: Uuid,
    pub task_id: Uuid,
    pub run_id: Uuid,
    pub node_execution_id: Uuid,
    pub turn_id: Option<Uuid>,
    pub author_id: Option<Uuid>,
    pub content: String,
    pub created_at: DateTime<Utc>,
    pub delivered_at: Option<DateTime<Utc>>,
}

impl From<&NodeSteeringNote> for SteeringNoteView {
    fn from(note: &NodeSteeringNote) -> Self {
        Self {
            id: note.id,
            task_id: note.task_id,
            run_id: note.run_id,
            node_execution_id: note.node_execution_id,
            turn_id: note.turn_id,
            author_id: note.author_id,
            content: note.content.clone(),
            created_at: note.created_at,
            delivered_at: note.delivered_at,
        }
    }
}
