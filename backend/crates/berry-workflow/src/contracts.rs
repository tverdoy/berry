//! Контракты DAG-движка `berry-workflow`: типы узлов, условия рёбер, статусы версий,
//! прогонов и исполнений узлов, классификация повторяемых/неповторяемых ошибок,
//! схемы определения плана (`PlanDefinition`, `PlanNode`, `PlanEdge`, `PlanLimits`)
//! и типы доменных событий.

use std::fmt;
use std::str::FromStr;

use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

// --- Типы узлов DAG (8 канонических типов v2) ---

pub const NODE_TYPE_AGENT: &str = "agent";
pub const NODE_TYPE_GATE: &str = "gate";
pub const NODE_TYPE_COMMAND_GATE: &str = "command_gate";
pub const NODE_TYPE_QUESTION: &str = "question";
pub const NODE_TYPE_HUMAN_APPROVAL: &str = "human_approval";
pub const NODE_TYPE_PARALLEL_FANOUT: &str = "parallel_fanout";
pub const NODE_TYPE_JOIN: &str = "join";
pub const NODE_TYPE_MERGE: &str = "merge";

/// Все 8 допустимых типов узлов DAG-плана.
pub const NODE_TYPES: &[&str] = &[
    NODE_TYPE_AGENT,
    NODE_TYPE_GATE,
    NODE_TYPE_COMMAND_GATE,
    NODE_TYPE_QUESTION,
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPE_PARALLEL_FANOUT,
    NODE_TYPE_JOIN,
    NODE_TYPE_MERGE,
];

/// Тип узла DAG-плана.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeType {
    Agent,
    Gate,
    CommandGate,
    Question,
    HumanApproval,
    ParallelFanout,
    Join,
    Merge,
}

impl NodeType {
    /// Все 8 типов узлов в каноническом порядке.
    pub const ALL: [Self; 8] = [
        Self::Agent,
        Self::Gate,
        Self::CommandGate,
        Self::Question,
        Self::HumanApproval,
        Self::ParallelFanout,
        Self::Join,
        Self::Merge,
    ];

    /// Строковое представление типа узла в PostgreSQL и JSON.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Agent => NODE_TYPE_AGENT,
            Self::Gate => NODE_TYPE_GATE,
            Self::CommandGate => NODE_TYPE_COMMAND_GATE,
            Self::Question => NODE_TYPE_QUESTION,
            Self::HumanApproval => NODE_TYPE_HUMAN_APPROVAL,
            Self::ParallelFanout => NODE_TYPE_PARALLEL_FANOUT,
            Self::Join => NODE_TYPE_JOIN,
            Self::Merge => NODE_TYPE_MERGE,
        }
    }
}

