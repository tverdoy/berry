//! Модели БД (`sqlx::FromRow`) и ответные DTO слоя Engineering Ops / COO (`berry-coo`),
//! точно соответствующие схеме `sql_migrations/0001_initial_schema.sql`.

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::contracts::{
    AnalysisStatus, AnalysisTrigger, Consistency, FindingKind, FindingSeverity, FindingStatus,
    ImpStatus, ObservationKind, SubjectType,
};

pub(crate) const COO_OBSERVATION_COLUMNS: &str = "id, workspace_id, project_id, event_seq, \
    event_txid, occurred_at, kind, task_id, run_id, role_key, node_key, node_type, model_id, \
    outcome, error_code, wait_kind, active_duration_ms, wall_duration_ms, cost_usd, tokens";

pub(crate) const COO_ANALYSIS_COLUMNS: &str = "id, workspace_id, project_id, window_start, \
    window_end, status, findings_count, consistency, base_seq, trigger, started_at, finished_at, \
    session_id, turn_id, error_code";

pub(crate) const COO_FINDING_COLUMNS: &str = "id, workspace_id, project_id, analysis_id, kind, \
    severity, status, subject_type, subject_id, task_id, run_id, metric_key, dimension, \
    observed_value, baseline_value, threshold, evidence, tentative, detected_at";

pub(crate) const IMPROVEMENT_COLUMNS: &str = "id, workspace_id, project_id, title, summary, \
    problem, category, proposed_change, dedup_key, cooldown_until, metric_snapshot_before, \
    metric_snapshot_after, impact_status, impact_checked_at, status, severity, finding_ids, \
    evidence, task_id, result_task_id, created_by_session_id, created_by_user_id, decided_by, \
    decided_at, decision_comment, created_at, updated_at";

/// Компактный факт телеметрии из журнала событий для точных `p50`/`p90` (`coo_observations`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct CooObservation {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub event_seq: i64,
    pub event_txid: i64,
    pub occurred_at: DateTime<Utc>,
    #[sqlx(try_from = "String")]
    pub kind: ObservationKind,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub role_key: Option<String>,
    pub node_key: Option<String>,
    pub node_type: Option<String>,
    pub model_id: Option<String>,
    pub outcome: Option<String>,
    pub error_code: Option<String>,
    pub wait_kind: Option<String>,
    pub active_duration_ms: Option<i64>,
    pub wall_duration_ms: Option<i64>,
    pub cost_usd: Option<f64>,
    pub tokens: Option<i32>,
}

/// Запись запуска ретроспективного анализа проекта (`coo_analyses`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct CooAnalysis {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub window_start: DateTime<Utc>,
    pub window_end: DateTime<Utc>,
    #[sqlx(try_from = "String")]
    pub status: AnalysisStatus,
    pub findings_count: i32,
    pub consistency: Option<String>,
    pub base_seq: Option<i64>,
    #[sqlx(try_from = "String")]
    pub trigger: AnalysisTrigger,
    pub started_at: DateTime<Utc>,
    pub finished_at: Option<DateTime<Utc>>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub error_code: Option<String>,
}

/// Находка правила детекции с частичной уникальностью среди `open` (`coo_findings`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct CooFinding {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub analysis_id: Uuid,
    #[sqlx(try_from = "String")]
    pub kind: FindingKind,
    #[sqlx(try_from = "String")]
    pub severity: FindingSeverity,
    #[sqlx(try_from = "String")]
    pub status: FindingStatus,
    #[sqlx(try_from = "String")]
    pub subject_type: SubjectType,
    pub subject_id: String,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub metric_key: Option<String>,
    pub dimension: Option<String>,
    pub observed_value: Option<f64>,
    pub baseline_value: Option<f64>,
    pub threshold: Option<f64>,
    pub evidence: Value,
    pub tentative: bool,
    pub detected_at: DateTime<Utc>,
}

