//! Модели очереди фоновых задач `jobs` и координированного планировщика `periodic_schedules`.

use std::fmt;
use std::str::FromStr;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

use berry_core::{AppError, Settings};

/// Очередь общих и периодических фоновых задач.
pub const DEFAULT_QUEUE: &str = "default";
/// Очередь ходов агентного рантайма с отдельной квотой конкурентности.
pub const AGENT_QUEUE: &str = "agent";
/// Очередь DAG-движка workflow с отдельной квотой конкурентности.
pub const WORKFLOW_QUEUE: &str = "workflow";

/// Тип пустой диагностической задачи.
pub const NOOP_JOB: &str = "noop";
/// Тип периодической задачи очистки завершённых `jobs`.
pub const JOBS_CLEANUP_JOB: &str = "jobs.cleanup";
/// Тип периодической задачи очистки попыток входа.
pub const CLEANUP_ATTEMPTS_JOB: &str = "identity.cleanup_attempts";
/// Тип периодической задачи синхронизации статусов PR/CI.
pub const GIT_SYNC_PR_JOB: &str = "git.sync_pr_status";
/// Тип периодической задачи проверки отставания миграций и метрик БД.
pub const MIGRATION_CHECK_JOB: &str = "worker.migration_check";

/// Максимальный размер батча удаления завершённых `jobs` за одну транзакцию.
pub const JOBS_CLEANUP_BATCH_SIZE: i64 = 500;
/// Максимальное число подряд идущих сбоев БД при heartbeat до отмены задачи.
pub const HEARTBEAT_MAX_CONSECUTIVE_FAILURES: u32 = 3;
/// Лимит задач за один проход перевода просроченных poison-pill задач в `dead_letter`.
pub const DEAD_LETTER_SWEEP_LIMIT: i64 = 50;

/// Статус фоновой задачи в таблице `jobs`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobStatus {
    Queued,
    Running,
    Done,
    Failed,
    DeadLetter,
}

impl JobStatus {
    /// Возвращает строковое представление статуса в PostgreSQL.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Running => "running",
            Self::Done => "done",
            Self::Failed => "failed",
            Self::DeadLetter => "dead_letter",
        }
    }

    /// Возвращает `true`, если статус терминальный (`done`, `failed`, `dead_letter`).
    pub const fn is_terminal(self) -> bool {
        matches!(self, Self::Done | Self::Failed | Self::DeadLetter)
    }
}

impl fmt::Display for JobStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for JobStatus {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "queued" => Ok(Self::Queued),
            "running" => Ok(Self::Running),
            "done" => Ok(Self::Done),
            "failed" => Ok(Self::Failed),
            "dead_letter" => Ok(Self::DeadLetter),
            other => Err(AppError::validation(format!(
                "Некорректный статус фоновой задачи: '{other}'"
            ))),
        }
    }
}

impl TryFrom<String> for JobStatus {
    type Error = AppError;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        Self::from_str(&value)
    }
}

/// Запись фоновой задачи из таблицы `jobs`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct JobRecord {
    pub id: Uuid,
    pub queue: String,
    #[sqlx(rename = "type")]
    #[serde(rename = "type", alias = "job_type")]
    pub job_type: String,
    pub payload: Value,
    #[sqlx(try_from = "String")]
    pub status: JobStatus,
    pub attempts: i32,
    pub max_attempts: i32,
    pub available_at: DateTime<Utc>,
    pub lease_owner: Option<String>,
    pub lease_expires_at: Option<DateTime<Utc>>,
    pub last_error: Option<String>,
    pub correlation_id: Option<String>,
    pub workspace_id: Option<Uuid>,
    pub traceparent: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub finished_at: Option<DateTime<Utc>>,
}

impl JobRecord {
    /// Извлекает идентификатор хода `turn_id` из JSON-нагрузки задачи, если он задан и валиден.
    pub fn payload_turn_id(&self) -> Option<Uuid> {
        let raw = self.payload.get("turn_id")?;
        let text = raw.as_str()?;
        Uuid::parse_str(text.trim()).ok()
    }

    /// Возвращает `true`, если задача ещё может быть повторно выполнена.
    pub const fn can_retry(&self) -> bool {
        self.attempts < self.max_attempts
    }
}