impl fmt::Display for NodeType {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for NodeType {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            NODE_TYPE_AGENT => Ok(Self::Agent),
            NODE_TYPE_GATE => Ok(Self::Gate),
            NODE_TYPE_COMMAND_GATE => Ok(Self::CommandGate),
            NODE_TYPE_QUESTION => Ok(Self::Question),
            NODE_TYPE_HUMAN_APPROVAL => Ok(Self::HumanApproval),
            NODE_TYPE_PARALLEL_FANOUT => Ok(Self::ParallelFanout),
            NODE_TYPE_JOIN => Ok(Self::Join),
            NODE_TYPE_MERGE => Ok(Self::Merge),
            other => Err(AppError::validation(format!(
                "Неизвестный тип узла DAG: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for NodeType {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Условия рёбер / исходы узлов ---

pub const OUTCOME_SUCCESS: &str = "success";
pub const OUTCOME_REWORK: &str = "rework";
pub const OUTCOME_FAILURE: &str = "failure";
pub const OUTCOME_HUMAN_REJECT: &str = "human_reject";
pub const OUTCOME_CONFLICT: &str = "conflict";

/// Все 5 допустимых условий рёбер и исходов узлов DAG.
pub const EDGE_CONDITIONS: &[&str] = &[
    OUTCOME_SUCCESS,
    OUTCOME_REWORK,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_CONFLICT,
];

/// Условия рёбер, ограничивающие циклы и учитываемые в счётчике `rework_count`.
pub const REWORK_CONDITIONS: &[&str] = &[OUTCOME_REWORK, OUTCOME_HUMAN_REJECT, OUTCOME_CONFLICT];

/// Условие перехода по ребру графа / исход исполнения узла.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EdgeCondition {
    Success,
    Rework,
    Failure,
    HumanReject,
    Conflict,
}

impl EdgeCondition {
    /// Все допустимые условия рёбер в каноническом порядке.
    pub const ALL: [Self; 5] = [
        Self::Success,
        Self::Rework,
        Self::Failure,
        Self::HumanReject,
        Self::Conflict,
    ];

    /// Строковое представление условия ребра.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Success => OUTCOME_SUCCESS,
            Self::Rework => OUTCOME_REWORK,
            Self::Failure => OUTCOME_FAILURE,
            Self::HumanReject => OUTCOME_HUMAN_REJECT,
            Self::Conflict => OUTCOME_CONFLICT,
        }
    }

    /// Возвращает `true`, если условие относится к возвратным (`rework | human_reject | conflict`).
    pub const fn is_rework(self) -> bool {
        matches!(self, Self::Rework | Self::HumanReject | Self::Conflict)
    }

    /// Возвращает `true`, если исход допустим для модельного handoff (`success | rework | failure`).
    pub const fn is_agent_outcome(self) -> bool {
        matches!(self, Self::Success | Self::Rework | Self::Failure)
    }
}

impl fmt::Display for EdgeCondition {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for EdgeCondition {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            OUTCOME_SUCCESS => Ok(Self::Success),
            OUTCOME_REWORK => Ok(Self::Rework),
            OUTCOME_FAILURE => Ok(Self::Failure),
            OUTCOME_HUMAN_REJECT => Ok(Self::HumanReject),
            OUTCOME_CONFLICT => Ok(Self::Conflict),
            other => Err(AppError::validation(format!(
                "Неизвестное условие ребра: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for EdgeCondition {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

/// Возвращает `true`, если строковое условие является возвратным (`rework | human_reject | conflict`).
pub fn is_rework_condition(condition: &str) -> bool {
    REWORK_CONDITIONS.contains(&condition)
}

// --- Статусы версии плана (`workflow_versions`) ---

pub const VERSION_PENDING_APPROVAL: &str = "pending_approval";
pub const VERSION_ACTIVE: &str = "active";
pub const VERSION_SUPERSEDED: &str = "superseded";
pub const VERSION_REJECTED: &str = "rejected";
pub const VERSION_EXPIRED: &str = "expired";

/// Все допустимые статусы версии плана.
pub const VERSION_STATUSES: &[&str] = &[
    VERSION_PENDING_APPROVAL,
    VERSION_ACTIVE,
    VERSION_SUPERSEDED,
    VERSION_REJECTED,
    VERSION_EXPIRED,
];

/// Статус неизменяемой версии DAG-плана.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VersionStatus {
    PendingApproval,
    Active,
    Superseded,
    Rejected,
    Expired,
}

impl VersionStatus {
    /// Строковое представление статуса версии плана.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::PendingApproval => VERSION_PENDING_APPROVAL,
            Self::Active => VERSION_ACTIVE,
            Self::Superseded => VERSION_SUPERSEDED,
            Self::Rejected => VERSION_REJECTED,
            Self::Expired => VERSION_EXPIRED,
        }
    }
}

impl fmt::Display for VersionStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for VersionStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            VERSION_PENDING_APPROVAL => Ok(Self::PendingApproval),
            VERSION_ACTIVE => Ok(Self::Active),
            VERSION_SUPERSEDED => Ok(Self::Superseded),
            VERSION_REJECTED => Ok(Self::Rejected),
            VERSION_EXPIRED => Ok(Self::Expired),
            other => Err(AppError::validation(format!(
                "Неизвестный статус версии плана: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for VersionStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Статусы прогона (`execution_runs`) ---

pub const RUN_RUNNING: &str = "running";
pub const RUN_WAITING_HUMAN: &str = "waiting_human";
pub const RUN_COMPLETED: &str = "completed";
pub const RUN_FAILED: &str = "failed";
pub const RUN_CANCELLED: &str = "cancelled";

pub const RUN_STATUSES: &[&str] = &[
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_CANCELLED,
];

/// Активные статусы прогона (у задачи не более одного активного прогона).
pub const RUN_ACTIVE_STATUSES: &[&str] = &[RUN_RUNNING, RUN_WAITING_HUMAN];
/// Итоговые статусы прогона.
pub const RUN_FINAL_STATUSES: &[&str] = &[RUN_COMPLETED, RUN_FAILED, RUN_CANCELLED];

/// Статус DAG-прогона задачи (`execution_runs`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunStatus {
    Running,
    WaitingHuman,
    Completed,
    Failed,
    Cancelled,
}

impl RunStatus {
    /// Строковое представление статуса прогона.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Running => RUN_RUNNING,
            Self::WaitingHuman => RUN_WAITING_HUMAN,
            Self::Completed => RUN_COMPLETED,
            Self::Failed => RUN_FAILED,
            Self::Cancelled => RUN_CANCELLED,
        }
    }

    /// Возвращает `true`, если прогон активен (`running` или `waiting_human`).
    pub const fn is_active(self) -> bool {
        matches!(self, Self::Running | Self::WaitingHuman)
    }

    /// Возвращает `true`, если прогон завершён (`completed`, `failed` или `cancelled`).
    pub const fn is_final(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Cancelled)
    }
}

impl fmt::Display for RunStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for RunStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            RUN_RUNNING => Ok(Self::Running),
            RUN_WAITING_HUMAN => Ok(Self::WaitingHuman),
            RUN_COMPLETED => Ok(Self::Completed),
            RUN_FAILED => Ok(Self::Failed),
            RUN_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation(format!(
                "Неизвестный статус прогона: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for RunStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Статусы исполнения узла (`node_executions`) ---

pub const NODE_EXEC_QUEUED: &str = "queued";
pub const NODE_EXEC_RUNNING: &str = "running";
pub const NODE_EXEC_WAITING_HUMAN: &str = "waiting_human";
pub const NODE_EXEC_SUCCEEDED: &str = "succeeded";
pub const NODE_EXEC_FAILED: &str = "failed";
pub const NODE_EXEC_CANCELLED: &str = "cancelled";

pub const NODE_EXEC_STATUSES: &[&str] = &[
    NODE_EXEC_QUEUED,
    NODE_EXEC_RUNNING,
    NODE_EXEC_WAITING_HUMAN,
    NODE_EXEC_SUCCEEDED,
    NODE_EXEC_FAILED,
    NODE_EXEC_CANCELLED,
];

/// Активные статусы исполнения узла.
pub const NODE_EXEC_ACTIVE_STATUSES: &[&str] =
    &[NODE_EXEC_QUEUED, NODE_EXEC_RUNNING, NODE_EXEC_WAITING_HUMAN];

/// Итоговые статусы исполнения узла.
pub const NODE_EXEC_FINAL_STATUSES: &[&str] =
    &[NODE_EXEC_SUCCEEDED, NODE_EXEC_FAILED, NODE_EXEC_CANCELLED];

/// Статус исполнения узла DAG (`node_executions`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeExecStatus {
    Queued,
    Running,
    WaitingHuman,
    Succeeded,
    Failed,
    Cancelled,
}

impl NodeExecStatus {
    /// Строковое представление статуса исполнения узла.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Queued => NODE_EXEC_QUEUED,
            Self::Running => NODE_EXEC_RUNNING,
            Self::WaitingHuman => NODE_EXEC_WAITING_HUMAN,
            Self::Succeeded => NODE_EXEC_SUCCEEDED,
            Self::Failed => NODE_EXEC_FAILED,
            Self::Cancelled => NODE_EXEC_CANCELLED,
        }
    }

