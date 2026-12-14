//! Контракты офисного слоя `berry-office`: статусы задач, шагов, вопросов, подтверждений,
//! виды артефактов и уведомлений, доменные коды ошибок и трейты инверсии зависимостей
//! (`RecipientResolver`, `SurfaceAuthorizer`, `TaskExecutionStarter`, `PlanChangeHandler`).
//!
//! `berry-office` не зависит от `berry-identity`, `berry-workflow`, `berry-coo` и `berry-api`:
//! любые проверки прав получателей, запуск DAG-прогонов и обработка смены версии плана
//! подключаются через трейты в композиционном корне.

use std::fmt;
use std::str::FromStr;
use std::sync::Arc;

use async_trait::async_trait;
use berry_core::{AppError, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

// --- Константы статусов задачи (tasks) ---

pub const TASK_NEW: &str = "new";
pub const TASK_IN_PROGRESS: &str = "in_progress";
pub const TASK_BLOCKED_ON_HUMAN: &str = "blocked_on_human";
pub const TASK_AWAITING_ACCEPTANCE: &str = "awaiting_acceptance";
pub const TASK_BLOCKED: &str = "blocked";
pub const TASK_DONE: &str = "done";
pub const TASK_CANCELLED: &str = "cancelled";

/// Все допустимые статусы задачи на доске.
pub const TASK_STATUSES: &[&str] = &[
    TASK_NEW,
    TASK_IN_PROGRESS,
    TASK_BLOCKED_ON_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_CANCELLED,
];

/// Итоговые статусы задачи, из которых дальнейший переход запрещён.
pub const TASK_FINAL_STATUSES: &[&str] = &[TASK_DONE, TASK_CANCELLED];

/// Статус задачи проекта на доске.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskStatus {
    New,
    InProgress,
    BlockedOnHuman,
    AwaitingAcceptance,
    Blocked,
    Done,
    Cancelled,
}

impl TaskStatus {
    /// Все статусы задачи в каноническом порядке.
    pub const ALL: [Self; 7] = [
        Self::New,
        Self::InProgress,
        Self::BlockedOnHuman,
        Self::AwaitingAcceptance,
        Self::Blocked,
        Self::Done,
        Self::Cancelled,
    ];

    /// Каноническое строковое представление статуса для PostgreSQL и API.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::New => TASK_NEW,
            Self::InProgress => TASK_IN_PROGRESS,
            Self::BlockedOnHuman => TASK_BLOCKED_ON_HUMAN,
            Self::AwaitingAcceptance => TASK_AWAITING_ACCEPTANCE,
            Self::Blocked => TASK_BLOCKED,
            Self::Done => TASK_DONE,
            Self::Cancelled => TASK_CANCELLED,
        }
    }

    /// Возвращает `true`, если статус итоговый (`done` или `cancelled`).
    pub const fn is_final(self) -> bool {
        matches!(self, Self::Done | Self::Cancelled)
    }
}

