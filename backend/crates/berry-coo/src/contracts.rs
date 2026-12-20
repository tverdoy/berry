//! Контракты слоя Engineering Ops / COO (`berry-coo`): перечисления, константы событий,
//! белый список полей доказательств (`ALLOWED_EVIDENCE_KEYS`) и доменные ошибки `CooError`.
//!
//! Через эти структуры не передаются тексты задач, вопросов, ответов, содержимое планов и секреты:
//! в журнал событий, метрики, спаны и доказательства попадают только идентификаторы, виды,
//! статусы, коды, числа и метки времени.

use std::fmt;
use std::str::FromStr;

use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};

// --- Статусы и решения предложений улучшения (improvements) ---

pub const IMP_PROPOSED: &str = "proposed";
pub const IMP_ACCEPTED: &str = "accepted";
pub const IMP_REJECTED: &str = "rejected";
pub const IMP_CONVERTED: &str = "converted";

/// Все допустимые статусы предложения улучшения (IMP).
pub const IMP_STATUSES: &[&str] = &[IMP_PROPOSED, IMP_ACCEPTED, IMP_REJECTED, IMP_CONVERTED];

/// Открытые статусы IMP (участвуют в частичном уникальном индексе `uq_improvements_open_topic`).
pub const IMP_OPEN_STATUSES: &[&str] = &[IMP_PROPOSED, IMP_ACCEPTED];

/// Допустимые решения человека по предложению улучшения.
pub const DECISIONS: &[&str] = &[IMP_ACCEPTED, IMP_REJECTED];

/// Статус предложения улучшения (`improvements.status`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImpStatus {
    Proposed,
    Accepted,
    Rejected,
    Converted,
}

impl ImpStatus {
    /// Все статусы предложения улучшения в каноническом порядке.
    pub const ALL: [Self; 4] = [
        Self::Proposed,
        Self::Accepted,
        Self::Rejected,
        Self::Converted,
    ];

    /// Строковое представление для PostgreSQL и API.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Proposed => IMP_PROPOSED,
            Self::Accepted => IMP_ACCEPTED,
            Self::Rejected => IMP_REJECTED,
            Self::Converted => IMP_CONVERTED,
        }
    }

    /// Возвращает `true`, если предложение ещё открыто (`proposed` или `accepted`).
    pub const fn is_open(self) -> bool {
        matches!(self, Self::Proposed | Self::Accepted)
    }
}

impl fmt::Display for ImpStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ImpStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            IMP_PROPOSED => Ok(Self::Proposed),
            IMP_ACCEPTED => Ok(Self::Accepted),
            IMP_REJECTED => Ok(Self::Rejected),
            IMP_CONVERTED => Ok(Self::Converted),
            other => Err(AppError::validation(format!(
                "Недопустимый статус предложения улучшения: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for ImpStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

/// Решение человека по предложению улучшения (`accepted` | `rejected`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImpDecision {
    Accepted,
    Rejected,
}

impl ImpDecision {
    /// Каноническое строковое имя решения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Accepted => IMP_ACCEPTED,
            Self::Rejected => IMP_REJECTED,
        }
    }

    /// Преобразует решение в соответствующий статус предложения.
    pub const fn into_status(self) -> ImpStatus {
        match self {
            Self::Accepted => ImpStatus::Accepted,
            Self::Rejected => ImpStatus::Rejected,
        }
    }
}

impl fmt::Display for ImpDecision {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ImpDecision {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            IMP_ACCEPTED => Ok(Self::Accepted),
            IMP_REJECTED => Ok(Self::Rejected),
            other => Err(AppError::validation(format!(
                "Решение должно быть одним из: {} (получено: {other})",
                DECISIONS.join(", ")
            ))),
        }
    }
}

// --- Категории предложений улучшения ---

pub const IMP_CATEGORY_PROMPT: &str = "prompt";
pub const IMP_CATEGORY_PLAYBOOK: &str = "playbook";
pub const IMP_CATEGORY_MODEL: &str = "model";
pub const IMP_CATEGORY_ENVIRONMENT: &str = "environment";
pub const IMP_CATEGORY_POLICY: &str = "policy";
pub const IMP_CATEGORY_PROCESS: &str = "process";

/// Все допустимые категории предложений улучшения.
pub const IMP_CATEGORIES: &[&str] = &[
    IMP_CATEGORY_PROMPT,
    IMP_CATEGORY_PLAYBOOK,
    IMP_CATEGORY_MODEL,
    IMP_CATEGORY_ENVIRONMENT,
    IMP_CATEGORY_POLICY,
    IMP_CATEGORY_PROCESS,
];

/// Категория предложения улучшения (`improvements.category`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImpCategory {
    Prompt,
    Playbook,
    Model,
    Environment,
    Policy,
    Process,
}

impl ImpCategory {
    /// Все категории предложений улучшения.
    pub const ALL: [Self; 6] = [
        Self::Prompt,
        Self::Playbook,
        Self::Model,
        Self::Environment,
        Self::Policy,
        Self::Process,
    ];

    /// Каноническое строковое имя категории.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Prompt => IMP_CATEGORY_PROMPT,
            Self::Playbook => IMP_CATEGORY_PLAYBOOK,
            Self::Model => IMP_CATEGORY_MODEL,
            Self::Environment => IMP_CATEGORY_ENVIRONMENT,
            Self::Policy => IMP_CATEGORY_POLICY,
            Self::Process => IMP_CATEGORY_PROCESS,
        }
    }
}