    /// Возвращает `true`, если исполнение узла активно.
    pub const fn is_active(self) -> bool {
        matches!(self, Self::Queued | Self::Running | Self::WaitingHuman)
    }

    /// Возвращает `true`, если исполнение узла завершено.
    pub const fn is_final(self) -> bool {
        matches!(self, Self::Succeeded | Self::Failed | Self::Cancelled)
    }
}

impl fmt::Display for NodeExecStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for NodeExecStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            NODE_EXEC_QUEUED => Ok(Self::Queued),
            NODE_EXEC_RUNNING => Ok(Self::Running),
            NODE_EXEC_WAITING_HUMAN => Ok(Self::WaitingHuman),
            NODE_EXEC_SUCCEEDED => Ok(Self::Succeeded),
            NODE_EXEC_FAILED => Ok(Self::Failed),
            NODE_EXEC_CANCELLED => Ok(Self::Cancelled),
            other => Err(AppError::validation(format!(
                "Неизвестный статус исполнения узла: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for NodeExecStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Режимы узлов `join`, `command_gate`, `merge`, `gate` ---

pub const JOIN_MODE_ALL_SUCCEEDED: &str = "all_succeeded";
pub const JOIN_MODE_FAIL_FAST: &str = "fail_fast";

pub const GATE_CHECK_ARTIFACT_EXISTS: &str = "artifact_exists";
pub const GATE_CHECK_ARTIFACT_COUNT_MIN: &str = "artifact_count_min";

/// Режим синхронизации параллельных веток на узле `join`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JoinMode {
    #[default]
    AllSucceeded,
    FailFast,
}

impl JoinMode {
    /// Строковое представление режима `join`.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::AllSucceeded => JOIN_MODE_ALL_SUCCEEDED,
            Self::FailFast => JOIN_MODE_FAIL_FAST,
        }
    }
}

/// Исход узла `command_gate` при ненулевом коде возврата команды.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CommandGateFailOutcome {
    #[default]
    Rework,
    Failure,
}

impl CommandGateFailOutcome {
    /// Строковое представление исхода отказа `command_gate`.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Rework => OUTCOME_REWORK,
            Self::Failure => OUTCOME_FAILURE,
        }
    }
}