impl fmt::Display for TaskStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for TaskStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            TASK_NEW => Ok(Self::New),
            TASK_IN_PROGRESS => Ok(Self::InProgress),
            TASK_BLOCKED_ON_HUMAN => Ok(Self::BlockedOnHuman),
            TASK_AWAITING_ACCEPTANCE => Ok(Self::AwaitingAcceptance),
            TASK_BLOCKED => Ok(Self::Blocked),
            TASK_DONE => Ok(Self::Done),
            TASK_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation(format!(
                "Неизвестный статус задачи: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for TaskStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Константы статусов и источников шага (task_steps / node_executions) ---

pub const STEP_QUEUED: &str = "queued";
pub const STEP_RUNNING: &str = "running";
pub const STEP_WAITING_HUMAN: &str = "waiting_human";
pub const STEP_SUCCEEDED: &str = "succeeded";
pub const STEP_FAILED: &str = "failed";
pub const STEP_CANCELLED: &str = "cancelled";

pub const STEP_STATUSES: &[&str] = &[
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_WAITING_HUMAN,
    STEP_SUCCEEDED,
    STEP_FAILED,
    STEP_CANCELLED,
];

/// Активные статусы шага/узла (не более одного активного legacy-шага на задачу).
pub const STEP_ACTIVE_STATUSES: &[&str] = &[STEP_QUEUED, STEP_RUNNING, STEP_WAITING_HUMAN];

/// Итоговые статусы шага/узла.
pub const STEP_FINAL_STATUSES: &[&str] = &[STEP_SUCCEEDED, STEP_FAILED, STEP_CANCELLED];

/// Источник запуска шага: агент (передача/граф) или человек.
pub const STEP_SOURCE_AGENT: &str = "agent";
pub const STEP_SOURCE_HUMAN: &str = "human";
pub const STEP_SOURCES: &[&str] = &[STEP_SOURCE_AGENT, STEP_SOURCE_HUMAN];

/// Причины смены статуса активного шага.
pub const STEP_REASON_TURN_STARTED: &str = "turn_started";
pub const STEP_REASON_QUESTION: &str = "question";
pub const STEP_REASON_ACCEPTANCE: &str = "acceptance";

/// Статус шага задачи (`task_steps`) или проекции `node_executions`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StepStatus {
    Queued,
    Running,
    WaitingHuman,
    Succeeded,
    Failed,
    Cancelled,
}

impl StepStatus {
    /// Каноническое строковое представление статуса шага.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Queued => STEP_QUEUED,
            Self::Running => STEP_RUNNING,
            Self::WaitingHuman => STEP_WAITING_HUMAN,
            Self::Succeeded => STEP_SUCCEEDED,
            Self::Failed => STEP_FAILED,
            Self::Cancelled => STEP_CANCELLED,
        }
    }

    /// Возвращает `true`, если шаг активен (`queued`, `running`, `waiting_human`).
    pub const fn is_active(self) -> bool {
        matches!(self, Self::Queued | Self::Running | Self::WaitingHuman)
    }

    /// Возвращает `true`, если шаг завершён (`succeeded`, `failed`, `cancelled`).
    pub const fn is_final(self) -> bool {
        matches!(self, Self::Succeeded | Self::Failed | Self::Cancelled)
    }
}

impl fmt::Display for StepStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for StepStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            STEP_QUEUED => Ok(Self::Queued),
            STEP_RUNNING => Ok(Self::Running),
            STEP_WAITING_HUMAN => Ok(Self::WaitingHuman),
            STEP_SUCCEEDED => Ok(Self::Succeeded),
            STEP_FAILED => Ok(Self::Failed),
            STEP_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation(format!(
                "Неизвестный статус шага: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for StepStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Статусы вопроса человеку (questions) ---

pub const QUESTION_PENDING: &str = "pending";
pub const QUESTION_ANSWERED: &str = "answered";
pub const QUESTION_EXPIRED: &str = "expired";
pub const QUESTION_CANCELLED: &str = "cancelled";
pub const QUESTION_STATUSES: &[&str] = &[
    QUESTION_PENDING,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_CANCELLED,
];

/// Статус вопроса агента или безмодельного узла `question` человеку.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum QuestionStatus {
    Pending,
    Answered,
    Expired,
    Cancelled,
}

impl QuestionStatus {
    /// Каноническое строковое представление статуса вопроса.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => QUESTION_PENDING,
            Self::Answered => QUESTION_ANSWERED,
            Self::Expired => QUESTION_EXPIRED,
            Self::Cancelled => QUESTION_CANCELLED,
        }
    }

    /// Возвращает `true`, если вопрос закрыт (`answered`, `expired`, `cancelled`).
    pub const fn is_final(self) -> bool {
        !matches!(self, Self::Pending)
    }
}

impl fmt::Display for QuestionStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for QuestionStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            QUESTION_PENDING => Ok(Self::Pending),
            QUESTION_ANSWERED => Ok(Self::Answered),
            QUESTION_EXPIRED => Ok(Self::Expired),
            QUESTION_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                format!("Недопустимый статус вопроса: {other}"),
            )),
        }
    }
}

impl TryFrom<String> for QuestionStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Виды, статусы и решения подтверждений (approvals) ---