impl fmt::Display for ImpCategory {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ImpCategory {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            IMP_CATEGORY_PROMPT => Ok(Self::Prompt),
            IMP_CATEGORY_PLAYBOOK => Ok(Self::Playbook),
            IMP_CATEGORY_MODEL => Ok(Self::Model),
            IMP_CATEGORY_ENVIRONMENT => Ok(Self::Environment),
            IMP_CATEGORY_POLICY => Ok(Self::Policy),
            IMP_CATEGORY_PROCESS => Ok(Self::Process),
            other => Err(CooError::InvalidArguments(format!(
                "Категория должна быть одной из: {} (получено: {other})",
                IMP_CATEGORIES.join(", ")
            ))
            .into()),
        }
    }
}

impl TryFrom<String> for ImpCategory {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Статусы замкнутой проверки эффекта улучшения ---

pub const IMPACT_PENDING: &str = "pending";
pub const IMPACT_IMPROVED: &str = "improved";
pub const IMPACT_NO_CHANGE: &str = "no_change";
pub const IMPACT_REGRESSED: &str = "regressed";
pub const IMPACT_INSUFFICIENT_DATA: &str = "insufficient_data";

/// Все статусы замкнутой оценки эффекта внедрённого улучшения.
pub const IMPACT_STATUSES: &[&str] = &[
    IMPACT_PENDING,
    IMPACT_IMPROVED,
    IMPACT_NO_CHANGE,
    IMPACT_REGRESSED,
    IMPACT_INSUFFICIENT_DATA,
];

/// Статус замкнутой проверки эффекта улучшения (`improvements.impact_status`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImpactStatus {
    Pending,
    Improved,
    NoChange,
    Regressed,
    InsufficientData,
}

impl ImpactStatus {
    /// Все статусы эффекта в каноническом порядке.
    pub const ALL: [Self; 5] = [
        Self::Pending,
        Self::Improved,
        Self::NoChange,
        Self::Regressed,
        Self::InsufficientData,
    ];

    /// Каноническое строковое имя статуса эффекта.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => IMPACT_PENDING,
            Self::Improved => IMPACT_IMPROVED,
            Self::NoChange => IMPACT_NO_CHANGE,
            Self::Regressed => IMPACT_REGRESSED,
            Self::InsufficientData => IMPACT_INSUFFICIENT_DATA,
        }
    }
}

impl fmt::Display for ImpactStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ImpactStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            IMPACT_PENDING => Ok(Self::Pending),
            IMPACT_IMPROVED => Ok(Self::Improved),
            IMPACT_NO_CHANGE => Ok(Self::NoChange),
            IMPACT_REGRESSED => Ok(Self::Regressed),
            IMPACT_INSUFFICIENT_DATA => Ok(Self::InsufficientData),
            other => Err(AppError::validation(format!(
                "Недопустимый статус оценки эффекта: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for ImpactStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Виды наблюдений таблицы фактов `coo_observations` ---

pub const OBS_KIND_NODE: &str = "node";
pub const OBS_KIND_RUN: &str = "run";
pub const OBS_KIND_RUN_CANCELLED: &str = "run_cancelled";
pub const OBS_KIND_HUMAN_WAIT: &str = "human_wait";
pub const OBS_KIND_USAGE: &str = "usage";

/// Все виды наблюдений проекции `coo_metrics`.
pub const OBSERVATION_KINDS: &[&str] = &[
    OBS_KIND_NODE,
    OBS_KIND_RUN,
    OBS_KIND_RUN_CANCELLED,
    OBS_KIND_HUMAN_WAIT,
    OBS_KIND_USAGE,
];

/// Вид наблюдения таблицы фактов (`coo_observations.kind`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ObservationKind {
    Node,
    Run,
    RunCancelled,
    HumanWait,
    Usage,
}

impl ObservationKind {
    /// Все виды наблюдений.
    pub const ALL: [Self; 5] = [
        Self::Node,
        Self::Run,
        Self::RunCancelled,
        Self::HumanWait,
        Self::Usage,
    ];

    /// Каноническое строковое имя вида наблюдения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Node => OBS_KIND_NODE,
            Self::Run => OBS_KIND_RUN,
            Self::RunCancelled => OBS_KIND_RUN_CANCELLED,
            Self::HumanWait => OBS_KIND_HUMAN_WAIT,
            Self::Usage => OBS_KIND_USAGE,
        }
    }
}