/// Стратегия слияния веток в узле `merge`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MergeStrategy {
    #[default]
    Ort,
    ThreeWay,
}

/// Вид детерминированной проверки в узле `gate`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GateCheckKind {
    ArtifactExists,
    ArtifactCountMin,
}

// --- Коды ошибок плана, остановки прогона и попыток узлов ---

pub const ERROR_INVALID_PLAN: &str = "invalid_plan";
pub const ERROR_PLAN_NOT_FOUND: &str = "plan_not_found";
pub const ERROR_PLAN_CHANGE_CONFLICT: &str = "plan_change_conflicts_with_active_nodes";
pub const ERROR_COMMAND_GATE_FORBIDDEN: &str = "command_gate_forbidden";

pub const ERROR_NO_ROUTE: &str = "no_route";
pub const ERROR_BUDGET_EXHAUSTED: &str = "budget_exhausted";
pub const ERROR_ITERATION_LIMIT_REACHED: &str = "iteration_limit_reached";
pub const ERROR_REWORK_LIMIT_REACHED: &str = "rework_limit_reached";
pub const ERROR_CIRCUIT_BREAKER_OPEN: &str = "circuit_breaker_open";

/// Все коды остановки прогона (`failed` + задача `blocked`).
pub const RUN_STOP_CODES: &[&str] = &[
    ERROR_NO_ROUTE,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_CIRCUIT_BREAKER_OPEN,
];

/// Коды остановки прогона, публикующие `workflow.budget_exhausted` / `workflow.limits_reached`.
pub const STOP_EVENT_CODES: &[&str] = &[
    ERROR_BUDGET_EXHAUSTED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_CIRCUIT_BREAKER_OPEN,
];

pub const ERROR_EXECUTOR_LOST: &str = "executor_lost";
pub const ERROR_NODE_TIMEOUT: &str = "node_timeout";
pub const ERROR_WORKER_INTERRUPTED: &str = "worker_interrupted";
pub const ERROR_TURN_TIMEOUT: &str = "turn_timeout";
pub const ERROR_NO_HANDOFF: &str = "no_handoff";
pub const ERROR_HANDOFF_NOT_IN_PLAN: &str = "handoff_not_in_plan";
pub const ERROR_OUTCOME_REQUIRED: &str = "outcome_required";
pub const ERROR_INVALID_HANDOFF_PAYLOAD: &str = "invalid_handoff_payload";
pub const ERROR_QUESTION_TIMEOUT: &str = "question_timeout";
pub const ERROR_APPROVAL_TIMEOUT: &str = "approval_timeout";
pub const ERROR_TOOL_ITERATION_LIMIT: &str = "tool_iteration_limit";
pub const ERROR_UNEXPECTED_TOOL_CALL: &str = "unexpected_tool_call";
pub const ERROR_MODEL_NOT_CONFIGURED: &str = "model_not_configured";
pub const ERROR_NODE_EXECUTION_ERROR: &str = "node_execution_error";
pub const ERROR_CANCELLED: &str = "cancelled";
pub const ERROR_MERGE_CONFLICT: &str = "merge_conflict";

/// Коды ошибок провайдера LLM (совпадают с `berry_agent::ProviderErrorCode`).
pub const PROVIDER_ERROR_CODES: &[&str] = &[
    "provider_auth",
    "provider_rate_limited",
    "provider_timeout",
    "provider_unavailable",
    "provider_bad_request",
    "context_too_large",
    "provider_protocol",
    "incomplete_stream",
];

/// Повторяемые коды отказов узла (допускают транзиентный ретрай в пределах `max_retries`).
pub const RETRYABLE_ERROR_CODES: &[&str] = &[
    ERROR_EXECUTOR_LOST,
    ERROR_NODE_TIMEOUT,
    ERROR_WORKER_INTERRUPTED,
    ERROR_TURN_TIMEOUT,
    "provider_auth",
    "provider_rate_limited",
    "provider_timeout",
    "provider_unavailable",
    "provider_bad_request",
    "context_too_large",
    "provider_protocol",
    "incomplete_stream",
];

/// Неповторяемые коды отказов узла (конфигурационные и модельные решения не ретраятся).
pub const NON_RETRYABLE_ERROR_CODES: &[&str] = &[
    ERROR_NO_HANDOFF,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_OUTCOME_REQUIRED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_QUESTION_TIMEOUT,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_TOOL_ITERATION_LIMIT,
    ERROR_UNEXPECTED_TOOL_CALL,
    ERROR_MODEL_NOT_CONFIGURED,
    ERROR_COMMAND_GATE_FORBIDDEN,
    ERROR_NODE_EXECUTION_ERROR,
    ERROR_CANCELLED,
    ERROR_MERGE_CONFLICT,
];