pub const APPROVAL_KIND_TOOL_CALL: &str = "tool_call";
pub const APPROVAL_KIND_TASK_ACCEPTANCE: &str = "task_acceptance";
pub const APPROVAL_KIND_PLAN_CHANGE: &str = "plan_change";
pub const APPROVAL_KINDS: &[&str] = &[
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_PLAN_CHANGE,
];

pub const APPROVAL_PENDING: &str = "pending";
pub const APPROVAL_APPROVED: &str = "approved";
pub const APPROVAL_DENIED: &str = "denied";
pub const APPROVAL_EXPIRED: &str = "expired";
pub const APPROVAL_CANCELLED: &str = "cancelled";
pub const APPROVAL_STATUSES: &[&str] = &[
    APPROVAL_PENDING,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
];

pub const DECISION_APPROVE: &str = "approve";
pub const DECISION_DENY: &str = "deny";
pub const APPROVAL_DECISIONS: &[&str] = &[DECISION_APPROVE, DECISION_DENY];

/// Вид подтверждения в единой таблице `approvals`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalKind {
    ToolCall,
    TaskAcceptance,
    PlanChange,
}

impl ApprovalKind {
    /// Каноническое строковое имя вида подтверждения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ToolCall => APPROVAL_KIND_TOOL_CALL,
            Self::TaskAcceptance => APPROVAL_KIND_TASK_ACCEPTANCE,
            Self::PlanChange => APPROVAL_KIND_PLAN_CHANGE,
        }
    }
}

impl fmt::Display for ApprovalKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ApprovalKind {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            APPROVAL_KIND_TOOL_CALL => Ok(Self::ToolCall),
            APPROVAL_KIND_TASK_ACCEPTANCE => Ok(Self::TaskAcceptance),
            APPROVAL_KIND_PLAN_CHANGE => Ok(Self::PlanChange),
            other => Err(AppError::validation(format!(
                "Недопустимый вид подтверждения: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for ApprovalKind {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

/// Статус запроса подтверждения.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalStatus {
    Pending,
    Approved,
    Denied,
    Expired,
    Cancelled,
}

impl ApprovalStatus {
    /// Каноническое строковое имя статуса подтверждения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => APPROVAL_PENDING,
            Self::Approved => APPROVAL_APPROVED,
            Self::Denied => APPROVAL_DENIED,
            Self::Expired => APPROVAL_EXPIRED,
            Self::Cancelled => APPROVAL_CANCELLED,
        }
    }

    /// Возвращает `true`, если подтверждение закрыто.
    pub const fn is_final(self) -> bool {
        !matches!(self, Self::Pending)
    }
}

impl fmt::Display for ApprovalStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ApprovalStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            APPROVAL_PENDING => Ok(Self::Pending),
            APPROVAL_APPROVED => Ok(Self::Approved),
            APPROVAL_DENIED => Ok(Self::Denied),
            APPROVAL_EXPIRED => Ok(Self::Expired),
            APPROVAL_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation(format!(
                "Недопустимый статус запроса подтверждения: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for ApprovalStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

/// Решение человека по запросу подтверждения.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalDecision {
    Approve,
    Deny,
}

impl ApprovalDecision {
    /// Каноническое строковое имя решения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Approve => DECISION_APPROVE,
            Self::Deny => DECISION_DENY,
        }
    }

    /// Итоговый статус подтверждения для данного решения.
    pub const fn target_status(self) -> ApprovalStatus {
        match self {
            Self::Approve => ApprovalStatus::Approved,
            Self::Deny => ApprovalStatus::Denied,
        }
    }
}

impl fmt::Display for ApprovalDecision {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ApprovalDecision {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            DECISION_APPROVE => Ok(Self::Approve),
            DECISION_DENY => Ok(Self::Deny),
            other => Err(AppError::validation(format!(
                "Недопустимое решение по запросу подтверждения: {other}"
            ))),
        }
    }
}

// --- Виды артефактов задачи (artifacts) ---

pub const ARTIFACT_SPEC: &str = "spec";
pub const ARTIFACT_REPORT: &str = "report";
pub const ARTIFACT_DIFF: &str = "diff";
pub const ARTIFACT_PULL_REQUEST: &str = "pull_request";
pub const ARTIFACT_LINK: &str = "link";
pub const ARTIFACT_FILE: &str = "file";
pub const ARTIFACT_KINDS: &[&str] = &[
    ARTIFACT_SPEC,
    ARTIFACT_REPORT,
    ARTIFACT_DIFF,
    ARTIFACT_PULL_REQUEST,
    ARTIFACT_LINK,
    ARTIFACT_FILE,
];