impl fmt::Display for ObservationKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ObservationKind {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            OBS_KIND_NODE => Ok(Self::Node),
            OBS_KIND_RUN => Ok(Self::Run),
            OBS_KIND_RUN_CANCELLED => Ok(Self::RunCancelled),
            OBS_KIND_HUMAN_WAIT => Ok(Self::HumanWait),
            OBS_KIND_USAGE => Ok(Self::Usage),
            other => Err(AppError::validation(format!(
                "Недопустимый вид наблюдения COO: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for ObservationKind {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Статусы, виды и серьёзность находок (`coo_findings`) ---

pub const FINDING_OPEN: &str = "open";
pub const FINDING_CONVERTED: &str = "converted";
pub const FINDING_DISMISSED: &str = "dismissed";

/// Все статусы находки COO.
pub const FINDING_STATUSES: &[&str] = &[FINDING_OPEN, FINDING_CONVERTED, FINDING_DISMISSED];

/// Статус находки (`coo_findings.status`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FindingStatus {
    Open,
    Converted,
    Dismissed,
}

impl FindingStatus {
    /// Все статусы находки.
    pub const ALL: [Self; 3] = [Self::Open, Self::Converted, Self::Dismissed];

    /// Каноническое строковое имя статуса находки.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Open => FINDING_OPEN,
            Self::Converted => FINDING_CONVERTED,
            Self::Dismissed => FINDING_DISMISSED,
        }
    }
}

impl fmt::Display for FindingStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for FindingStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            FINDING_OPEN => Ok(Self::Open),
            FINDING_CONVERTED => Ok(Self::Converted),
            FINDING_DISMISSED => Ok(Self::Dismissed),
            other => Err(AppError::validation(format!(
                "Недопустимый статус находки: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for FindingStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

pub const FINDING_KIND_STUCK: &str = "stuck";
pub const FINDING_KIND_CYCLE_TIME_OUTLIER: &str = "cycle_time_outlier";
pub const FINDING_KIND_REWORK_SPIKE: &str = "rework_spike";
pub const FINDING_KIND_HUMAN_WAIT_OVERRUN: &str = "human_wait_overrun";
pub const FINDING_KIND_COST_OVERRUN: &str = "cost_overrun";
pub const FINDING_KIND_FAILURE_CLUSTER: &str = "failure_cluster";
pub const FINDING_KIND_IMP_TRIAGE_STALLED: &str = "imp_triage_stalled";

/// Все виды находок правил детекции COO.
pub const FINDING_KINDS: &[&str] = &[
    FINDING_KIND_STUCK,
    FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_REWORK_SPIKE,
    FINDING_KIND_HUMAN_WAIT_OVERRUN,
    FINDING_KIND_COST_OVERRUN,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_KIND_IMP_TRIAGE_STALLED,
];

/// Вид находки правила детекции (`coo_findings.kind`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FindingKind {
    Stuck,
    CycleTimeOutlier,
    ReworkSpike,
    HumanWaitOverrun,
    CostOverrun,
    FailureCluster,
    ImpTriageStalled,
}

impl FindingKind {
    /// Все виды находок.
    pub const ALL: [Self; 7] = [
        Self::Stuck,
        Self::CycleTimeOutlier,
        Self::ReworkSpike,
        Self::HumanWaitOverrun,
        Self::CostOverrun,
        Self::FailureCluster,
        Self::ImpTriageStalled,
    ];

    /// Каноническое строковое имя вида находки.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Stuck => FINDING_KIND_STUCK,
            Self::CycleTimeOutlier => FINDING_KIND_CYCLE_TIME_OUTLIER,
            Self::ReworkSpike => FINDING_KIND_REWORK_SPIKE,
            Self::HumanWaitOverrun => FINDING_KIND_HUMAN_WAIT_OVERRUN,
            Self::CostOverrun => FINDING_KIND_COST_OVERRUN,
            Self::FailureCluster => FINDING_KIND_FAILURE_CLUSTER,
            Self::ImpTriageStalled => FINDING_KIND_IMP_TRIAGE_STALLED,
        }
    }
}

impl fmt::Display for FindingKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for FindingKind {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            FINDING_KIND_STUCK => Ok(Self::Stuck),
            FINDING_KIND_CYCLE_TIME_OUTLIER => Ok(Self::CycleTimeOutlier),
            FINDING_KIND_REWORK_SPIKE => Ok(Self::ReworkSpike),
            FINDING_KIND_HUMAN_WAIT_OVERRUN => Ok(Self::HumanWaitOverrun),
            FINDING_KIND_COST_OVERRUN => Ok(Self::CostOverrun),
            FINDING_KIND_FAILURE_CLUSTER => Ok(Self::FailureCluster),
            FINDING_KIND_IMP_TRIAGE_STALLED => Ok(Self::ImpTriageStalled),
            other => Err(AppError::validation(format!(
                "Недопустимый вид находки: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for FindingKind {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

pub const SEVERITY_INFO: &str = "info";
pub const SEVERITY_WARNING: &str = "warning";
pub const SEVERITY_CRITICAL: &str = "critical";

/// Все уровни серьёзности находок и предложений улучшения.
pub const SEVERITIES: &[&str] = &[SEVERITY_INFO, SEVERITY_WARNING, SEVERITY_CRITICAL];

/// Уровень серьёзности находки или предложения улучшения (`Info < Warning < Critical`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FindingSeverity {
    Info,
    Warning,
    Critical,
}

impl FindingSeverity {
    /// Все уровни серьёзности от минимального к максимальному.
    pub const ALL: [Self; 3] = [Self::Info, Self::Warning, Self::Critical];

    /// Каноническое строковое имя уровня серьёзности.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Info => SEVERITY_INFO,
            Self::Warning => SEVERITY_WARNING,
            Self::Critical => SEVERITY_CRITICAL,
        }
    }
}

impl fmt::Display for FindingSeverity {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for FindingSeverity {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            SEVERITY_INFO => Ok(Self::Info),
            SEVERITY_WARNING => Ok(Self::Warning),
            SEVERITY_CRITICAL => Ok(Self::Critical),
            other => Err(AppError::validation(format!(
                "Недопустимый уровень серьёзности: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for FindingSeverity {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

// --- Метрики, ожидания человека, субъекты, статусы анализа и согласованность ---

pub const METRIC_CYCLE_TIME: &str = "cycle_time";
pub const METRIC_STEP_CYCLE_TIME: &str = "step_cycle_time";
pub const METRIC_REWORK_RATE: &str = "rework_rate";
pub const METRIC_HUMAN_WAIT: &str = "human_wait";
pub const METRIC_TASK_COST: &str = "task_cost";
pub const METRIC_FAILURE_REASON: &str = "failure_reason";

/// Все 6 ключей метрик Engineering Ops.
pub const METRIC_KEYS: &[&str] = &[
    METRIC_CYCLE_TIME,
    METRIC_STEP_CYCLE_TIME,
    METRIC_REWORK_RATE,
    METRIC_HUMAN_WAIT,
    METRIC_TASK_COST,
    METRIC_FAILURE_REASON,
];

/// Ключ метрики Engineering Ops.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MetricKey {
    CycleTime,
    StepCycleTime,
    ReworkRate,
    HumanWait,
    TaskCost,
    FailureReason,
}

impl MetricKey {
    /// Все 6 ключей метрик в каноническом порядке.
    pub const ALL: [Self; 6] = [
        Self::CycleTime,
        Self::StepCycleTime,
        Self::ReworkRate,
        Self::HumanWait,
        Self::TaskCost,
        Self::FailureReason,
    ];

    /// Каноническое строковое имя ключа метрики.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::CycleTime => METRIC_CYCLE_TIME,
            Self::StepCycleTime => METRIC_STEP_CYCLE_TIME,
            Self::ReworkRate => METRIC_REWORK_RATE,
            Self::HumanWait => METRIC_HUMAN_WAIT,
            Self::TaskCost => METRIC_TASK_COST,
            Self::FailureReason => METRIC_FAILURE_REASON,
        }
    }
}

impl fmt::Display for MetricKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for MetricKey {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            METRIC_CYCLE_TIME => Ok(Self::CycleTime),
            METRIC_STEP_CYCLE_TIME => Ok(Self::StepCycleTime),
            METRIC_REWORK_RATE => Ok(Self::ReworkRate),
            METRIC_HUMAN_WAIT => Ok(Self::HumanWait),
            METRIC_TASK_COST => Ok(Self::TaskCost),
            METRIC_FAILURE_REASON => Ok(Self::FailureReason),
            other => Err(AppError::validation(format!(
                "metric_key должна быть одной из: {} (получено: {other})",
                METRIC_KEYS.join(", ")
            ))),
        }
    }
}

pub const WAIT_KIND_QUESTION: &str = "question";
pub const WAIT_KIND_TASK_ACCEPTANCE: &str = "task_acceptance";
pub const WAIT_KIND_PLAN_CHANGE: &str = "plan_change";

/// Виды ожидания человека (подтверждения `tool_call` сознательно исключены).
pub const WAIT_KINDS: &[&str] = &[
    WAIT_KIND_QUESTION,
    WAIT_KIND_TASK_ACCEPTANCE,
    WAIT_KIND_PLAN_CHANGE,
];

pub const SUBJECT_TASK: &str = "task";
pub const SUBJECT_RUN: &str = "run";
pub const SUBJECT_ATTEMPT: &str = "attempt";
pub const SUBJECT_QUESTION: &str = "question";
pub const SUBJECT_APPROVAL: &str = "approval";
pub const SUBJECT_NODE_TYPE: &str = "node_type";
pub const SUBJECT_ROLE: &str = "role";
pub const SUBJECT_NODE: &str = "node";
pub const SUBJECT_MODEL: &str = "model";
pub const SUBJECT_PROJECT: &str = "project";
pub const SUBJECT_IMP: &str = "imp";

/// Все допустимые типы субъектов находок.
pub const SUBJECT_TYPES: &[&str] = &[
    SUBJECT_TASK,
    SUBJECT_RUN,
    SUBJECT_ATTEMPT,
    SUBJECT_QUESTION,
    SUBJECT_APPROVAL,
    SUBJECT_NODE_TYPE,
    SUBJECT_ROLE,
    SUBJECT_NODE,
    SUBJECT_MODEL,
    SUBJECT_PROJECT,
    SUBJECT_IMP,
];

/// Тип объекта, к которому относится находка или алерт здоровья (`coo_findings.subject_type`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SubjectType {
    Task,
    Run,
    Attempt,
    Question,
    Approval,
    NodeType,
    Role,
    Node,
    Model,
    Project,
    Imp,
}

impl SubjectType {
    /// Каноническое строковое имя типа субъекта.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Task => SUBJECT_TASK,
            Self::Run => SUBJECT_RUN,
            Self::Attempt => SUBJECT_ATTEMPT,
            Self::Question => SUBJECT_QUESTION,
            Self::Approval => SUBJECT_APPROVAL,
            Self::NodeType => SUBJECT_NODE_TYPE,
            Self::Role => SUBJECT_ROLE,
            Self::Node => SUBJECT_NODE,
            Self::Model => SUBJECT_MODEL,
            Self::Project => SUBJECT_PROJECT,
            Self::Imp => SUBJECT_IMP,
        }
    }
}