/// Возвращает `true`, если код ошибки допускает транзиентный повтор исполнения узла.
pub fn is_retryable_error(error_code: Option<&str>) -> bool {
    let Some(code) = error_code else {
        return false;
    };
    RETRYABLE_ERROR_CODES.contains(&code)
}

// --- Типы доменных событий `workflow.*` и `playbook.*` ---

pub const EVENT_WORKFLOW_PLAN_CREATED: &str = "workflow.plan_created";
pub const EVENT_WORKFLOW_VERSION_CREATED: &str = "workflow.version_created";
pub const EVENT_WORKFLOW_VERSION_APPROVED: &str = "workflow.version_approved";
pub const EVENT_WORKFLOW_VERSION_REJECTED: &str = "workflow.version_rejected";
pub const EVENT_WORKFLOW_VERSION_EXPIRED: &str = "workflow.version_expired";
pub const EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED: &str = "workflow.plan_version_activated";
pub const EVENT_WORKFLOW_RUN_STARTED: &str = "workflow.run_started";
pub const EVENT_WORKFLOW_RUN_FINISHED: &str = "workflow.run_finished";
pub const EVENT_WORKFLOW_RUN_CANCELLED: &str = "workflow.run_cancelled";
pub const EVENT_WORKFLOW_NODE_STARTED: &str = "workflow.node_started";
pub const EVENT_WORKFLOW_NODE_FINISHED: &str = "workflow.node_finished";
pub const EVENT_WORKFLOW_STEERING_SENT: &str = "workflow.steering_sent";
pub const EVENT_WORKFLOW_BUDGET_CHANGED: &str = "workflow.budget_changed";
pub const EVENT_WORKFLOW_BUDGET_EXHAUSTED: &str = "workflow.budget_exhausted";
pub const EVENT_WORKFLOW_LIMITS_REACHED: &str = "workflow.limits_reached";

pub const EVENT_PLAYBOOK_CREATED: &str = "playbook.created";
pub const EVENT_PLAYBOOK_UPDATED: &str = "playbook.updated";
pub const EVENT_PLAYBOOK_DELETED: &str = "playbook.deleted";

// --- Схема определения плана (`PlanDefinition`, `PlanNode`, `PlanEdge`, `PlanLimits`) ---

fn default_min_count() -> i32 {
    1
}

fn default_command_gate_timeout() -> i32 {
    300
}

/// Проверка артефактов для детерминированного узла `gate`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GateCheck {
    pub kind: GateCheckKind,
    #[serde(default)]
    pub artifact_kind: Option<String>,
    #[serde(default = "default_min_count")]
    pub min_count: i32,
}

/// Лимиты бюджета и циклов, заданные в плане (план может только снизить лимиты настроек).
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanLimits {
    #[serde(default)]
    pub cost_usd: Option<f64>,
    #[serde(default)]
    pub tokens: Option<i64>,
    #[serde(default)]
    pub max_iterations: Option<i32>,
    #[serde(default)]
    pub max_rework: Option<i32>,
}