/// Предложение улучшения (IMP): доказательства, cooldown и замкнутая оценка эффекта (`improvements`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Improvement {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub summary: String,
    pub problem: String,
    pub category: Option<String>,
    pub proposed_change: Option<String>,
    pub dedup_key: Option<String>,
    pub cooldown_until: Option<DateTime<Utc>>,
    pub metric_snapshot_before: Option<Value>,
    pub metric_snapshot_after: Option<Value>,
    pub impact_status: Option<String>,
    pub impact_checked_at: Option<DateTime<Utc>>,
    #[sqlx(try_from = "String")]
    pub status: ImpStatus,
    #[sqlx(try_from = "String")]
    pub severity: FindingSeverity,
    #[sqlx(json)]
    pub finding_ids: Vec<String>,
    pub evidence: Value,
    pub task_id: Option<Uuid>,
    pub result_task_id: Option<Uuid>,
    pub created_by_session_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
    pub decided_by: Option<Uuid>,
    pub decided_at: Option<DateTime<Utc>>,
    pub decision_comment: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

// --- Ответные DTO маршрутов COO и Improvements ---

/// Агрегат метрики по разрезу за окно: точные `count`, `sum_value`, `mean`, `p50` и `p90`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MetricSeries {
    pub metric_key: String,
    pub dimension: String,
    pub count: i64,
    pub sum_value: f64,
    pub mean: Option<f64>,
    pub p50: Option<f64>,
    pub p90: Option<f64>,
    pub histogram: Option<Value>,
}

/// Ответ маршрута метрик проекта за скользящее окно с точной свежестью проекции.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CooMetricsResponse {
    pub project_id: Uuid,
    pub window_start: DateTime<Utc>,
    pub window_end: DateTime<Utc>,
    pub consistency: Consistency,
    pub lag_events: i64,
    pub base_seq: i64,
    pub series: Vec<MetricSeries>,
}

/// Живой сигнал детерминированного монитора здоровья доски (не пишется в `coo_findings`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HealthAlert {
    pub kind: FindingKind,
    pub severity: FindingSeverity,
    pub subject_type: SubjectType,
    pub subject_id: String,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub idle_seconds: f64,
    pub threshold_seconds: f64,
    pub status: String,
    pub last_event_at: Option<DateTime<Utc>>,
}

/// Снимок здоровья доски проекта на текущий момент без запуска LLM и без мутации БД.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BoardHealthReport {
    pub project_id: Uuid,
    pub checked_at: DateTime<Utc>,
    pub total_alerts: usize,
    pub stalled_tasks: Vec<HealthAlert>,
    pub stalled_runs: Vec<HealthAlert>,
    pub stalled_imp_triage: Vec<HealthAlert>,
    pub expired_human_waits: Vec<HealthAlert>,
    pub expired_leases: Vec<HealthAlert>,
}

impl BoardHealthReport {
    /// Собирает отчёт здоровья доски и автоматически подсчитывает `total_alerts`.
    pub fn new(
        project_id: Uuid,
        checked_at: DateTime<Utc>,
        stalled_tasks: Vec<HealthAlert>,
        stalled_runs: Vec<HealthAlert>,
        stalled_imp_triage: Vec<HealthAlert>,
        expired_human_waits: Vec<HealthAlert>,
        expired_leases: Vec<HealthAlert>,
    ) -> Self {
        let total_alerts = stalled_tasks.len()
            + stalled_runs.len()
            + stalled_imp_triage.len()
            + expired_human_waits.len()
            + expired_leases.len();
        Self {
            project_id,
            checked_at,
            total_alerts,
            stalled_tasks,
            stalled_runs,
            stalled_imp_triage,
            expired_human_waits,
            expired_leases,
        }
    }
}

/// Краткое представление находки внутри карточки предложения улучшения.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FindingBrief {
    pub id: Uuid,
    pub analysis_id: Uuid,
    pub kind: FindingKind,
    pub severity: FindingSeverity,
    pub status: FindingStatus,
    pub subject_type: SubjectType,
    pub subject_id: String,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub metric_key: Option<String>,
    pub dimension: Option<String>,
    pub observed_value: Option<f64>,
    pub baseline_value: Option<f64>,
    pub threshold: Option<f64>,
    pub tentative: bool,
    pub detected_at: DateTime<Utc>,
}