impl fmt::Display for SubjectType {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for SubjectType {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            SUBJECT_TASK => Ok(Self::Task),
            SUBJECT_RUN => Ok(Self::Run),
            SUBJECT_ATTEMPT => Ok(Self::Attempt),
            SUBJECT_QUESTION => Ok(Self::Question),
            SUBJECT_APPROVAL => Ok(Self::Approval),
            SUBJECT_NODE_TYPE => Ok(Self::NodeType),
            SUBJECT_ROLE => Ok(Self::Role),
            SUBJECT_NODE => Ok(Self::Node),
            SUBJECT_MODEL => Ok(Self::Model),
            SUBJECT_PROJECT => Ok(Self::Project),
            SUBJECT_IMP => Ok(Self::Imp),
            other => Err(AppError::validation(format!(
                "Недопустимый тип субъекта находки: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for SubjectType {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

pub const ANALYSIS_RUNNING: &str = "running";
pub const ANALYSIS_SUCCEEDED: &str = "succeeded";
pub const ANALYSIS_FAILED: &str = "failed";

/// Все допустимые статусы запуска анализа COO.
pub const ANALYSIS_STATUSES: &[&str] = &[ANALYSIS_RUNNING, ANALYSIS_SUCCEEDED, ANALYSIS_FAILED];

/// Статус анализа проекта (`coo_analyses.status`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AnalysisStatus {
    Running,
    Succeeded,
    Failed,
}

impl AnalysisStatus {
    /// Все статусы анализа.
    pub const ALL: [Self; 3] = [Self::Running, Self::Succeeded, Self::Failed];

    /// Каноническое строковое имя статуса анализа.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Running => ANALYSIS_RUNNING,
            Self::Succeeded => ANALYSIS_SUCCEEDED,
            Self::Failed => ANALYSIS_FAILED,
        }
    }
}

impl fmt::Display for AnalysisStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for AnalysisStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            ANALYSIS_RUNNING => Ok(Self::Running),
            ANALYSIS_SUCCEEDED => Ok(Self::Succeeded),
            ANALYSIS_FAILED => Ok(Self::Failed),
            other => Err(AppError::validation(format!(
                "Недопустимый статус анализа COO: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for AnalysisStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

pub const TRIGGER_PERIODIC: &str = "periodic";
pub const TRIGGER_MANUAL: &str = "manual";

/// Все источники запуска анализа проекта.
pub const TRIGGERS: &[&str] = &[TRIGGER_PERIODIC, TRIGGER_MANUAL];

/// Источник запуска анализа проекта (`coo_analyses.trigger`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AnalysisTrigger {
    Periodic,
    Manual,
}

impl AnalysisTrigger {
    /// Каноническое строковое имя источника запуска.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Periodic => TRIGGER_PERIODIC,
            Self::Manual => TRIGGER_MANUAL,
        }
    }
}

impl fmt::Display for AnalysisTrigger {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for AnalysisTrigger {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            TRIGGER_PERIODIC => Ok(Self::Periodic),
            TRIGGER_MANUAL => Ok(Self::Manual),
            other => Err(AppError::validation(format!(
                "Недопустимый источник запуска анализа COO: {other}"
            ))),
        }
    }
}

impl TryFrom<String> for AnalysisTrigger {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self> {
        Self::from_str(&value)
    }
}

pub const CONSISTENCY_CURRENT: &str = "current";
pub const CONSISTENCY_EVENTUAL: &str = "eventual";
pub const CONSISTENCIES: &[&str] = &[CONSISTENCY_CURRENT, CONSISTENCY_EVENTUAL];
pub const REASON_PROJECTION_LAGGED: &str = "projection_lagged";

/// Режим согласованности чтения проекции метрик (`current` | `eventual`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Consistency {
    Current,
    Eventual,
}