/// Входные параметры постановки фоновой задачи в очередь `jobs`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EnqueueInput {
    pub queue: String,
    pub job_type: String,
    pub payload: Value,
    pub max_attempts: i32,
    pub available_at: Option<DateTime<Utc>>,
    pub correlation_id: Option<String>,
    pub workspace_id: Option<Uuid>,
    pub traceparent: Option<String>,
}

impl EnqueueInput {
    /// Создаёт параметры постановки задачи в очередь `default` с `max_attempts = 3`.
    pub fn new(job_type: impl Into<String>) -> Self {
        Self {
            queue: DEFAULT_QUEUE.to_string(),
            job_type: job_type.into(),
            payload: json!({}),
            max_attempts: 3,
            available_at: None,
            correlation_id: None,
            workspace_id: None,
            traceparent: None,
        }
    }

    /// Задаёт имя очереди.
    pub fn with_queue(mut self, queue: impl Into<String>) -> Self {
        self.queue = queue.into();
        self
    }

    /// Задаёт JSON-нагрузку задачи.
    pub fn with_payload(mut self, payload: Value) -> Self {
        self.payload = payload;
        self
    }

    /// Задаёт максимальное число попыток выполнения.
    pub fn with_max_attempts(mut self, max_attempts: i32) -> Self {
        self.max_attempts = max_attempts;
        self
    }

    /// Задаёт отложенное время доступности задачи.
    pub fn with_available_at(mut self, available_at: DateTime<Utc>) -> Self {
        self.available_at = Some(available_at);
        self
    }

    /// Задаёт `correlation_id` (иначе берётся из текущего `RequestContext`).
    pub fn with_correlation_id(mut self, correlation_id: impl Into<String>) -> Self {
        self.correlation_id = Some(correlation_id.into());
        self
    }

    /// Задаёт `workspace_id` (иначе берётся из текущего `RequestContext`).
    pub fn with_workspace_id(mut self, workspace_id: Uuid) -> Self {
        self.workspace_id = Some(workspace_id);
        self
    }

    /// Задаёт W3C `traceparent` для сквозной трассировки.
    pub fn with_traceparent(mut self, traceparent: impl Into<String>) -> Self {
        self.traceparent = Some(traceparent.into());
        self
    }
}

/// Спецификация периодической задачи для таблицы `periodic_schedules`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PeriodicScheduleSpec {
    pub job_type: String,
    pub queue: String,
    pub interval_seconds: i32,
    pub singleton: bool,
}

impl PeriodicScheduleSpec {
    /// Создаёт спецификацию периодической singleton-задачи в очереди `default`.
    pub fn new(job_type: impl Into<String>, interval_seconds: i32) -> Self {
        Self {
            job_type: job_type.into(),
            queue: DEFAULT_QUEUE.to_string(),
            interval_seconds,
            singleton: true,
        }
    }

    /// Задаёт целевую очередь для периодической задачи.
    pub fn with_queue(mut self, queue: impl Into<String>) -> Self {
        self.queue = queue.into();
        self
    }

    /// Управляет флагом `singleton` (не ставить дубликат при активной задаче).
    pub fn with_singleton(mut self, singleton: bool) -> Self {
        self.singleton = singleton;
        self
    }
}

/// Строка таблицы `periodic_schedules`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct PeriodicScheduleRecord {
    pub job_type: String,
    pub queue: String,
    pub interval_seconds: i32,
    pub next_run_at: DateTime<Utc>,
    pub singleton: bool,
    pub last_job_id: Option<Uuid>,
    pub updated_at: DateTime<Utc>,
}