/// Вид артефакта задачи.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactKind {
    Spec,
    Report,
    Diff,
    PullRequest,
    Link,
    File,
}

impl ArtifactKind {
    /// Каноническое строковое имя вида артефакта.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Spec => ARTIFACT_SPEC,
            Self::Report => ARTIFACT_REPORT,
            Self::Diff => ARTIFACT_DIFF,
            Self::PullRequest => ARTIFACT_PULL_REQUEST,
            Self::Link => ARTIFACT_LINK,
            Self::File => ARTIFACT_FILE,
        }
    }
}

impl fmt::Display for ArtifactKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ArtifactKind {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            ARTIFACT_SPEC => Ok(Self::Spec),
            ARTIFACT_REPORT => Ok(Self::Report),
            ARTIFACT_DIFF => Ok(Self::Diff),
            ARTIFACT_PULL_REQUEST => Ok(Self::PullRequest),
            ARTIFACT_LINK => Ok(Self::Link),
            ARTIFACT_FILE => Ok(Self::File),
            other => Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                format!("Неизвестный вид артефакта: {other}"),
            )),
        }
    }
}

impl TryFrom<String> for ArtifactKind {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Виды уведомлений и имена действий policy-слоя (notifications / surfaces) ---

pub const NOTIFICATION_QUESTION_ASKED: &str = "question_asked";
pub const NOTIFICATION_ACCEPTANCE_REQUESTED: &str = "acceptance_requested";
pub const NOTIFICATION_APPROVAL_REQUESTED: &str = "approval_requested";
pub const NOTIFICATION_TASK_BLOCKED: &str = "task_blocked";
pub const NOTIFICATION_TASK_DONE: &str = "task_done";
pub const NOTIFICATION_IMP_PROPOSED: &str = "imp_proposed";
pub const NOTIFICATION_KINDS: &[&str] = &[
    NOTIFICATION_QUESTION_ASKED,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_APPROVAL_REQUESTED,
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
    NOTIFICATION_IMP_PROPOSED,
];

/// Имена действий policy-слоя для резолвера получателей и авторизации поверхностей.
pub const ACTION_QUESTION_ANSWER: &str = "question.answer";
pub const ACTION_APPROVAL_DECIDE: &str = "approval.decide";
pub const ACTION_TASK_WRITE: &str = "task.write";
pub const ACTION_IMP_TRIAGE: &str = "imp.triage";
pub const ACTION_TASK_READ: &str = "task.read";
pub const ACTION_WORKFLOW_READ: &str = "workflow.read";
pub const ACTION_ARTIFACT_READ: &str = "artifact.read";
pub const ACTION_QUESTION_READ: &str = "question.read";
pub const ACTION_APPROVAL_READ: &str = "approval.read";
pub const ACTION_TOOL_READ: &str = "tool.read";
pub const ACTION_COO_READ: &str = "coo.read";
pub const ACTION_IMP_READ: &str = "imp.read";
pub const ACTION_SURFACE_READ: &str = "surface.read";

/// Вид персонального уведомления участнику workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NotificationKind {
    QuestionAsked,
    AcceptanceRequested,
    ApprovalRequested,
    TaskBlocked,
    TaskDone,
    ImpProposed,
}

impl NotificationKind {
    /// Каноническое строковое имя вида уведомления.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::QuestionAsked => NOTIFICATION_QUESTION_ASKED,
            Self::AcceptanceRequested => NOTIFICATION_ACCEPTANCE_REQUESTED,
            Self::ApprovalRequested => NOTIFICATION_APPROVAL_REQUESTED,
            Self::TaskBlocked => NOTIFICATION_TASK_BLOCKED,
            Self::TaskDone => NOTIFICATION_TASK_DONE,
            Self::ImpProposed => NOTIFICATION_IMP_PROPOSED,
        }
    }

    /// Действие policy-слоя, которым должен обладать получатель уведомления.
    pub const fn required_action(self) -> &'static str {
        match self {
            Self::QuestionAsked => ACTION_QUESTION_ANSWER,
            Self::AcceptanceRequested | Self::ApprovalRequested => ACTION_APPROVAL_DECIDE,
            Self::TaskBlocked | Self::TaskDone => ACTION_TASK_WRITE,
            Self::ImpProposed => ACTION_IMP_TRIAGE,
        }
    }
}