impl Consistency {
    /// Каноническое строковое представление режима согласованности.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Current => CONSISTENCY_CURRENT,
            Self::Eventual => CONSISTENCY_EVENTUAL,
        }
    }
}

impl fmt::Display for Consistency {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Consistency {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            CONSISTENCY_CURRENT => Ok(Self::Current),
            CONSISTENCY_EVENTUAL => Ok(Self::Eventual),
            other => Err(AppError::validation(format!(
                "Недопустимый режим согласованности: {other}"
            ))),
        }
    }
}

// --- Типы событий COO и исходные события проекции `coo_metrics` ---

pub const EVENT_COO_ANALYSIS_STARTED: &str = "coo.analysis_started";
pub const EVENT_COO_ANALYSIS_FINISHED: &str = "coo.analysis_finished";
pub const EVENT_COO_FINDING_DETECTED: &str = "coo.finding_detected";
pub const EVENT_IMP_CREATED: &str = "imp.created";
pub const EVENT_IMP_DECIDED: &str = "imp.decided";
pub const EVENT_IMP_CONVERTED: &str = "imp.converted";

pub const EVENT_WORKFLOW_NODE_FINISHED: &str = "workflow.node_finished";
pub const EVENT_WORKFLOW_ATTEMPT_FINISHED: &str = "workflow.attempt_finished";
pub const EVENT_WORKFLOW_RUN_FINISHED: &str = "workflow.run_finished";
pub const EVENT_WORKFLOW_RUN_CANCELLED: &str = "workflow.run_cancelled";
pub const EVENT_TASK_STEP_FINISHED: &str = "task.step_finished";
pub const EVENT_QUESTION_ASKED: &str = "question.asked";
pub const EVENT_QUESTION_ANSWERED: &str = "question.answered";
pub const EVENT_QUESTION_EXPIRED: &str = "question.expired";
pub const EVENT_APPROVAL_REQUESTED: &str = "approval.requested";
pub const EVENT_APPROVAL_APPROVED: &str = "approval.approved";
pub const EVENT_APPROVAL_DENIED: &str = "approval.denied";
pub const EVENT_APPROVAL_EXPIRED: &str = "approval.expired";
pub const EVENT_AGENT_USAGE_RECORDED: &str = "agent.usage_recorded";