/// Возвращает стандартный набор периодических задач `berry` с учётом настроек COO.
pub fn default_periodic_schedules(settings: &Settings) -> Vec<PeriodicScheduleSpec> {
    let coo_interval = i32::try_from(settings.coo_analysis_interval_seconds)
        .unwrap_or(900)
        .max(1);
    vec![
        PeriodicScheduleSpec::new("projection.catch_up", 5),
        PeriodicScheduleSpec::new("events.ensure_partitions", 86_400),
        PeriodicScheduleSpec::new("event_log.apply_retention", 3_600),
        PeriodicScheduleSpec::new(CLEANUP_ATTEMPTS_JOB, 3_600),
        PeriodicScheduleSpec::new(JOBS_CLEANUP_JOB, 3_600),
        PeriodicScheduleSpec::new(GIT_SYNC_PR_JOB, 300),
        PeriodicScheduleSpec::new("agent.cleanup_stream", 3_600),
        PeriodicScheduleSpec::new("sandbox.cleanup", 3_600),
        PeriodicScheduleSpec::new("sandbox.daemon_check", 60),
        PeriodicScheduleSpec::new(MIGRATION_CHECK_JOB, 60),
        PeriodicScheduleSpec::new("execution.recover", 30),
        PeriodicScheduleSpec::new("coo.analyze", coo_interval),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_job(payload: Value) -> JobRecord {
        let now = Utc::now();
        JobRecord {
            id: Uuid::new_v4(),
            queue: DEFAULT_QUEUE.to_string(),
            job_type: NOOP_JOB.to_string(),
            payload,
            status: JobStatus::Queued,
            attempts: 0,
            max_attempts: 3,
            available_at: now,
            lease_owner: None,
            lease_expires_at: None,
            last_error: None,
            correlation_id: None,
            workspace_id: None,
            traceparent: None,
            created_at: now,
            updated_at: now,
            finished_at: None,
        }
    }

    #[test]
    fn job_status_roundtrip_and_terminal_flags() {
        let cases = [
            (JobStatus::Queued, "queued", false),
            (JobStatus::Running, "running", false),
            (JobStatus::Done, "done", true),
            (JobStatus::Failed, "failed", true),
            (JobStatus::DeadLetter, "dead_letter", true),
        ];

        for (status, text, terminal) in cases {
            assert_eq!(status.as_str(), text);
            assert_eq!(status.to_string(), text);
            assert_eq!(status.is_terminal(), terminal);
            assert_eq!(JobStatus::from_str(text).unwrap(), status);
            assert_eq!(JobStatus::try_from(text.to_string()).unwrap(), status);

            let serialized = serde_json::to_string(&status).unwrap();
            assert_eq!(serialized, format!("\"{text}\""));
            let deserialized: JobStatus = serde_json::from_str(&serialized).unwrap();
            assert_eq!(deserialized, status);
        }

        assert!(JobStatus::from_str("unknown").is_err());
    }

    #[test]
    fn payload_turn_id_extracts_valid_uuid_only() {
        let tid = Uuid::new_v4();
        let job = sample_job(json!({ "turn_id": tid.to_string() }));
        assert_eq!(job.payload_turn_id(), Some(tid));

        assert_eq!(sample_job(json!({})).payload_turn_id(), None);
        assert_eq!(
            sample_job(json!({ "turn_id": "not-a-uuid" })).payload_turn_id(),
            None
        );
        assert_eq!(
            sample_job(json!({ "turn_id": 123 })).payload_turn_id(),
            None
        );
    }

    #[test]
    fn default_periodic_schedules_respect_coo_setting() {
        let settings = Settings {
            coo_analysis_interval_seconds: 1234,
            ..Settings::default()
        };
        let specs = default_periodic_schedules(&settings);
        assert_eq!(specs.len(), 12);
        let coo = specs.iter().find(|s| s.job_type == "coo.analyze").unwrap();
        assert_eq!(coo.interval_seconds, 1234);
        assert_eq!(coo.queue, DEFAULT_QUEUE);
        assert!(coo.singleton);
    }

    #[test]
    fn enqueue_input_builder_sets_fields() {
        let ws = Uuid::new_v4();
        let when = Utc::now();
        let input = EnqueueInput::new("agent.run_turn")
            .with_queue(AGENT_QUEUE)
            .with_payload(json!({ "turn_id": "abc" }))
            .with_max_attempts(5)
            .with_available_at(when)
            .with_correlation_id("corr-42")
            .with_workspace_id(ws)
            .with_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01");

        assert_eq!(input.queue, AGENT_QUEUE);
        assert_eq!(input.job_type, "agent.run_turn");
        assert_eq!(input.payload, json!({ "turn_id": "abc" }));
        assert_eq!(input.max_attempts, 5);
        assert_eq!(input.available_at, Some(when));
        assert_eq!(input.correlation_id.as_deref(), Some("corr-42"));
        assert_eq!(input.workspace_id, Some(ws));
        assert!(input.traceparent.is_some());
    }
}