/// Узел DAG-плана (8 типов с дискриминатором `type`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum PlanNode {
    /// Модельный узел профиля агента.
    Agent {
        key: String,
        title: String,
        role: String,
        #[serde(default)]
        instructions: Option<String>,
        #[serde(default)]
        output_schema: Option<Value>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Опциональный безмодельный узел приёмки человеком.
    HumanApproval {
        key: String,
        title: String,
        #[serde(default)]
        summary: Option<String>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Безмодельный узел детерминированных проверок артефактов.
    Gate {
        key: String,
        title: String,
        checks: Vec<GateCheck>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Детерминированный прогон shell-команд в песочнице без LLM.
    CommandGate {
        key: String,
        title: String,
        commands: Vec<String>,
        #[serde(default = "default_command_gate_timeout")]
        timeout_seconds: i32,
        #[serde(default)]
        cwd: Option<String>,
        #[serde(default)]
        fail_outcome: CommandGateFailOutcome,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Безмодельный узел вопроса человеку.
    Question {
        key: String,
        title: String,
        question: String,
        #[serde(default)]
        context: Option<String>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Параллельное разветвление на несколько независимых веток.
    ParallelFanout {
        key: String,
        title: String,
        branches: Vec<String>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Синхронизация параллельных веток текущего `fanout_group_id`.
    Join {
        key: String,
        title: String,
        #[serde(default)]
        mode: JoinMode,
        #[serde(default)]
        fanout_key: Option<String>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
    /// Слияние параллельных веток в bare-зеркале через `git merge-tree --write-tree`.
    Merge {
        key: String,
        title: String,
        #[serde(default)]
        strategy: MergeStrategy,
        #[serde(default)]
        target_branch: Option<String>,
        #[serde(default)]
        max_attempts: Option<i32>,
        #[serde(default)]
        max_retries: Option<i32>,
    },
}

impl PlanNode {
    /// Возвращает ключ узла.
    pub fn key(&self) -> &str {
        match self {
            Self::Agent { key, .. }
            | Self::HumanApproval { key, .. }
            | Self::Gate { key, .. }
            | Self::CommandGate { key, .. }
            | Self::Question { key, .. }
            | Self::ParallelFanout { key, .. }
            | Self::Join { key, .. }
            | Self::Merge { key, .. } => key,
        }
    }

    /// Возвращает заголовок узла.
    pub fn title(&self) -> &str {
        match self {
            Self::Agent { title, .. }
            | Self::HumanApproval { title, .. }
            | Self::Gate { title, .. }
            | Self::CommandGate { title, .. }
            | Self::Question { title, .. }
            | Self::ParallelFanout { title, .. }
            | Self::Join { title, .. }
            | Self::Merge { title, .. } => title,
        }
    }

    /// Возвращает тип узла.
    pub const fn node_type(&self) -> NodeType {
        match self {
            Self::Agent { .. } => NodeType::Agent,
            Self::HumanApproval { .. } => NodeType::HumanApproval,
            Self::Gate { .. } => NodeType::Gate,
            Self::CommandGate { .. } => NodeType::CommandGate,
            Self::Question { .. } => NodeType::Question,
            Self::ParallelFanout { .. } => NodeType::ParallelFanout,
            Self::Join { .. } => NodeType::Join,
            Self::Merge { .. } => NodeType::Merge,
        }
    }

    /// Возвращает ключ роли для модельного узла (`None` для безмодельных узлов).
    pub fn role(&self) -> Option<&str> {
        match self {
            Self::Agent { role, .. } => Some(role.as_str()),
            _ => None,
        }
    }

    /// Возвращает необязательный предел `max_attempts` узла.
    pub const fn max_attempts(&self) -> Option<i32> {
        match self {
            Self::Agent { max_attempts, .. }
            | Self::HumanApproval { max_attempts, .. }
            | Self::Gate { max_attempts, .. }
            | Self::CommandGate { max_attempts, .. }
            | Self::Question { max_attempts, .. }
            | Self::ParallelFanout { max_attempts, .. }
            | Self::Join { max_attempts, .. }
            | Self::Merge { max_attempts, .. } => *max_attempts,
        }
    }

    /// Возвращает необязательный предел транзиентных ретраев `max_retries` узла.
    pub const fn max_retries(&self) -> Option<i32> {
        match self {
            Self::Agent { max_retries, .. }
            | Self::HumanApproval { max_retries, .. }
            | Self::Gate { max_retries, .. }
            | Self::CommandGate { max_retries, .. }
            | Self::Question { max_retries, .. }
            | Self::ParallelFanout { max_retries, .. }
            | Self::Join { max_retries, .. }
            | Self::Merge { max_retries, .. } => *max_retries,
        }
    }

    /// Возвращает список веток для `ParallelFanout`.
    pub fn fanout_branches(&self) -> Option<&[String]> {
        match self {
            Self::ParallelFanout { branches, .. } => Some(branches.as_slice()),
            _ => None,
        }
    }
}

/// Ребро DAG-плана: переход из узла `from_key` в `to_key` по условию `condition`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanEdge {
    pub from_key: String,
    pub to_key: String,
    pub condition: EdgeCondition,
}

/// Полное определение DAG-плана версии.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanDefinition {
    pub start: String,
    pub nodes: Vec<PlanNode>,
    #[serde(default)]
    pub edges: Vec<PlanEdge>,
    #[serde(default)]
    pub limits: PlanLimits,
}

impl PlanDefinition {
    /// Возвращает узел по ключу (`None`, если узел отсутствует).
    pub fn node(&self, key: &str) -> Option<&PlanNode> {
        self.nodes.iter().find(|n| n.key() == key)
    }

    /// Возвращает все ключи узлов в порядке объявления.
    pub fn node_keys(&self) -> Vec<&str> {
        self.nodes.iter().map(PlanNode::key).collect()
    }

    /// Возвращает ребро из `node_key` по заданному `EdgeCondition`.
    pub fn edge_for(&self, node_key: &str, condition: EdgeCondition) -> Option<&PlanEdge> {
        self.edges
            .iter()
            .find(|e| e.from_key == node_key && e.condition == condition)
    }

    /// Возвращает ребро из `node_key` по строковому имени условия.
    pub fn edge_for_str(&self, node_key: &str, condition: &str) -> Option<&PlanEdge> {
        let parsed = EdgeCondition::from_str(condition).ok()?;
        self.edge_for(node_key, parsed)
    }

    /// Возвращает все исходящие рёбра из узла `node_key`.
    pub fn outgoing_edges(&self, node_key: &str) -> Vec<&PlanEdge> {
        self.edges
            .iter()
            .filter(|e| e.from_key == node_key)
            .collect()
    }

    /// Возвращает `true`, если план содержит хотя бы один узел `command_gate`.
    pub fn has_command_gate(&self) -> bool {
        self.nodes
            .iter()
            .any(|n| n.node_type() == NodeType::CommandGate)
    }

    /// Возвращает допустимые исходы `handoff` для модельного узла из активного графа.
    pub fn allowed_agent_outcomes(&self, node_key: &str) -> Vec<String> {
        let mut ordered = Vec::new();
        for edge in &self.edges {
            if edge.from_key == node_key && edge.condition.is_agent_outcome() {
                let s = edge.condition.as_str().to_string();
                if !ordered.contains(&s) {
                    ordered.push(s);
                }
            }
        }
        if ordered.is_empty() {
            return vec![OUTCOME_SUCCESS.to_string(), OUTCOME_FAILURE.to_string()];
        }
        ordered
    }
}

/// Сегмент пути поля в проблеме валидации (`loc` совместим с JSON-массивом строк и индексов).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(untagged)]
pub enum LocSegment {
    Key(String),
    Index(usize),
}

impl From<&str> for LocSegment {
    fn from(s: &str) -> Self {
        Self::Key(s.to_string())
    }
}

impl From<String> for LocSegment {
    fn from(s: String) -> Self {
        Self::Key(s)
    }
}

impl From<usize> for LocSegment {
    fn from(idx: usize) -> Self {
        Self::Index(idx)
    }
}

/// Проблема статической валидации DAG-плана с точным путём поля `loc`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlanProblem {
    pub code: String,
    pub message: String,
    pub node_key: Option<String>,
    pub loc: Vec<LocSegment>,
}

impl PlanProblem {
    /// Создаёт проблему валидации с заданными полями.
    pub fn new(
        code: impl Into<String>,
        message: impl Into<String>,
        node_key: Option<String>,
        loc: Vec<LocSegment>,
    ) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
            node_key,
            loc,
        }
    }
}

/// JSON Schema (Draft 2020-12) определения плана для тулза `workflow_plan`.
pub fn plan_json_schema() -> Value {
    json!({
        "type": "object",
        "additionalProperties": false,
        "required": ["start", "nodes"],
        "properties": {
            "start": { "type": "string", "minLength": 1, "maxLength": 64 },
            "nodes": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "oneOf": [
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title", "role"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "agent" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "role": { "type": "string", "minLength": 1, "maxLength": 32 },
                                "instructions": { "type": ["string", "null"], "maxLength": 4000 },
                                "output_schema": { "type": ["object", "null"] },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "human_approval" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "summary": { "type": ["string", "null"], "maxLength": 4000 },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title", "checks"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "gate" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "checks": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "additionalProperties": false,
                                        "required": ["kind"],
                                        "properties": {
                                            "kind": { "type": "string", "enum": ["artifact_exists", "artifact_count_min"] },
                                            "artifact_kind": { "type": ["string", "null"] },
                                            "min_count": { "type": "integer", "minimum": 1, "default": 1 }
                                        }
                                    }
                                },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title", "commands"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "command_gate" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "commands": { "type": "array", "minItems": 1, "items": { "type": "string", "minLength": 1 } },
                                "timeout_seconds": { "type": "integer", "minimum": 1, "maximum": 3600, "default": 300 },
                                "cwd": { "type": ["string", "null"], "maxLength": 512 },
                                "fail_outcome": { "type": "string", "enum": ["rework", "failure"], "default": "rework" },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title", "question"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "question" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "question": { "type": "string", "minLength": 1, "maxLength": 4000 },
                                "context": { "type": ["string", "null"], "maxLength": 4000 },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title", "branches"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "parallel_fanout" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "branches": { "type": "array", "minItems": 1, "items": { "type": "string", "minLength": 1 } },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "join" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "mode": { "type": "string", "enum": ["all_succeeded", "fail_fast"], "default": "all_succeeded" },
                                "fanout_key": { "type": ["string", "null"], "minLength": 1, "maxLength": 64 },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        },
                        {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["key", "type", "title"],
                            "properties": {
                                "key": { "type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64 },
                                "type": { "const": "merge" },
                                "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                                "strategy": { "type": "string", "enum": ["ort", "three_way"], "default": "ort" },
                                "target_branch": { "type": ["string", "null"], "maxLength": 256 },
                                "max_attempts": { "type": ["integer", "null"], "minimum": 1 },
                                "max_retries": { "type": ["integer", "null"], "minimum": 0 }
                            }
                        }
                    ]
                }
            },
            "edges": {
                "type": "array",
                "default": [],
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["from_key", "to_key", "condition"],
                    "properties": {
                        "from_key": { "type": "string", "minLength": 1, "maxLength": 64 },
                        "to_key": { "type": "string", "minLength": 1, "maxLength": 64 },
                        "condition": { "type": "string", "enum": ["success", "rework", "failure", "human_reject", "conflict"] }
                    }
                }
            },
            "limits": {
                "type": "object",
                "additionalProperties": false,
                "default": {},
                "properties": {
                    "cost_usd": { "type": ["number", "null"], "exclusiveMinimum": 0 },
                    "tokens": { "type": ["integer", "null"], "minimum": 1 },
                    "max_iterations": { "type": ["integer", "null"], "minimum": 1 },
                    "max_rework": { "type": ["integer", "null"], "minimum": 1 }
                }
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retryable_and_rework_classification_matches_spec() {
        for code in RETRYABLE_ERROR_CODES {
            assert!(is_retryable_error(Some(code)), "expected retryable: {code}");
        }
        for code in NON_RETRYABLE_ERROR_CODES {
            assert!(
                !is_retryable_error(Some(code)),
                "expected non-retryable: {code}"
            );
        }
        assert!(!is_retryable_error(None));
        assert!(!is_retryable_error(Some("command_gate_exit_1")));

        assert!(is_rework_condition("rework"));
        assert!(is_rework_condition("human_reject"));
        assert!(is_rework_condition("conflict"));
        assert!(!is_rework_condition("success"));
        assert!(!is_rework_condition("failure"));
    }

    #[test]
    fn enums_roundtrip_all_variants() {
        for nt in NodeType::ALL {
            assert_eq!(NodeType::from_str(nt.as_str()).unwrap(), nt);
            assert_eq!(NodeType::try_from(nt.to_string()).unwrap(), nt);
        }
        assert!(NodeType::from_str("unknown").is_err());

        for ec in EdgeCondition::ALL {
            assert_eq!(EdgeCondition::from_str(ec.as_str()).unwrap(), ec);
            assert_eq!(ec.is_rework(), is_rework_condition(ec.as_str()));
        }

        for vs in [
            VersionStatus::PendingApproval,
            VersionStatus::Active,
            VersionStatus::Superseded,
            VersionStatus::Rejected,
            VersionStatus::Expired,
        ] {
            assert_eq!(VersionStatus::from_str(vs.as_str()).unwrap(), vs);
        }

        for (rs, active, fin) in [
            (RunStatus::Running, true, false),
            (RunStatus::WaitingHuman, true, false),
            (RunStatus::Completed, false, true),
            (RunStatus::Failed, false, true),
            (RunStatus::Cancelled, false, true),
        ] {
            assert_eq!(rs.is_active(), active);
            assert_eq!(rs.is_final(), fin);
            assert_eq!(RunStatus::from_str(rs.as_str()).unwrap(), rs);
        }

        for (ns, active, fin) in [
            (NodeExecStatus::Queued, true, false),
            (NodeExecStatus::Running, true, false),
            (NodeExecStatus::WaitingHuman, true, false),
            (NodeExecStatus::Succeeded, false, true),
            (NodeExecStatus::Failed, false, true),
            (NodeExecStatus::Cancelled, false, true),
        ] {
            assert_eq!(ns.is_active(), active);
            assert_eq!(ns.is_final(), fin);
            assert_eq!(NodeExecStatus::from_str(ns.as_str()).unwrap(), ns);
        }
    }

    #[test]
    fn plan_json_schema_is_valid_draft_2020_12() {
        let schema = plan_json_schema();
        assert!(jsonschema::draft202012::new(&schema).is_ok());
    }

    #[test]
    fn plan_node_and_definition_reject_unknown_fields() {
        let bad_node = json!({
            "key": "dev",
            "type": "agent",
            "title": "Dev",
            "role": "engineer",
            "extra_bogus": true
        });
        assert!(
            serde_json::from_value::<PlanNode>(bad_node).is_err(),
            "PlanNode must reject unknown fields"
        );

        let bad_plan = json!({
            "start": "dev",
            "nodes": [{"key": "dev", "type": "agent", "title": "Dev", "role": "engineer"}],
            "edges": [],
            "unexpected_top": 123
        });
        assert!(
            serde_json::from_value::<PlanDefinition>(bad_plan).is_err(),
            "PlanDefinition must reject unknown top-level fields"
        );
    }
}