/// Точный перечень 11 типов событий, поглощаемых проекцией `coo_metrics`.
pub const SOURCE_EVENT_TYPES: &[&str] = &[
    EVENT_WORKFLOW_NODE_FINISHED,
    EVENT_WORKFLOW_ATTEMPT_FINISHED,
    EVENT_WORKFLOW_RUN_FINISHED,
    EVENT_WORKFLOW_RUN_CANCELLED,
    EVENT_TASK_STEP_FINISHED,
    EVENT_QUESTION_ANSWERED,
    EVENT_QUESTION_EXPIRED,
    EVENT_APPROVAL_APPROVED,
    EVENT_APPROVAL_DENIED,
    EVENT_APPROVAL_EXPIRED,
    EVENT_AGENT_USAGE_RECORDED,
];

/// Проверяет, входит ли тип события в источники проекции `coo_metrics`.
pub fn is_source_event_type(event_type: &str) -> bool {
    SOURCE_EVENT_TYPES.contains(&event_type)
}

// --- Белые списки полей доказательств (только числа, ID, коды и метки времени) ---

/// Белый список допустимых ключей доказательств находки (`coo_findings.evidence`).
/// Произвольные тексты задач, промпты, комментарии и секреты строго запрещены.
pub const ALLOWED_EVIDENCE_KEYS: &[&str] = &[
    "attempt_id",
    "base_seq",
    "baseline_samples",
    "consistency",
    "dimension",
    "error_code",
    "expires_at",
    "failures",
    "idle_seconds",
    "lag_events",
    "last_event_at",
    "lease_expires_at",
    "limit_seconds",
    "median",
    "metric_key",
    "observed_value",
    "overdue_seconds",
    "rule",
    "samples",
    "share",
    "status",
    "subject_id",
    "task_id",
    "threshold",
    "total_failures",
    "window_end",
    "window_start",
];

/// Ключи доказательств находки, для которых допустимы строковые коды и идентификаторы.
pub const ALLOWED_CODE_KEYS: &[&str] = &[
    "attempt_id",
    "consistency",
    "dimension",
    "error_code",
    "metric_key",
    "rule",
    "status",
    "subject_id",
    "task_id",
];

/// Ключи доказательств находки, для которых допустимы ISO-8601 метки времени.
pub const ALLOWED_TIME_KEYS: &[&str] = &[
    "expires_at",
    "last_event_at",
    "lease_expires_at",
    "window_end",
    "window_start",
];

/// Белый список всех ключей, допустимых на любом уровне `improvements.evidence`.
pub const IMP_ALLOWED_EVIDENCE_KEYS: &[&str] = &[
    "analysis_id",
    "baseline_value",
    "base_seq",
    "consistency",
    "count",
    "dimension",
    "end",
    "finding_id",
    "findings",
    "findings_count",
    "kind",
    "mean",
    "metric_key",
    "metrics",
    "observed_value",
    "p50",
    "p90",
    "run_id",
    "severity",
    "start",
    "subject_id",
    "subject_type",
    "sum_value",
    "task_id",
    "tentative",
    "threshold",
    "window",
];

/// Допустимые ключи верхнего уровня `improvements.evidence`.
pub const EVIDENCE_TOP_KEYS: &[&str] = &[
    "analysis_id",
    "base_seq",
    "consistency",
    "findings",
    "findings_count",
    "metrics",
    "severity",
    "window",
];

/// Допустимые ключи раздела `window` в `improvements.evidence`.
pub const EVIDENCE_WINDOW_KEYS: &[&str] = &["start", "end"];

/// Допустимые ключи элемента раздела `findings` в `improvements.evidence`.
pub const EVIDENCE_FINDING_KEYS: &[&str] = &[
    "baseline_value",
    "dimension",
    "finding_id",
    "kind",
    "metric_key",
    "observed_value",
    "run_id",
    "severity",
    "subject_id",
    "subject_type",
    "task_id",
    "tentative",
    "threshold",
];

/// Допустимые ключи элемента раздела `metrics` в `improvements.evidence`.
pub const EVIDENCE_METRIC_KEYS: &[&str] = &[
    "count",
    "dimension",
    "mean",
    "metric_key",
    "p50",
    "p90",
    "sum_value",
];

// --- Доменные коды ошибок слоя COO ---