impl From<&CooFinding> for FindingBrief {
    fn from(finding: &CooFinding) -> Self {
        Self {
            id: finding.id,
            analysis_id: finding.analysis_id,
            kind: finding.kind,
            severity: finding.severity,
            status: finding.status,
            subject_type: finding.subject_type,
            subject_id: finding.subject_id.clone(),
            task_id: finding.task_id,
            run_id: finding.run_id,
            metric_key: finding.metric_key.clone(),
            dimension: finding.dimension.clone(),
            observed_value: finding.observed_value,
            baseline_value: finding.baseline_value,
            threshold: finding.threshold,
            tentative: finding.tentative,
            detected_at: finding.detected_at,
        }
    }
}

/// Строка списка предложений улучшения с категорией и статусом замкнутого эффекта.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ImprovementSummary {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub summary: String,
    pub category: Option<String>,
    pub status: ImpStatus,
    pub severity: FindingSeverity,
    pub impact_status: Option<String>,
    pub findings_count: usize,
    pub task_id: Option<Uuid>,
    pub result_task_id: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub decided_at: Option<DateTime<Utc>>,
}

impl From<&Improvement> for ImprovementSummary {
    fn from(imp: &Improvement) -> Self {
        Self {
            id: imp.id,
            workspace_id: imp.workspace_id,
            project_id: imp.project_id,
            title: imp.title.clone(),
            summary: imp.summary.clone(),
            category: imp.category.clone(),
            status: imp.status,
            severity: imp.severity,
            impact_status: imp.impact_status.clone(),
            findings_count: imp.finding_ids.len(),
            task_id: imp.task_id,
            result_task_id: imp.result_task_id,
            created_at: imp.created_at,
            decided_at: imp.decided_at,
        }
    }
}

/// Полная карточка предложения улучшения с текстами, доказательствами, снимками и находками.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ImprovementCard {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub summary: String,
    pub problem: String,
    pub category: Option<String>,
    pub proposed_change: Option<String>,
    pub dedup_key: Option<String>,
    pub cooldown_until: Option<DateTime<Utc>>,
    pub metric_snapshot_before: Option<Value>,
    pub metric_snapshot_after: Option<Value>,
    pub impact_status: Option<String>,
    pub impact_checked_at: Option<DateTime<Utc>>,
    pub status: ImpStatus,
    pub severity: FindingSeverity,
    pub finding_ids: Vec<String>,
    pub evidence: Value,
    pub task_id: Option<Uuid>,
    pub result_task_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
    pub decided_by: Option<Uuid>,
    pub decided_at: Option<DateTime<Utc>>,
    pub decision_comment: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub findings: Vec<FindingBrief>,
}

impl ImprovementCard {
    /// Собирает полную карточку предложения из модели `Improvement` и связанных находок.
    pub fn from_parts(imp: &Improvement, findings: &[CooFinding]) -> Self {
        Self {
            id: imp.id,
            workspace_id: imp.workspace_id,
            project_id: imp.project_id,
            title: imp.title.clone(),
            summary: imp.summary.clone(),
            problem: imp.problem.clone(),
            category: imp.category.clone(),
            proposed_change: imp.proposed_change.clone(),
            dedup_key: imp.dedup_key.clone(),
            cooldown_until: imp.cooldown_until,
            metric_snapshot_before: imp.metric_snapshot_before.clone(),
            metric_snapshot_after: imp.metric_snapshot_after.clone(),
            impact_status: imp.impact_status.clone(),
            impact_checked_at: imp.impact_checked_at,
            status: imp.status,
            severity: imp.severity,
            finding_ids: imp.finding_ids.clone(),
            evidence: imp.evidence.clone(),
            task_id: imp.task_id,
            result_task_id: imp.result_task_id,
            created_by_user_id: imp.created_by_user_id,
            decided_by: imp.decided_by,
            decided_at: imp.decided_at,
            decision_comment: imp.decision_comment.clone(),
            created_at: imp.created_at,
            updated_at: imp.updated_at,
            findings: findings.iter().map(FindingBrief::from).collect(),
        }
    }
}

/// Итоговая сводка запуска анализа Engineering Ops для ответа API.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CooAnalysisSummary {
    pub project_id: Uuid,
    pub analysis_id: Uuid,
    pub status: AnalysisStatus,
    pub window_start: DateTime<Utc>,
    pub window_end: DateTime<Utc>,
    pub findings_count: i32,
    pub consistency: Option<String>,
    pub base_seq: Option<i64>,
    pub created: bool,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub blocked_by_lag: bool,
}
