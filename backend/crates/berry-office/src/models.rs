//! Модели состояния офисного слоя (`sqlx::FromRow`) и агрегированные DTO карточки задачи
//! и очередей человека (`TaskCard`, `HumanQueues`), точно соответствующие `0001_initial_schema.sql`.

use std::collections::BTreeMap;

use berry_core::redact_value;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::contracts::{
    ApprovalKind, ApprovalStatus, ArtifactKind, NotificationKind, QuestionStatus, StepStatus,
    TaskStatus,
};

/// Задача проекта на доске (`tasks`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Task {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub imp_id: Option<Uuid>,
    pub title: String,
    pub description: String,
    #[sqlx(try_from = "String")]
    pub status: TaskStatus,
    pub current_role: Option<String>,
    pub git_branch: Option<String>,
    pub head_commit_sha: Option<String>,
    pub created_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Шаг задачи (`task_steps`) либо проекция `node_executions` для карточки и доски.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct TaskStep {
    pub id: Uuid,
    pub task_id: Uuid,
    pub seq: i32,
    pub role_key: String,
    #[sqlx(try_from = "String")]
    pub status: StepStatus,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub attempt_id: Option<Uuid>,
    pub from_role: Option<String>,
    pub source: String,
    pub input_payload: Value,
    pub error_code: Option<String>,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
}

/// Краткая карточка задачи для списка доски проекта.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TaskSummary {
    pub id: Uuid,
    pub title: String,
    pub status: TaskStatus,
    pub current_role: Option<String>,
    pub active_step: Option<TaskStep>,
    pub updated_at: DateTime<Utc>,
}

/// Комментарий к задаче (`task_comments`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct TaskComment {
    pub id: Uuid,
    pub task_id: Uuid,
    pub author_id: Option<Uuid>,
    pub content: String,
    pub created_at: DateTime<Utc>,
}

/// Вопрос роли или безмодельного узла `question` человеку (`questions`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Question {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub question: String,
    pub context: Option<String>,
    #[sqlx(try_from = "String")]
    pub status: QuestionStatus,
    pub answer: Option<String>,
    pub answered_by: Option<Uuid>,
    pub asked_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
    pub answered_at: Option<DateTime<Utc>>,
}

/// Подтверждение офиса (`approvals`: `tool_call`, `task_acceptance`, `plan_change`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Approval {
    pub id: Uuid,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub tool_call_id: Option<Uuid>,
    pub tool_name: Option<String>,
    pub arguments: Option<Value>,
    pub arguments_redacted: Option<Value>,
    #[sqlx(try_from = "String")]
    pub kind: ApprovalKind,
    pub task_id: Option<Uuid>,
    pub step_id: Option<Uuid>,
    pub plan_version_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub execution_run_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub summary: Option<String>,
    #[sqlx(try_from = "String")]
    pub status: ApprovalStatus,
    pub requested_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
    pub decided_at: Option<DateTime<Utc>>,
    pub decided_by: Option<Uuid>,
    pub comment: Option<String>,
}

impl Approval {
    /// Возвращает строго отредактированные аргументы тулза для безопасного вывода в API.
    pub fn safe_arguments(&self) -> Option<Value> {
        if let Some(redacted) = &self.arguments_redacted {
            return if redacted.is_object() {
                Some(redacted.clone())
            } else {
                None
            };
        }
        self.arguments.as_ref().and_then(|raw| {
            let masked = redact_value(raw);
            if masked.is_object() {
                Some(masked)
            } else {
                None
            }
        })
    }

    /// Возвращает идентификатор прогона (приоритетно v2 `execution_run_id`, иначе legacy `run_id`).
    pub const fn effective_run_id(&self) -> Option<Uuid> {
        match self.execution_run_id {
            Some(id) => Some(id),
            None => self.run_id,
        }
    }
}

/// Артефакт задачи (`artifacts`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Artifact {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub task_id: Uuid,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    #[sqlx(try_from = "String")]
    pub kind: ArtifactKind,
    pub title: String,
    pub content: Option<String>,
    pub url: Option<String>,
    pub version: i32,
    pub metadata: Value,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Ревизия редактируемого артефакта (`artifact_revisions`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ArtifactRevision {
    pub id: Uuid,
    pub artifact_id: Uuid,
    pub version: i32,
    pub content: String,
    pub edited_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
}

/// Персональное уведомление участнику (`notifications`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Notification {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub user_id: Uuid,
    #[sqlx(try_from = "String")]
    pub kind: NotificationKind,
    pub task_id: Option<Uuid>,
    pub question_id: Option<Uuid>,
    pub approval_id: Option<Uuid>,
    pub imp_id: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub read_at: Option<DateTime<Utc>>,
}

/// Настраиваемый профиль агента уровня workspace или проекта (`agent_profiles`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct AgentProfile {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub role_key: String,
    pub name: String,
    pub purpose: String,
    pub instructions: String,
    #[sqlx(json)]
    pub tool_groups: Vec<String>,
    #[sqlx(json)]
    pub tool_names: Vec<String>,
    pub allow_mcp: bool,
    pub can_request_acceptance: bool,
    #[sqlx(json)]
    pub skill_ids: Vec<String>,
    pub environment_profile: Option<String>,
    pub is_builtin: bool,
    pub enabled: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Переиспользуемый навык для профилей агентов (`project_skills`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ProjectSkill {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub slug: String,
    pub name: String,
    pub description: String,
    pub content: String,
    pub enabled: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Запись передачи задачи между ролями в карточке задачи.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HandoffEntry {
    pub from_step_id: Option<Uuid>,
    pub from_role: String,
    pub to_step_id: Uuid,
    pub to_role: String,
    pub created_at: DateTime<Utc>,
}

/// Элемент объединённого таймлайна карточки задачи.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TimelineEntry {
    pub kind: String,
    pub id: Uuid,
    pub created_at: DateTime<Utc>,
}

/// Полная карточка задачи с шагами, передачами, вопросами, подтверждениями, артефактами,
/// комментариями и объединённым таймлайном.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TaskCard {
    pub task: Task,
    pub steps: Vec<TaskStep>,
    pub handoffs: Vec<HandoffEntry>,
    pub questions: Vec<Question>,
    pub approvals: Vec<Approval>,
    pub artifacts: Vec<Artifact>,
    pub comments: Vec<TaskComment>,
    pub timeline: Vec<TimelineEntry>,
}

/// Запись очереди подтверждений вместе с разрешённым `project_id`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ApprovalQueueEntry {
    pub approval: Approval,
    pub project_id: Uuid,
}

/// Счётчики очередей человека (совпадают с числом элементов возвращаемых списков).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct QueueCounts {
    pub questions: usize,
    pub approvals: usize,
    pub approvals_by_kind: BTreeMap<String, usize>,
}

/// Очереди человека для workspace: ожидающие вопросы, подтверждения, счётчики и `head_cursor`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HumanQueues {
    pub questions: Vec<Question>,
    pub approvals: Vec<ApprovalQueueEntry>,
    pub counts: QueueCounts,
    pub head_cursor: String,
}

/// Обновлённые статусы шага, задачи и прогона после действия человека (ответ/решение).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ActionStatuses {
    pub step_id: Option<Uuid>,
    pub step_status: Option<String>,
    pub task_id: Option<Uuid>,
    pub task_status: Option<String>,
    pub run_id: Option<Uuid>,
    pub run_status: Option<String>,
}