pub const ERROR_INVALID_ARGUMENTS: &str = "invalid_arguments";
pub const ERROR_INVALID_FINDINGS: &str = "invalid_findings";
pub const ERROR_TOO_MANY_FINDINGS: &str = "too_many_findings";
pub const ERROR_FINDING_NOT_OPEN: &str = "finding_not_open";
pub const ERROR_IMP_ALREADY_OPEN: &str = "imp_already_open";
pub const ERROR_IMP_COOLDOWN_ACTIVE: &str = "imp_cooldown_active";
pub const ERROR_PROJECTION_LAGGED: &str = "projection_lagged";
pub const ERROR_INVALID_EVIDENCE: &str = "invalid_evidence";
pub const ERROR_IMP_NOT_ACCEPTED: &str = "imp_not_accepted";
pub const ERROR_IMP_ALREADY_CONVERTED: &str = "imp_already_converted";
pub const ERROR_IMP_ALREADY_DECIDED: &str = "imp_already_decided";

/// Все канонические доменные коды ошибок COO.
pub const COO_ERROR_CODES: &[&str] = &[
    ERROR_INVALID_FINDINGS,
    ERROR_TOO_MANY_FINDINGS,
    ERROR_FINDING_NOT_OPEN,
    ERROR_IMP_ALREADY_OPEN,
    ERROR_IMP_COOLDOWN_ACTIVE,
    ERROR_PROJECTION_LAGGED,
    ERROR_INVALID_EVIDENCE,
    ERROR_IMP_NOT_ACCEPTED,
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
];

/// Доменная ошибка слоя Engineering Ops / COO с точным кодом и HTTP-статусом (400/409).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CooError {
    /// Некорректные аргументы вызова или запроса (HTTP 400 `invalid_arguments`).
    InvalidArguments(String),
    /// Некорректные, чужие или отсутствующие находки (HTTP 400 `invalid_findings`).
    InvalidFindings(String),
    /// Превышен лимит находок на одно предложение (HTTP 400 `too_many_findings`).
    TooManyFindings(String),
    /// Недопустимые поля или типы в доказательствах (HTTP 400 `invalid_evidence`).
    InvalidEvidence(String),
    /// Находка уже закрыта и не находится в статусе `open` (HTTP 409 `finding_not_open`).
    FindingNotOpen(String),
    /// По этой теме уже существует открытое предложение (HTTP 409 `imp_already_open`).
    ImpAlreadyOpen(String),
    /// Повтор отклонённого предложения в период cooldown (HTTP 409 `imp_cooldown_active`).
    ImpCooldownActive(String),
    /// Проекция метрик отстаёт сильнее порога (HTTP 409 `projection_lagged`).
    ProjectionLagged(String),
    /// Конвертация возможна только для принятого предложения (HTTP 409 `imp_not_accepted`).
    ImpNotAccepted(String),
    /// Предложение уже превращено в задачу (HTTP 409 `imp_already_converted`).
    ImpAlreadyConverted(String),
    /// Решение по предложению уже принято ранее (HTTP 409 `imp_already_decided`).
    ImpAlreadyDecided(String),
}

impl CooError {
    /// Канонический доменный код ошибки COO.
    pub const fn code(&self) -> &'static str {
        match self {
            Self::InvalidArguments(_) => ERROR_INVALID_ARGUMENTS,
            Self::InvalidFindings(_) => ERROR_INVALID_FINDINGS,
            Self::TooManyFindings(_) => ERROR_TOO_MANY_FINDINGS,
            Self::InvalidEvidence(_) => ERROR_INVALID_EVIDENCE,
            Self::FindingNotOpen(_) => ERROR_FINDING_NOT_OPEN,
            Self::ImpAlreadyOpen(_) => ERROR_IMP_ALREADY_OPEN,
            Self::ImpCooldownActive(_) => ERROR_IMP_COOLDOWN_ACTIVE,
            Self::ProjectionLagged(_) => ERROR_PROJECTION_LAGGED,
            Self::ImpNotAccepted(_) => ERROR_IMP_NOT_ACCEPTED,
            Self::ImpAlreadyConverted(_) => ERROR_IMP_ALREADY_CONVERTED,
            Self::ImpAlreadyDecided(_) => ERROR_IMP_ALREADY_DECIDED,
        }
    }

    /// Человекочитаемое сообщение об ошибке.
    pub fn message(&self) -> &str {
        match self {
            Self::InvalidArguments(m)
            | Self::InvalidFindings(m)
            | Self::TooManyFindings(m)
            | Self::InvalidEvidence(m)
            | Self::FindingNotOpen(m)
            | Self::ImpAlreadyOpen(m)
            | Self::ImpCooldownActive(m)
            | Self::ProjectionLagged(m)
            | Self::ImpNotAccepted(m)
            | Self::ImpAlreadyConverted(m)
            | Self::ImpAlreadyDecided(m) => m,
        }
    }

    /// Возвращает `true`, если ошибка соответствует конфликту состояния (HTTP 409).
    pub const fn is_conflict(&self) -> bool {
        matches!(
            self,
            Self::FindingNotOpen(_)
                | Self::ImpAlreadyOpen(_)
                | Self::ImpCooldownActive(_)
                | Self::ProjectionLagged(_)
                | Self::ImpNotAccepted(_)
                | Self::ImpAlreadyConverted(_)
                | Self::ImpAlreadyDecided(_)
        )
    }

    /// Преобразует доменную ошибку COO в `berry_core::AppError` с точным HTTP-статусом и кодом.
    pub fn into_app_error(self) -> AppError {
        let code = self.code();
        if self.is_conflict() {
            AppError::conflict_code(code, self.message().to_string())
        } else {
            AppError::validation_code(code, self.message().to_string())
        }
    }
}