impl fmt::Display for NotificationKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for NotificationKind {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            NOTIFICATION_QUESTION_ASKED => Ok(Self::QuestionAsked),
            NOTIFICATION_ACCEPTANCE_REQUESTED => Ok(Self::AcceptanceRequested),
            NOTIFICATION_APPROVAL_REQUESTED => Ok(Self::ApprovalRequested),
            NOTIFICATION_TASK_BLOCKED => Ok(Self::TaskBlocked),
            NOTIFICATION_TASK_DONE => Ok(Self::TaskDone),
            NOTIFICATION_IMP_PROPOSED => Ok(Self::ImpProposed),
            other => Err(AppError::validation(format!(
                "Недопустимый вид уведомления: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for NotificationKind {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Коды ошибок офисного слоя ---

pub const ERROR_HANDOFF_NOT_ALLOWED: &str = "handoff_not_allowed";
pub const ERROR_INVALID_HANDOFF_PAYLOAD: &str = "invalid_handoff_payload";
pub const ERROR_HANDOFF_ALREADY_DONE: &str = "handoff_already_done";
pub const ERROR_TASK_BUSY: &str = "task_busy";
pub const ERROR_STEP_LIMIT_REACHED: &str = "step_limit_reached";
pub const ERROR_NO_HANDOFF: &str = "no_handoff";
pub const ERROR_QUESTION_ALREADY_PENDING: &str = "question_already_pending";
pub const ERROR_QUESTION_TIMEOUT: &str = "question_timeout";
pub const ERROR_ACCEPTANCE_DENIED: &str = "acceptance_denied";
pub const ERROR_APPROVAL_TIMEOUT: &str = "approval_timeout";
pub const ERROR_INVALID_SURFACE: &str = "invalid_surface";
pub const ERROR_INVALID_ARGUMENTS: &str = "invalid_arguments";

/// Все канонические доменные коды ошибок офиса.
pub const OFFICE_ERROR_CODES: &[&str] = &[
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_TASK_BUSY,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_NO_HANDOFF,
    ERROR_QUESTION_ALREADY_PENDING,
    ERROR_QUESTION_TIMEOUT,
    ERROR_ACCEPTANCE_DENIED,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_INVALID_SURFACE,
];

// --- Типы доменных событий офиса (совпадают с `berry-events`) ---

pub const EVENT_TASK_CREATED: &str = "task.created";
pub const EVENT_TASK_STATUS_CHANGED: &str = "task.status_changed";
pub const EVENT_TASK_COMMENT_ADDED: &str = "task.comment_added";
pub const EVENT_TASK_CANCELLED: &str = "task.cancelled";
pub const EVENT_TASK_STEP_STARTED: &str = "task.step_started";
pub const EVENT_TASK_STEP_FINISHED: &str = "task.step_finished";
pub const EVENT_TASK_STEP_RESUMED: &str = "task.step_resumed";
pub const EVENT_TASK_STEP_STATUS_CHANGED: &str = "task.step_status_changed";
pub const EVENT_HANDOFF_CREATED: &str = "handoff.created";
pub const EVENT_QUESTION_ASKED: &str = "question.asked";
pub const EVENT_QUESTION_ANSWERED: &str = "question.answered";
pub const EVENT_QUESTION_EXPIRED: &str = "question.expired";
pub const EVENT_QUESTION_CANCELLED: &str = "question.cancelled";
pub const EVENT_APPROVAL_REQUESTED: &str = "approval.requested";
pub const EVENT_APPROVAL_APPROVED: &str = "approval.approved";
pub const EVENT_APPROVAL_DENIED: &str = "approval.denied";
pub const EVENT_APPROVAL_EXPIRED: &str = "approval.expired";
pub const EVENT_APPROVAL_CANCELLED: &str = "approval.cancelled";
pub const EVENT_ARTIFACT_CREATED: &str = "artifact.created";
pub const EVENT_ARTIFACT_UPDATED: &str = "artifact.updated";
pub const EVENT_NOTIFICATION_CREATED: &str = "notification.created";

/// События жизненного цикла профилей, ролей и навыков агентов.
pub const EVENT_PROFILE_CREATED: &str = "profile.created";
pub const EVENT_PROFILE_UPDATED: &str = "profile.updated";
pub const EVENT_PROFILE_DELETED: &str = "profile.deleted";
pub const EVENT_ROLE_UPDATED: &str = "role.updated";
pub const EVENT_SKILL_CREATED: &str = "skill.created";
pub const EVENT_SKILL_UPDATED: &str = "skill.updated";
pub const EVENT_SKILL_DELETED: &str = "skill.deleted";

/// События смены версии плана (публикуются при обработке `plan_change`).
pub const EVENT_WORKFLOW_VERSION_APPROVED: &str = "workflow.version_approved";
pub const EVENT_WORKFLOW_VERSION_REJECTED: &str = "workflow.version_rejected";
pub const EVENT_WORKFLOW_VERSION_EXPIRED: &str = "workflow.version_expired";
pub const EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED: &str = "workflow.plan_version_activated";

// --- Трейты инверсии зависимостей (без импорта identity / workflow / coo) ---

/// Резолвер получателей уведомлений и участников с правом на действие `policy_action`.
///
/// Реализуется в `berry-api` / `berry-bin` поверх `berry_identity::project_recipients`,
/// чтобы `berry-office` не зависел от `berry-identity`.
#[async_trait]
pub trait RecipientResolver: Send + Sync {
    /// Возвращает идентификаторы активных участников workspace/проекта с правом `policy_action`.
    async fn resolve_recipients(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        project_id: Option<Uuid>,
        policy_action: &str,
    ) -> Result<Vec<Uuid>>;
}

/// Проверка права пользователя на открытие поверхности в тулзе `open_surface`.
#[async_trait]
pub trait SurfaceAuthorizer: Send + Sync {
    /// Возвращает `true`, если `user_id` имеет право `required_action` в проекте.
    async fn can_open_surface(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        project_id: Uuid,
        user_id: Uuid,
        required_action: &str,
    ) -> Result<bool>;
}

/// Адаптер `SurfaceAuthorizer` поверх `RecipientResolver` с fallback на `surface.read`.
#[derive(Clone)]
pub struct RecipientSurfaceAuthorizer {
    resolver: Arc<dyn RecipientResolver>,
}

impl RecipientSurfaceAuthorizer {
    /// Создаёт авторизатор поверхностей на базе `RecipientResolver`.
    pub fn new(resolver: Arc<dyn RecipientResolver>) -> Self {
        Self { resolver }
    }
}

#[async_trait]
impl SurfaceAuthorizer for RecipientSurfaceAuthorizer {
    async fn can_open_surface(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        project_id: Uuid,
        user_id: Uuid,
        required_action: &str,
    ) -> Result<bool> {
        let recipients = match self
            .resolver
            .resolve_recipients(conn, workspace_id, Some(project_id), required_action)
            .await
        {
            Ok(list) => list,
            Err(err) if err.status.as_u16() == 400 => {
                self.resolver
                    .resolve_recipients(conn, workspace_id, Some(project_id), ACTION_SURFACE_READ)
                    .await?
            }
            Err(err) => return Err(err),
        };
        Ok(recipients.contains(&user_id))
    }
}

/// Параметры запуска `ExecutionRun` задачи из тулзов `task_create` / `handoff`.
#[derive(Debug, Clone)]
pub struct StartTaskExecutionInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub playbook_slug: Option<String>,
    pub to_role: Option<String>,
    pub from_role: Option<String>,
    pub input_payload: Value,
}

/// Результат запуска прогона задачи через единый DAG-движок.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StartedTaskExecution {
    pub run_id: Uuid,
    pub version_id: Uuid,
    pub playbook_slug: Option<String>,
    pub start_node_key: Option<String>,
    pub to_role: Option<String>,
}

/// Трейт запуска DAG-прогона задачи (реализуется в `berry-workflow` / композиционном корне).
#[async_trait]
pub trait TaskExecutionStarter: Send + Sync {
    /// Создаёт версию плана и запускает `ExecutionRun` в текущей транзакции.
    async fn start_execution(
        &self,
        conn: &mut PgConnection,
        input: StartTaskExecutionInput,
    ) -> Result<StartedTaskExecution>;
}

/// Обработчик решений по подтверждениям вида `plan_change` (подключается из `berry-workflow`).
#[async_trait]
pub trait PlanChangeHandler: Send + Sync {
    /// Применяет решение (`approve`/`deny`) к версии плана `plan_version_id`.
    async fn on_plan_change_decided(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        plan_version_id: Uuid,
        decision: ApprovalDecision,
        decided_by: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()>;

    /// Переводит просроченную версию плана `plan_version_id` в `expired`.
    async fn on_plan_change_expired(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        plan_version_id: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()>;
}

/// Хуки уведомления движка о переходе хода в `waiting_human` и возврате в `running`.
#[async_trait]
pub trait TurnWaitingHumanHooks: Send + Sync {
    /// Вызывается при приостановке хода в `waiting_human`.
    async fn on_waiting_human(
        &self,
        conn: &mut PgConnection,
        turn_id: Uuid,
        wait_kind: &str,
    ) -> Result<()>;

    /// Вызывается при возобновлении хода из `waiting_human`.
    async fn on_resumed(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()>;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn task_and_step_status_roundtrip_and_flags() {
        for status in TaskStatus::ALL {
            let text = status.as_str();
            assert_eq!(TaskStatus::from_str(text).unwrap(), status);
            assert_eq!(TaskStatus::try_from(text.to_string()).unwrap(), status);
            assert_eq!(status.to_string(), text);
            assert_eq!(
                status.is_final(),
                matches!(status, TaskStatus::Done | TaskStatus::Cancelled)
            );
        }
        assert!(TaskStatus::from_str("bogus").is_err());

        for (st, active, terminal) in [
            (StepStatus::Queued, true, false),
            (StepStatus::Running, true, false),
            (StepStatus::WaitingHuman, true, false),
            (StepStatus::Succeeded, false, true),
            (StepStatus::Failed, false, true),
            (StepStatus::Cancelled, false, true),
        ] {
            assert_eq!(st.is_active(), active);
            assert_eq!(st.is_final(), terminal);
            assert_eq!(StepStatus::from_str(st.as_str()).unwrap(), st);
        }
    }

    #[test]
    fn approval_question_artifact_notification_enums_parse_and_map() {
        assert_eq!(
            ApprovalDecision::Approve.target_status(),
            ApprovalStatus::Approved
        );
        assert_eq!(
            ApprovalDecision::Deny.target_status(),
            ApprovalStatus::Denied
        );
        assert_eq!(
            ApprovalKind::from_str("plan_change").unwrap(),
            ApprovalKind::PlanChange
        );
        assert_eq!(
            QuestionStatus::from_str("pending").unwrap(),
            QuestionStatus::Pending
        );
        assert!(QuestionStatus::Answered.is_final());
        assert!(!QuestionStatus::Pending.is_final());
        assert_eq!(
            ArtifactKind::from_str("pull_request").unwrap(),
            ArtifactKind::PullRequest
        );
        assert_eq!(
            NotificationKind::QuestionAsked.required_action(),
            ACTION_QUESTION_ANSWER
        );
        assert_eq!(
            NotificationKind::AcceptanceRequested.required_action(),
            ACTION_APPROVAL_DECIDE
        );
        assert_eq!(
            NotificationKind::ApprovalRequested.required_action(),
            ACTION_APPROVAL_DECIDE
        );
        assert_eq!(
            NotificationKind::TaskBlocked.required_action(),
            ACTION_TASK_WRITE
        );
        assert_eq!(
            NotificationKind::TaskDone.required_action(),
            ACTION_TASK_WRITE
        );
        assert_eq!(
            NotificationKind::ImpProposed.required_action(),
            ACTION_IMP_TRIAGE
        );
        assert_eq!(OFFICE_ERROR_CODES.len(), 11);
    }
}