impl fmt::Display for CooError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code(), self.message())
    }
}

impl std::error::Error for CooError {}

impl From<CooError> for AppError {
    fn from(err: CooError) -> Self {
        err.into_app_error()
    }
}

/// Извлекает доменный код COO из `AppError`, если ошибка относится к слою COO.
pub fn coo_code_of(err: &AppError) -> Option<&str> {
    if COO_ERROR_CODES.contains(&err.code.as_str()) || err.code == ERROR_INVALID_ARGUMENTS {
        Some(err.code.as_str())
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_enums_roundtrip_canonical_strings() {
        for kind in FindingKind::ALL {
            assert_eq!(FindingKind::from_str(kind.as_str()).unwrap(), kind);
            assert!(FINDING_KINDS.contains(&kind.as_str()));
        }
        for sev in FindingSeverity::ALL {
            assert_eq!(FindingSeverity::from_str(sev.as_str()).unwrap(), sev);
        }
        assert!(FindingSeverity::Info < FindingSeverity::Warning);
        assert!(FindingSeverity::Warning < FindingSeverity::Critical);

        for st in FindingStatus::ALL {
            assert_eq!(FindingStatus::from_str(st.as_str()).unwrap(), st);
        }
        for st in ImpStatus::ALL {
            assert_eq!(ImpStatus::from_str(st.as_str()).unwrap(), st);
        }
        assert!(ImpStatus::Proposed.is_open());
        assert!(ImpStatus::Accepted.is_open());
        assert!(!ImpStatus::Rejected.is_open());
        assert!(!ImpStatus::Converted.is_open());

        for cat in ImpCategory::ALL {
            assert_eq!(ImpCategory::from_str(cat.as_str()).unwrap(), cat);
        }
        for imp_st in ImpactStatus::ALL {
            assert_eq!(ImpactStatus::from_str(imp_st.as_str()).unwrap(), imp_st);
        }
        for st in AnalysisStatus::ALL {
            assert_eq!(AnalysisStatus::from_str(st.as_str()).unwrap(), st);
        }
        for obs in ObservationKind::ALL {
            assert_eq!(ObservationKind::from_str(obs.as_str()).unwrap(), obs);
        }
        for metric in MetricKey::ALL {
            assert_eq!(MetricKey::from_str(metric.as_str()).unwrap(), metric);
        }
    }

    #[test]
    fn coo_errors_map_to_exact_status_and_codes() {
        let conflicts = [
            (
                CooError::ProjectionLagged("лаг".into()),
                ERROR_PROJECTION_LAGGED,
            ),
            (
                CooError::ImpCooldownActive("cooldown".into()),
                ERROR_IMP_COOLDOWN_ACTIVE,
            ),
            (
                CooError::FindingNotOpen("не открыта".into()),
                ERROR_FINDING_NOT_OPEN,
            ),
            (
                CooError::ImpAlreadyOpen("открыто".into()),
                ERROR_IMP_ALREADY_OPEN,
            ),
            (
                CooError::ImpNotAccepted("не принято".into()),
                ERROR_IMP_NOT_ACCEPTED,
            ),
            (
                CooError::ImpAlreadyConverted("сконвертировано".into()),
                ERROR_IMP_ALREADY_CONVERTED,
            ),
            (
                CooError::ImpAlreadyDecided("решено".into()),
                ERROR_IMP_ALREADY_DECIDED,
            ),
        ];
        for (err, expected_code) in conflicts {
            let app_err: AppError = err.into();
            assert_eq!(app_err.status.as_u16(), 409);
            assert_eq!(app_err.code, expected_code);
            assert_eq!(coo_code_of(&app_err), Some(expected_code));
        }

        let validations = [
            (
                CooError::InvalidFindings("нет".into()),
                ERROR_INVALID_FINDINGS,
            ),
            (
                CooError::TooManyFindings("много".into()),
                ERROR_TOO_MANY_FINDINGS,
            ),
            (
                CooError::InvalidEvidence("текст".into()),
                ERROR_INVALID_EVIDENCE,
            ),
            (
                CooError::InvalidArguments("арг".into()),
                ERROR_INVALID_ARGUMENTS,
            ),
        ];
        for (err, expected_code) in validations {
            let app_err: AppError = err.into();
            assert_eq!(app_err.status.as_u16(), 400);
            assert_eq!(app_err.code, expected_code);
            assert_eq!(coo_code_of(&app_err), Some(expected_code));
        }
    }

    #[test]
    fn allowed_evidence_subsets_are_contained_in_allowlist() {
        for key in ALLOWED_CODE_KEYS {
            assert!(
                ALLOWED_EVIDENCE_KEYS.contains(key),
                "code key {key} missing from ALLOWED_EVIDENCE_KEYS"
            );
        }
        for key in ALLOWED_TIME_KEYS {
            assert!(
                ALLOWED_EVIDENCE_KEYS.contains(key),
                "time key {key} missing from ALLOWED_EVIDENCE_KEYS"
            );
        }
        assert_eq!(SOURCE_EVENT_TYPES.len(), 11);
    }
}
