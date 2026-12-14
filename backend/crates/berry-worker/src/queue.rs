//! Надёжный рантайм фоновых воркеров поверх PostgreSQL (3-фазное исполнение, fencing, heartbeat).
//!
//! Основные гарантии:
//! - Фаза 1 (`claim`): короткая транзакция с `sweep_dead_letter_jobs` и `SELECT ... FOR UPDATE SKIP LOCKED`
//!   при `attempts < max_attempts`, плюс зеркалирование lease на `agent_turns` при наличии `payload.turn_id`.
//! - Фаза 2 (`_invoke_handler_isolated`): обработчик получает `JobContext` с пулом `Database` (без
//!   открытой транзакции), фоновый heartbeat каждые `worker_heartbeat_seconds` продлевает lease
//!   `jobs` и `agent_turns` и отменяет `CancellationToken` при `rows_affected == 0` или 3 подряд
//!   сбоях БД.
//! - Фаза 3 (`mark_done` / `mark_failed`): fenced-финализация в свежей транзакции строго по
//!   `WHERE id = $1 AND status = 'running' AND lease_owner = $2` с линейным backoff.
//! - Координированный планировщик `periodic_schedules` (`FOR UPDATE SKIP LOCKED` + `singleton`)
//!   и батчевая очистка завершённых `jobs` (`<= 500` строк на транзакцию).
//! - 3 независимых пула очередей (`default`, `workflow`, `agent`) с семафорами конкурентности
//!   и graceful drain в пределах `worker_shutdown_timeout_seconds`.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use async_trait::async_trait;
use chrono::{DateTime, Utc};
use serde_json::json;
use sqlx::{Connection, PgConnection, PgPool};
use tokio::sync::Semaphore;
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;
use tracing::Instrument;
use uuid::Uuid;

use berry_core::{
    Actor, AppError, Database, RequestContext, Result, Settings, current_context, redact_str,
    with_context,
};
use berry_observability::{metrics, record_span, refresh_ops_metrics_from_db};

use crate::models::{
    AGENT_QUEUE, DEAD_LETTER_SWEEP_LIMIT, DEFAULT_QUEUE, EnqueueInput,
    HEARTBEAT_MAX_CONSECUTIVE_FAILURES, JOBS_CLEANUP_BATCH_SIZE, JOBS_CLEANUP_JOB, JobRecord,
    JobStatus, MIGRATION_CHECK_JOB, NOOP_JOB, PeriodicScheduleRecord, PeriodicScheduleSpec,
    WORKFLOW_QUEUE,
};

const JOB_COLUMNS: &str = "id, queue, type, payload, status, attempts, max_attempts, \
    available_at, lease_owner, lease_expires_at, last_error, \
    correlation_id, workspace_id, traceparent, \
    created_at, updated_at, finished_at";

const MAX_LAST_ERROR_BYTES: usize = 16_384;
const COOPERATIVE_CANCEL_GRACE: Duration = Duration::from_millis(50);

/// Генерирует идентификатор процесса воркера из `BERRY_WORKER_ID` либо `{hostname[:64]}-{pid}-{uuid4[:8]}`.
pub fn generate_worker_id(settings: &Settings) -> String {
    if let Some(configured) = settings.worker_id.as_deref() {
        let trimmed = configured.trim();
        if !trimmed.is_empty() {
            return trimmed.chars().take(128).collect();
        }
    }
    make_worker_id(None)
}

/// Строит уникальный идентификатор воркера `{prefix_or_hostname[:64]}-{pid}-{uuid4[:8]}`.
pub fn make_worker_id(prefix: Option<&str>) -> String {
    let raw_host = prefix
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(detect_hostname);
    let host: String = raw_host.chars().take(64).collect();
    let host = if host.is_empty() {
        "worker".to_string()
    } else {
        host
    };
    let pid = std::process::id();
    let short_id = Uuid::new_v4().simple().to_string();
    let suffix = short_id.get(..8).unwrap_or(&short_id);
    format!("{host}-{pid}-{suffix}")
}

fn detect_hostname() -> String {
    if let Ok(raw) = std::fs::read_to_string("/proc/sys/kernel/hostname") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    if let Ok(raw) = std::env::var("HOSTNAME") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    "worker".to_string()
}

/// Вычисляет линейную задержку повторной попытки в секундах: `base * attempts.max(1)`.
pub fn retry_backoff_seconds(base_backoff_seconds: i64, attempts: i32) -> i64 {
    let base = base_backoff_seconds.max(0);
    let factor = i64::from(attempts.max(1));
    base.saturating_mul(factor)
}

/// Контекст выполнения фоновой задачи, передаваемый обработчику `JobHandler`.
#[derive(Clone)]
pub struct JobContext {
    pub db: Database,
    pub settings: Arc<Settings>,
    pub worker_id: String,
    pub cancel: CancellationToken,
    pub job: JobRecord,
}

/// Трейт обработчика фоновой задачи определённого типа.
#[async_trait]
pub trait JobHandler: Send + Sync {
    /// Выполняет фоновую задачу; при ошибке или панике воркер выполнит retry/fail в фазе 3.
    async fn handle(&self, ctx: JobContext) -> Result<()>;
}

/// Трейт хука финализации связанных сущностей при переводе задачи в `dead_letter`.
#[async_trait]
pub trait DeadLetterHook: Send + Sync {
    /// Вызывается внутри savepoint после перевода `job` в статус `dead_letter`.
    async fn on_dead_letter(&self, conn: &mut PgConnection, job: &JobRecord) -> Result<()>;
}

/// Реестр обработчиков задач, dead-letter хуков и спецификаций периодических расписаний.
#[derive(Default, Clone)]
pub struct WorkerRegistry {
    handlers: HashMap<String, Arc<dyn JobHandler>>,
    dead_letter_hooks: HashMap<String, Arc<dyn DeadLetterHook>>,
    periodic_schedules: Vec<PeriodicScheduleSpec>,
}

impl WorkerRegistry {
    /// Создаёт пустой реестр воркера.
    pub fn new() -> Self {
        Self::default()
    }

    /// Регистрирует обработчик для типа задачи `job_type`.
    pub fn register_handler(
        &mut self,
        job_type: impl Into<String>,
        handler: Arc<dyn JobHandler>,
    ) -> &mut Self {
        self.handlers.insert(job_type.into(), handler);
        self
    }

    /// Регистрирует типизированный обработчик, автоматически оборачивая его в `Arc`.
    pub fn register_handler_typed<H: JobHandler + 'static>(
        &mut self,
        job_type: impl Into<String>,
        handler: H,
    ) -> &mut Self {
        self.register_handler(job_type, Arc::new(handler))
    }

    /// Возвращает обработчик по типу задачи, если он зарегистрирован.
    pub fn get_handler(&self, job_type: &str) -> Option<Arc<dyn JobHandler>> {
        self.handlers.get(job_type).cloned()
    }

    /// Проверяет, зарегистрирован ли обработчик для типа задачи `job_type`.
    pub fn has_handler(&self, job_type: &str) -> bool {
        self.handlers.contains_key(job_type)
    }

    /// Возвращает список зарегистрированных типов задач.
    pub fn handler_types(&self) -> Vec<&str> {
        self.handlers.keys().map(String::as_str).collect()
    }

    /// Регистрирует dead-letter хук для типа задачи `job_type`.
    pub fn register_dead_letter_hook(
        &mut self,
        job_type: impl Into<String>,
        hook: Arc<dyn DeadLetterHook>,
    ) -> &mut Self {
        self.dead_letter_hooks.insert(job_type.into(), hook);
        self
    }

    /// Регистрирует типизированный dead-letter хук, оборачивая его в `Arc`.
    pub fn register_dead_letter_hook_typed<H: DeadLetterHook + 'static>(
        &mut self,
        job_type: impl Into<String>,
        hook: H,
    ) -> &mut Self {
        self.register_dead_letter_hook(job_type, Arc::new(hook))
    }

    /// Возвращает dead-letter хук для типа задачи `job_type`, если он зарегистрирован.
    pub fn get_dead_letter_hook(&self, job_type: &str) -> Option<Arc<dyn DeadLetterHook>> {
        self.dead_letter_hooks.get(job_type).cloned()
    }

    /// Регистрирует спецификацию периодической задачи (при совпадении `job_type` заменяет старую).
    pub fn register_periodic(&mut self, spec: PeriodicScheduleSpec) -> &mut Self {
        if let Some(existing) = self
            .periodic_schedules
            .iter_mut()
            .find(|item| item.job_type == spec.job_type)
        {
            *existing = spec;
        } else {
            self.periodic_schedules.push(spec);
        }
        self
    }

    /// Регистрирует набор периодических расписаний.
    pub fn register_periodic_many(
        &mut self,
        specs: impl IntoIterator<Item = PeriodicScheduleSpec>,
    ) -> &mut Self {
        for spec in specs {
            self.register_periodic(spec);
        }
        self
    }

    /// Возвращает зарегистрированные периодические расписания.
    pub fn periodic_schedules(&self) -> &[PeriodicScheduleSpec] {
        &self.periodic_schedules
    }

    /// Регистрирует базовые встроенные обработчики воркера (`noop`, `jobs.cleanup`, `worker.migration_check`).
    pub fn register_builtin_handlers(&mut self) -> &mut Self {
        self.register_handler_typed(NOOP_JOB, NoopHandler)
            .register_handler_typed(JOBS_CLEANUP_JOB, JobsCleanupHandler)
            .register_handler_typed(MIGRATION_CHECK_JOB, MigrationCheckHandler)
    }
}

/// Встроенный обработчик пустой диагностической задачи `noop`.
#[derive(Debug, Default, Clone, Copy)]
pub struct NoopHandler;

#[async_trait]
impl JobHandler for NoopHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        tracing::info!(job_id = %ctx.job.id, "job.noop");
        Ok(())
    }
}

/// Встроенный обработчик периодической батчевой очистки завершённых `jobs`.
#[derive(Debug, Default, Clone, Copy)]
pub struct JobsCleanupHandler;

#[async_trait]
impl JobHandler for JobsCleanupHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let deleted =
            cleanup_old_jobs(ctx.db.pool(), ctx.settings.worker_job_retention_days).await?;
        tracing::info!(deleted, "worker.jobs_cleanup_job");
        Ok(())
    }
}

/// Встроенный обработчик периодической проверки миграций и обновления операционных метрик БД.
#[derive(Debug, Default, Clone, Copy)]
pub struct MigrationCheckHandler;

#[async_trait]
impl JobHandler for MigrationCheckHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        match ctx.db.migration_status().await {
            Ok(status) => {
                metrics().set_gauge("db_migrations_pending", &[], status.pending_count as f64);
            }
            Err(err) => {
                tracing::error!(
                    error = %redact_str(&err.to_string()),
                    "worker.migration_check_failed"
                );
                return Ok(());
            }
        }
        if let Err(err) = refresh_ops_metrics_from_db(ctx.db.pool()).await {
            tracing::warn!(
                error = %redact_str(&err.to_string()),
                "worker.ops_metrics_refresh_failed"
            );
        }
        Ok(())
    }
}

/// Записывает метрики завершения фоновой задачи (`background_jobs_total`, `background_job_duration_seconds`).
pub fn record_background_job(job_type: &str, result: &str, duration_seconds: f64) {
    let reg = metrics();
    reg.inc_counter(
        "background_jobs_total",
        &[("type", job_type), ("result", result)],
    );
    reg.observe_histogram(
        "background_job_duration_seconds",
        &[("type", job_type)],
        duration_seconds.max(0.0),
    );
}

/// Увеличивает счётчик `worker_dead_letter_jobs_total{type=...}`.
pub fn record_dead_letter_job(job_type: &str) {
    metrics().inc_counter("worker_dead_letter_jobs_total", &[("type", job_type)]);
}

/// Записывает задержку захвата задачи воркером в гистограмму `worker_job_pickup_delay_seconds`.
pub fn record_job_pickup_delay(queue: &str, seconds: f64) {
    metrics().observe_histogram(
        "worker_job_pickup_delay_seconds",
        &[("queue", queue)],
        seconds.max(0.0),
    );
}

/// Ставит фоновую задачу в очередь `jobs` на переданном соединении или внутри открытой транзакции.
pub async fn enqueue(conn: &mut PgConnection, input: &EnqueueInput) -> Result<JobRecord> {
    let now = Utc::now();
    let id = Uuid::new_v4();
    let queue = if input.queue.trim().is_empty() {
        DEFAULT_QUEUE
    } else {
        input.queue.trim()
    };
    let payload = if input.payload.is_null() {
        json!({})
    } else {
        input.payload.clone()
    };
    let max_attempts = input.max_attempts.max(1);
    let available_at = input.available_at.unwrap_or(now);

    let ctx = current_context();
    let correlation_id = input
        .correlation_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .or_else(|| ctx.as_ref().map(|c| c.correlation_id.clone()))
        .map(|s| s.chars().take(64).collect::<String>());
    let workspace_id = input
        .workspace_id
        .or_else(|| ctx.as_ref().and_then(|c| c.workspace_id));
    let traceparent = input
        .traceparent
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.chars().take(255).collect::<String>());

    let sql = format!(
        "INSERT INTO jobs (
            id, queue, type, payload, status, attempts, max_attempts,
            available_at, correlation_id, workspace_id, traceparent,
            created_at, updated_at
        )
        VALUES ($1, $2, $3, $4, 'queued', 0, $5, $6, $7, $8, $9, $10, $10)
        RETURNING {JOB_COLUMNS}"
    );

    let job: JobRecord = sqlx::query_as(&sql)
        .bind(id)
        .bind(queue)
        .bind(input.job_type.trim())
        .bind(payload)
        .bind(max_attempts)
        .bind(available_at)
        .bind(correlation_id)
        .bind(workspace_id)
        .bind(traceparent)
        .bind(now)
        .fetch_one(conn)
        .await?;

    tracing::info!(
        job_id = %job.id,
        job_type = %job.job_type,
        queue = %job.queue,
        "job.enqueued"
    );

    Ok(job)
}

/// Ставит фоновую задачу в очередь `jobs` через пул подключений `PgPool`.
pub async fn enqueue_pool(pool: &PgPool, input: &EnqueueInput) -> Result<JobRecord> {
    let mut conn = pool.acquire().await?;
    enqueue(&mut conn, input).await
}

/// Переводит просроченные задачи с `attempts >= max_attempts` в `dead_letter` (лимит `<= 50`)
/// и вызывает зарегистрированный `DeadLetterHook` внутри savepoint.
pub async fn sweep_dead_letter_jobs(
    conn: &mut PgConnection,
    registry: &WorkerRegistry,
    queues: Option<&[&str]>,
    limit: i64,
    now: Option<DateTime<Utc>>,
) -> Result<Vec<JobRecord>> {
    let moment = now.unwrap_or_else(Utc::now);
    let effective_limit = limit.max(1);
    let mut tx = conn.begin().await?;

    let expired_jobs: Vec<JobRecord> = match queues {
        Some(qs) if !qs.is_empty() => {
            let queue_list: Vec<String> = qs.iter().map(|q| (*q).to_string()).collect();
            let sql = format!(
                "SELECT {JOB_COLUMNS}
                 FROM jobs
                 WHERE status = 'running'
                   AND lease_expires_at < $1
                   AND attempts >= max_attempts
                   AND queue = ANY($2)
                 ORDER BY lease_expires_at ASC
                 LIMIT $3
                 FOR UPDATE SKIP LOCKED"
            );
            sqlx::query_as(&sql)
                .bind(moment)
                .bind(&queue_list)
                .bind(effective_limit)
                .fetch_all(&mut *tx)
                .await?
        }
        _ => {
            let sql = format!(
                "SELECT {JOB_COLUMNS}
                 FROM jobs
                 WHERE status = 'running'
                   AND lease_expires_at < $1
                   AND attempts >= max_attempts
                 ORDER BY lease_expires_at ASC
                 LIMIT $2
                 FOR UPDATE SKIP LOCKED"
            );
            sqlx::query_as(&sql)
                .bind(moment)
                .bind(effective_limit)
                .fetch_all(&mut *tx)
                .await?
        }
    };

    let update_sql = format!(
        "UPDATE jobs
         SET status = 'dead_letter',
             finished_at = $2,
             lease_owner = NULL,
             lease_expires_at = NULL,
             last_error = COALESCE(NULLIF(last_error, ''), $3),
             updated_at = $2
         WHERE id = $1
         RETURNING {JOB_COLUMNS}"
    );

    let mut dead_lettered = Vec::with_capacity(expired_jobs.len());
    for job in expired_jobs {
        let updated: JobRecord = sqlx::query_as(&update_sql)
            .bind(job.id)
            .bind(moment)
            .bind("lease_expired_max_attempts_reached")
            .fetch_one(&mut *tx)
            .await?;

        if let Some(hook) = registry.get_dead_letter_hook(&updated.job_type) {
            let mut sp = tx.begin().await?;
            match hook.on_dead_letter(&mut sp, &updated).await {
                Ok(()) => {
                    if let Err(err) = sp.commit().await {
                        tracing::error!(
                            job_id = %updated.id,
                            job_type = %updated.job_type,
                            error = %redact_str(&err.to_string()),
                            "job.dead_letter_hook_commit_failed"
                        );
                    }
                }
                Err(err) => {
                    let _ = sp.rollback().await;
                    tracing::error!(
                        job_id = %updated.id,
                        job_type = %updated.job_type,
                        error = %redact_str(&err.to_string()),
                        "job.dead_letter_hook_failed"
                    );
                }
            }
        }

        record_background_job(&updated.job_type, JobStatus::DeadLetter.as_str(), 0.0);
        record_dead_letter_job(&updated.job_type);
        tracing::error!(
            job_id = %updated.id,
            job_type = %updated.job_type,
            queue = %updated.queue,
            attempts = updated.attempts,
            max_attempts = updated.max_attempts,
            "job.dead_lettered"
        );
        dead_lettered.push(updated);
    }

    tx.commit().await?;
    Ok(dead_lettered)
}

/// Фаза 1: очищает просроченные poison-pill задачи и захватывает следующую доступную задачу
/// через `FOR UPDATE SKIP LOCKED`, зеркалируя lease на `agent_turns` при наличии `turn_id`.
pub async fn claim(
    conn: &mut PgConnection,
    settings: &Settings,
    registry: &WorkerRegistry,
    worker_id: &str,
    queues: &[&str],
) -> Result<Option<JobRecord>> {
    if queues.is_empty() {
        return Ok(None);
    }

    let now = Utc::now();
    let mut tx = conn.begin().await?;
    let _ = sweep_dead_letter_jobs(
        &mut tx,
        registry,
        Some(queues),
        DEAD_LETTER_SWEEP_LIMIT,
        Some(now),
    )
    .await?;

    let queue_list: Vec<String> = queues.iter().map(|q| (*q).to_string()).collect();
    let select_sql = format!(
        "SELECT {JOB_COLUMNS}
         FROM jobs
         WHERE queue = ANY($1)
           AND attempts < max_attempts
           AND (
               (status = 'queued' AND available_at <= $2)
               OR (status = 'running' AND lease_expires_at < $2)
           )
         ORDER BY available_at ASC, created_at ASC
         LIMIT 1
         FOR UPDATE SKIP LOCKED"
    );

    let candidate: Option<JobRecord> = sqlx::query_as(&select_sql)
        .bind(&queue_list)
        .bind(now)
        .fetch_optional(&mut *tx)
        .await?;

    let Some(candidate) = candidate else {
        tx.commit().await?;
        return Ok(None);
    };

    let pickup_delay = duration_secs_non_negative(now - candidate.created_at);
    record_job_pickup_delay(&candidate.queue, pickup_delay);

    let lease_until = now + chrono::Duration::seconds(settings.worker_lease_seconds.max(1));
    let update_sql = format!(
        "UPDATE jobs
         SET status = 'running',
             attempts = attempts + 1,
             lease_owner = $2,
             lease_expires_at = $3,
             updated_at = $4
         WHERE id = $1
         RETURNING {JOB_COLUMNS}"
    );
    let claimed: JobRecord = sqlx::query_as(&update_sql)
        .bind(candidate.id)
        .bind(worker_id)
        .bind(lease_until)
        .bind(now)
        .fetch_one(&mut *tx)
        .await?;

    if let Some(turn_id) = claimed.payload_turn_id() {
        sqlx::query(
            "UPDATE agent_turns
             SET lease_owner = $2,
                 lease_expires_at = $3
             WHERE id = $1",
        )
        .bind(turn_id)
        .bind(worker_id)
        .bind(lease_until)
        .execute(&mut *tx)
        .await?;
    }

    tx.commit().await?;
    Ok(Some(claimed))
}

/// Забирает следующую задачу из пула в короткой автономной транзакции.
pub async fn claim_next(
    pool: &PgPool,
    settings: &Settings,
    registry: &WorkerRegistry,
    worker_id: &str,
    queues: &[&str],
) -> Result<Option<JobRecord>> {
    let mut conn = pool.acquire().await?;
    claim(&mut conn, settings, registry, worker_id, queues).await
}

/// Продлевает lease задачи (и связанного `agent_turn` в статусе `running`).
/// Возвращает `false`, если lease уже потерян или перехвачен другим воркером.
pub async fn heartbeat(
    pool: &PgPool,
    settings: &Settings,
    job_id: Uuid,
    worker_id: &str,
    turn_id: Option<Uuid>,
) -> Result<bool> {
    let now = Utc::now();
    let lease_until = now + chrono::Duration::seconds(settings.worker_lease_seconds.max(1));
    let mut tx = pool.begin().await?;

    let result = sqlx::query(
        "UPDATE jobs
         SET lease_expires_at = $1,
             updated_at = $2
         WHERE id = $3
           AND status = 'running'
           AND lease_owner = $4",
    )
    .bind(lease_until)
    .bind(now)
    .bind(job_id)
    .bind(worker_id)
    .execute(&mut *tx)
    .await?;

    let alive = result.rows_affected() > 0;
    if alive && let Some(tid) = turn_id {
        sqlx::query(
            "UPDATE agent_turns
             SET lease_owner = $1,
                 lease_expires_at = $2
             WHERE id = $3
               AND status = 'running'",
        )
        .bind(worker_id)
        .bind(lease_until)
        .bind(tid)
        .execute(&mut *tx)
        .await?;
    }

    tx.commit().await?;
    Ok(alive)
}

/// Фаза 3: fenced-финализация успешно выполненной задачи.
/// Обновляет строку строго при `status = 'running' AND lease_owner = $2`.
pub async fn mark_done(conn: &mut PgConnection, job_id: Uuid, worker_id: &str) -> Result<bool> {
    let now = Utc::now();
    let result = sqlx::query(
        "UPDATE jobs
         SET status = 'done',
             finished_at = $3,
             lease_owner = NULL,
             lease_expires_at = NULL,
             last_error = NULL,
             updated_at = $3
         WHERE id = $1
           AND status = 'running'
           AND lease_owner = $2",
    )
    .bind(job_id)
    .bind(worker_id)
    .bind(now)
    .execute(conn)
    .await?;

    Ok(result.rows_affected() > 0)
}

/// Фаза 3: fenced-финализация отказавшей задачи.
/// При `retry = true` переводит задачу обратно в `queued` с линейным backoff;
/// при `retry = false` переводит в терминальный статус `failed`.
pub async fn mark_failed(
    conn: &mut PgConnection,
    settings: &Settings,
    job: &JobRecord,
    error: &str,
    retry: bool,
    worker_id: &str,
) -> Result<bool> {
    let now = Utc::now();
    let safe_error = truncate_utf8(&redact_str(error), MAX_LAST_ERROR_BYTES);

    let result = if retry {
        let backoff = retry_backoff_seconds(settings.worker_retry_backoff_seconds, job.attempts);
        let available_at = now + chrono::Duration::seconds(backoff);
        sqlx::query(
            "UPDATE jobs
             SET status = 'queued',
                 available_at = $4,
                 last_error = $3,
                 lease_owner = NULL,
                 lease_expires_at = NULL,
                 updated_at = $5
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2",
        )
        .bind(job.id)
        .bind(worker_id)
        .bind(safe_error)
        .bind(available_at)
        .bind(now)
        .execute(conn)
        .await?
    } else {
        sqlx::query(
            "UPDATE jobs
             SET status = 'failed',
                 finished_at = $4,
                 last_error = $3,
                 lease_owner = NULL,
                 lease_expires_at = NULL,
                 updated_at = $4
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2",
        )
        .bind(job.id)
        .bind(worker_id)
        .bind(safe_error)
        .bind(now)
        .execute(conn)
        .await?
    };

    Ok(result.rows_affected() > 0)
}

/// Фазы 2 и 3: изолированное исполнение захваченной задачи с фоновым heartbeat,
/// отменой по `CancellationToken` при потере lease и fenced-финализацией.
pub async fn execute_claimed_job(
    db: Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    job: JobRecord,
    worker_id: String,
    drain_cancel: CancellationToken,
) {
    if job.status != JobStatus::Running || job.lease_owner.as_deref() != Some(worker_id.as_str()) {
        return;
    }

    let req_ctx = build_job_request_context(&job, &worker_id);
    let span = tracing::info_span!(
        "job",
        job_id = %job.id,
        job_type = %job.job_type,
        job_queue = %job.queue,
        job_attempt = job.attempts,
        worker_id = %worker_id,
    );

    let fut = execute_claimed_job_inner(
        db,
        settings,
        registry,
        job,
        worker_id,
        drain_cancel,
        req_ctx.clone(),
    );
    with_context(req_ctx, fut).instrument(span).await;
}

async fn execute_claimed_job_inner(
    db: Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    job: JobRecord,
    worker_id: String,
    drain_cancel: CancellationToken,
    req_ctx: RequestContext,
) {
    let started = Utc::now();
    let Some(handler) = registry.get_handler(&job.job_type) else {
        let missing_err = format!(
            "Обработчик типа задачи не зарегистрирован: {}",
            job.job_type
        );
        let retry = job.can_retry();
        let result = finalize_failed(&db, &settings, &job, &missing_err, retry, &worker_id).await;
        tracing::error!(
            job_id = %job.id,
            job_type = %job.job_type,
            attempt = job.attempts,
            retry,
            result,
            error = %missing_err,
            "job.handler_not_found"
        );
        finish_job_observability(&job, &worker_id, started, result);
        return;
    };

    let job_cancel = drain_cancel.child_token();
    let hb_stop = CancellationToken::new();
    let lease_lost = Arc::new(AtomicBool::new(false));
    let turn_id = job.payload_turn_id();

    let hb_handle = tokio::spawn(heartbeat_loop(
        db.pool().clone(),
        Arc::clone(&settings),
        job.id,
        worker_id.clone(),
        turn_id,
        hb_stop.clone(),
        job_cancel.clone(),
        Arc::clone(&lease_lost),
    ));

    let ctx = JobContext {
        db: db.clone(),
        settings: Arc::clone(&settings),
        worker_id: worker_id.clone(),
        cancel: job_cancel.clone(),
        job: job.clone(),
    };

    let handler_outcome = invoke_handler_isolated(handler, ctx, req_ctx, job_cancel.clone()).await;

    // Останавливаем heartbeat сразу после завершения обработчика.
    hb_stop.cancel();
    let _ = hb_handle.await;

    let result = if lease_lost.load(Ordering::SeqCst) {
        tracing::warn!(
            job_id = %job.id,
            job_type = %job.job_type,
            worker_id = %worker_id,
            "job.cancelled_on_lease_lost"
        );
        "lease_lost"
    } else {
        match handler_outcome {
            Some(Ok(Ok(()))) => finalize_done(&db, &job, &worker_id).await,
            None => {
                tracing::warn!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    worker_id = %worker_id,
                    "job.cancelled"
                );
                "cancelled"
            }
            Some(Ok(Err(_))) if drain_cancel.is_cancelled() => {
                tracing::warn!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    worker_id = %worker_id,
                    "job.cancelled"
                );
                "cancelled"
            }
            Some(Ok(Err(err))) => {
                let err_text = format_job_error(&err);
                let retry = job.can_retry();
                let res = finalize_failed(&db, &settings, &job, &err_text, retry, &worker_id).await;
                tracing::error!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    attempt = job.attempts,
                    retry,
                    result = res,
                    error = %err_text,
                    "job.failed"
                );
                res
            }
            Some(Err(join_err)) if join_err.is_cancelled() => {
                tracing::warn!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    worker_id = %worker_id,
                    "job.cancelled"
                );
                "cancelled"
            }
            Some(Err(join_err)) => {
                let err_text = format_join_error(&join_err);
                let retry = job.can_retry();
                let res = finalize_failed(&db, &settings, &job, &err_text, retry, &worker_id).await;
                tracing::error!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    attempt = job.attempts,
                    retry,
                    result = res,
                    error = %err_text,
                    "job.panicked"
                );
                res
            }
        }
    };

    finish_job_observability(&job, &worker_id, started, result);
}

/// Фаза 2: запускает обработчик в отдельной tokio-задаче для изоляции паник и быстрой отмены.
async fn invoke_handler_isolated(
    handler: Arc<dyn JobHandler>,
    ctx: JobContext,
    req_ctx: RequestContext,
    job_cancel: CancellationToken,
) -> Option<std::result::Result<Result<()>, tokio::task::JoinError>> {
    let span = tracing::Span::current();
    let mut handle = tokio::spawn(async move {
        with_context(req_ctx, handler.handle(ctx))
            .instrument(span)
            .await
    });

    tokio::select! {
        res = &mut handle => Some(res),
        () = job_cancel.cancelled() => {
            match tokio::time::timeout(COOPERATIVE_CANCEL_GRACE, &mut handle).await {
                Ok(res) => Some(res),
                Err(_) => {
                    handle.abort();
                    let _ = handle.await;
                    None
                }
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn heartbeat_loop(
    pool: PgPool,
    settings: Arc<Settings>,
    job_id: Uuid,
    worker_id: String,
    turn_id: Option<Uuid>,
    hb_stop: CancellationToken,
    job_cancel: CancellationToken,
    lease_lost: Arc<AtomicBool>,
) {
    let interval = Duration::from_secs_f64(settings.worker_heartbeat_seconds.max(0.05));
    let mut consecutive_failures: u32 = 0;

    loop {
        tokio::select! {
            biased;
            () = hb_stop.cancelled() => return,
            () = tokio::time::sleep(interval) => {}
        }

        match heartbeat(&pool, &settings, job_id, &worker_id, turn_id).await {
            Ok(true) => {
                consecutive_failures = 0;
            }
            Ok(false) => {
                tracing::warn!(
                    job_id = %job_id,
                    worker_id = %worker_id,
                    "job.heartbeat_lease_lost"
                );
                lease_lost.store(true, Ordering::SeqCst);
                job_cancel.cancel();
                return;
            }
            Err(err) => {
                consecutive_failures += 1;
                tracing::warn!(
                    job_id = %job_id,
                    worker_id = %worker_id,
                    consecutive_failures,
                    error = %redact_str(&err.to_string()),
                    "job.heartbeat_error"
                );
                if consecutive_failures >= HEARTBEAT_MAX_CONSECUTIVE_FAILURES {
                    lease_lost.store(true, Ordering::SeqCst);
                    job_cancel.cancel();
                    return;
                }
            }
        }
    }
}

async fn finalize_done(db: &Database, job: &JobRecord, worker_id: &str) -> &'static str {
    let mut tx = match db.pool().begin().await {
        Ok(tx) => tx,
        Err(err) => {
            tracing::error!(
                job_id = %job.id,
                job_type = %job.job_type,
                error = %redact_str(&err.to_string()),
                "job.finalize_done_begin_failed"
            );
            return "failure";
        }
    };

    match mark_done(&mut tx, job.id, worker_id).await {
        Ok(true) => {
            if let Err(err) = tx.commit().await {
                tracing::error!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    error = %redact_str(&err.to_string()),
                    "job.finalize_done_commit_failed"
                );
                return "failure";
            }
            "success"
        }
        Ok(false) => {
            let _ = tx.commit().await;
            tracing::warn!(
                job_id = %job.id,
                job_type = %job.job_type,
                worker_id = %worker_id,
                "job.fenced_finalization_skipped"
            );
            "lease_lost"
        }
        Err(err) => {
            tracing::error!(
                job_id = %job.id,
                job_type = %job.job_type,
                error = %redact_str(&err.to_string()),
                "job.finalize_done_failed"
            );
            "failure"
        }
    }
}

async fn finalize_failed(
    db: &Database,
    settings: &Settings,
    job: &JobRecord,
    error_text: &str,
    retry: bool,
    worker_id: &str,
) -> &'static str {
    let mut tx = match db.pool().begin().await {
        Ok(tx) => tx,
        Err(err) => {
            tracing::error!(
                job_id = %job.id,
                job_type = %job.job_type,
                error = %redact_str(&err.to_string()),
                "job.finalize_failed_begin_failed"
            );
            return "failure";
        }
    };

    match mark_failed(&mut tx, settings, job, error_text, retry, worker_id).await {
        Ok(true) => {
            if let Err(err) = tx.commit().await {
                tracing::error!(
                    job_id = %job.id,
                    job_type = %job.job_type,
                    error = %redact_str(&err.to_string()),
                    "job.finalize_failed_commit_failed"
                );
                return "failure";
            }
            if retry { "retry" } else { "failure" }
        }
        Ok(false) => {
            let _ = tx.commit().await;
            tracing::warn!(
                job_id = %job.id,
                job_type = %job.job_type,
                worker_id = %worker_id,
                "job.fenced_finalization_skipped"
            );
            "lease_lost"
        }
        Err(err) => {
            tracing::error!(
                job_id = %job.id,
                job_type = %job.job_type,
                error = %redact_str(&err.to_string()),
                "job.finalize_failed_error"
            );
            "failure"
        }
    }
}

fn finish_job_observability(
    job: &JobRecord,
    worker_id: &str,
    started: DateTime<Utc>,
    result: &str,
) {
    let duration = duration_secs_non_negative(Utc::now() - started);
    record_background_job(&job.job_type, result, duration);
    record_span(
        format!("job {}", job.job_type),
        started,
        result,
        json!({
            "job.id": job.id.to_string(),
            "job.type": job.job_type,
            "job.queue": job.queue,
            "job.attempt": job.attempts,
            "worker.id": worker_id,
        }),
    );
    let duration_ms = (duration * 1000.0 * 100.0).round() / 100.0;
    tracing::info!(
        job_id = %job.id,
        job_type = %job.job_type,
        result,
        duration_ms,
        "job.finished"
    );
}

/// Забирает и выполняет одну задачу из указанных очередей; возвращает `false`, если очередь пуста.
pub async fn process_next(
    db: &Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    worker_id: &str,
    queues: &[&str],
) -> Result<bool> {
    let Some(job) = claim_next(db.pool(), &settings, &registry, worker_id, queues).await? else {
        return Ok(false);
    };
    execute_claimed_job(
        db.clone(),
        settings,
        registry,
        job,
        worker_id.to_string(),
        CancellationToken::new(),
    )
    .await;
    Ok(true)
}

/// Координированное планирование периодических задач через `periodic_schedules`.
///
/// Выполняет идемпотентный upsert спецификаций, захватывает наступившие расписания через
/// `FOR UPDATE SKIP LOCKED`, сдвигает `next_run_at` и соблюдает флаг `singleton`.
pub async fn ensure_periodic_jobs(
    conn: &mut PgConnection,
    schedules: &[PeriodicScheduleSpec],
    now: Option<DateTime<Utc>>,
) -> Result<Vec<JobRecord>> {
    let moment = now.unwrap_or_else(Utc::now);
    let mut tx = conn.begin().await?;

    let mut spec_map: HashMap<&str, &PeriodicScheduleSpec> =
        HashMap::with_capacity(schedules.len());
    for spec in schedules {
        spec_map.insert(spec.job_type.as_str(), spec);
        let queue = if spec.queue.trim().is_empty() {
            DEFAULT_QUEUE
        } else {
            spec.queue.trim()
        };
        let interval = spec.interval_seconds.max(1);
        sqlx::query(
            "INSERT INTO periodic_schedules (
                job_type, queue, interval_seconds, next_run_at, singleton, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $4)
            ON CONFLICT (job_type) DO NOTHING",
        )
        .bind(&spec.job_type)
        .bind(queue)
        .bind(interval)
        .bind(moment)
        .bind(spec.singleton)
        .execute(&mut *tx)
        .await?;
    }

    let due_schedules: Vec<PeriodicScheduleRecord> = sqlx::query_as(
        "SELECT job_type, queue, interval_seconds, next_run_at, singleton, last_job_id, updated_at
         FROM periodic_schedules
         WHERE next_run_at <= $1
         ORDER BY next_run_at ASC
         FOR UPDATE SKIP LOCKED",
    )
    .bind(moment)
    .fetch_all(&mut *tx)
    .await?;

    let mut enqueued = Vec::new();
    for schedule in due_schedules {
        let (interval, queue, singleton) = match spec_map.get(schedule.job_type.as_str()) {
            Some(spec) => (
                spec.interval_seconds.max(1),
                if spec.queue.trim().is_empty() {
                    DEFAULT_QUEUE
                } else {
                    spec.queue.trim()
                },
                spec.singleton,
            ),
            None => (
                schedule.interval_seconds.max(1),
                schedule.queue.as_str(),
                schedule.singleton,
            ),
        };
        let next_run_at = moment + chrono::Duration::seconds(i64::from(interval));

        if singleton {
            let active_id: Option<Uuid> = sqlx::query_scalar(
                "SELECT id
                 FROM jobs
                 WHERE type = $1
                   AND status IN ('queued', 'running')
                 LIMIT 1",
            )
            .bind(&schedule.job_type)
            .fetch_optional(&mut *tx)
            .await?;

            if active_id.is_some() {
                sqlx::query(
                    "UPDATE periodic_schedules
                     SET queue = $2,
                         interval_seconds = $3,
                         singleton = $4,
                         next_run_at = $5,
                         updated_at = $6
                     WHERE job_type = $1",
                )
                .bind(&schedule.job_type)
                .bind(queue)
                .bind(interval)
                .bind(singleton)
                .bind(next_run_at)
                .bind(moment)
                .execute(&mut *tx)
                .await?;
                continue;
            }
        }

        let input = EnqueueInput::new(schedule.job_type.clone())
            .with_queue(queue)
            .with_max_attempts(1)
            .with_available_at(moment);
        let job = enqueue(&mut tx, &input).await?;

        sqlx::query(
            "UPDATE periodic_schedules
             SET queue = $2,
                 interval_seconds = $3,
                 singleton = $4,
                 next_run_at = $5,
                 last_job_id = $6,
                 updated_at = $7
             WHERE job_type = $1",
        )
        .bind(&schedule.job_type)
        .bind(queue)
        .bind(interval)
        .bind(singleton)
        .bind(next_run_at)
        .bind(job.id)
        .bind(moment)
        .execute(&mut *tx)
        .await?;

        enqueued.push(job);
    }

    tx.commit().await?;
    Ok(enqueued)
}

/// Удаляет терминальные `jobs` старше `retention_days` батчами по `<= 500` строк на транзакцию.
pub async fn cleanup_old_jobs(pool: &PgPool, retention_days: i64) -> Result<u64> {
    cleanup_old_jobs_with_options(pool, retention_days, Utc::now(), JOBS_CLEANUP_BATCH_SIZE).await
}

/// Расширенный вариант `cleanup_old_jobs` с явным временем `now` и размером батча (кап `<= 500`).
pub async fn cleanup_old_jobs_with_options(
    pool: &PgPool,
    retention_days: i64,
    now: DateTime<Utc>,
    batch_size: i64,
) -> Result<u64> {
    let cutoff = now - chrono::Duration::days(retention_days.max(0));
    let capped_batch = batch_size.clamp(1, JOBS_CLEANUP_BATCH_SIZE);
    let mut total_deleted: u64 = 0;

    loop {
        let mut tx = pool.begin().await?;
        let res = sqlx::query(
            "DELETE FROM jobs
             WHERE id IN (
                 SELECT id
                 FROM jobs
                 WHERE status IN ('done', 'failed', 'dead_letter')
                   AND finished_at IS NOT NULL
                   AND finished_at < $1
                 ORDER BY finished_at ASC
                 LIMIT $2
             )",
        )
        .bind(cutoff)
        .bind(capped_batch)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;

        let deleted = res.rows_affected();
        total_deleted = total_deleted.saturating_add(deleted);
        if deleted < capped_batch as u64 {
            break;
        }
    }

    if total_deleted > 0 {
        tracing::info!(
            deleted = total_deleted,
            cutoff = %cutoff.to_rfc3339(),
            "jobs.cleanup_finished"
        );
    }

    Ok(total_deleted)
}

/// Запускает 3 независимых цикла очередей (`default`, `workflow`, `agent`) с квотами конкурентности
/// на `tokio::sync::Semaphore`, планировщиком периодических задач и graceful drain по `shutdown_token`.
pub async fn run_worker_pools(
    db: Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    shutdown_token: CancellationToken,
) -> Result<()> {
    let worker_id = generate_worker_id(&settings);
    run_worker_pools_with_id(db, settings, registry, worker_id, shutdown_token).await
}

/// Запускает 3 независимых цикла очередей (`default`, `workflow`, `agent`) с заданным `worker_id`.
pub async fn run_worker_pools_with_id(
    db: Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    worker_id: String,
    shutdown_token: CancellationToken,
) -> Result<()> {
    let default_concurrency = settings.worker_default_concurrency.max(1);
    let workflow_concurrency = settings.worker_workflow_concurrency.max(1);
    let agent_concurrency = settings.agent_max_concurrent_turns.max(1);

    let default_loop = run_queue_loop(QueueLoopParams {
        db: db.clone(),
        settings: Arc::clone(&settings),
        registry: Arc::clone(&registry),
        worker_id: worker_id.clone(),
        queue: DEFAULT_QUEUE,
        label: "default_worker",
        concurrency: default_concurrency,
        run_periodic: true,
        shutdown: shutdown_token.clone(),
    });
    let workflow_loop = run_queue_loop(QueueLoopParams {
        db: db.clone(),
        settings: Arc::clone(&settings),
        registry: Arc::clone(&registry),
        worker_id: worker_id.clone(),
        queue: WORKFLOW_QUEUE,
        label: "workflow_worker",
        concurrency: workflow_concurrency,
        run_periodic: false,
        shutdown: shutdown_token.clone(),
    });
    let agent_loop = run_queue_loop(QueueLoopParams {
        db,
        settings,
        registry,
        worker_id,
        queue: AGENT_QUEUE,
        label: "agent_worker",
        concurrency: agent_concurrency,
        run_periodic: false,
        shutdown: shutdown_token,
    });

    tokio::join!(default_loop, workflow_loop, agent_loop);
    Ok(())
}

struct QueueLoopParams {
    db: Database,
    settings: Arc<Settings>,
    registry: Arc<WorkerRegistry>,
    worker_id: String,
    queue: &'static str,
    label: &'static str,
    concurrency: usize,
    run_periodic: bool,
    shutdown: CancellationToken,
}

async fn run_queue_loop(params: QueueLoopParams) {
    let QueueLoopParams {
        db,
        settings,
        registry,
        worker_id,
        queue,
        label,
        concurrency,
        run_periodic,
        shutdown,
    } = params;

    let semaphore = Arc::new(Semaphore::new(concurrency.max(1)));
    let mut in_flight: JoinSet<()> = JoinSet::new();
    let drain_cancel = CancellationToken::new();
    let poll_interval = Duration::from_secs_f64(settings.worker_poll_interval_seconds.max(0.05));

    tracing::info!(
        label,
        worker_id = %worker_id,
        queue,
        concurrency,
        "worker.started"
    );

    while !shutdown.is_cancelled() {
        reap_finished(&mut in_flight, label);

        if run_periodic && !registry.periodic_schedules().is_empty() {
            match db.pool().acquire().await {
                Ok(mut conn) => {
                    if let Err(err) =
                        ensure_periodic_jobs(&mut conn, registry.periodic_schedules(), None).await
                    {
                        tracing::error!(
                            label,
                            worker_id = %worker_id,
                            error = %redact_str(&err.to_string()),
                            "worker.periodic_jobs_failed"
                        );
                    }
                }
                Err(err) => {
                    tracing::error!(
                        label,
                        worker_id = %worker_id,
                        error = %redact_str(&err.to_string()),
                        "worker.periodic_jobs_acquire_failed"
                    );
                }
            }
        }

        let permit = tokio::select! {
            biased;
            () = shutdown.cancelled() => break,
            acquired = tokio::time::timeout(poll_interval, Arc::clone(&semaphore).acquire_owned()) => {
                match acquired {
                    Ok(Ok(permit)) => permit,
                    Ok(Err(_)) => break,
                    Err(_) => continue,
                }
            }
        };

        let claimed = match claim_next(db.pool(), &settings, &registry, &worker_id, &[queue]).await
        {
            Ok(job) => job,
            Err(err) => {
                tracing::error!(
                    label,
                    worker_id = %worker_id,
                    queue,
                    error = %redact_str(&err.to_string()),
                    "worker.claim_failed"
                );
                None
            }
        };

        let Some(job) = claimed else {
            drop(permit);
            tokio::select! {
                () = shutdown.cancelled() => break,
                () = tokio::time::sleep(poll_interval) => {}
            }
            continue;
        };

        let job_db = db.clone();
        let job_settings = Arc::clone(&settings);
        let job_registry = Arc::clone(&registry);
        let job_worker_id = worker_id.clone();
        let job_drain_cancel = drain_cancel.clone();
        in_flight.spawn(async move {
            let _permit = permit;
            execute_claimed_job(
                job_db,
                job_settings,
                job_registry,
                job,
                job_worker_id,
                job_drain_cancel,
            )
            .await;
        });
    }

    let drain_timeout = Duration::from_secs_f64(settings.worker_shutdown_timeout_seconds.max(0.1));
    drain_in_flight(&mut in_flight, &drain_cancel, drain_timeout, label).await;

    tracing::info!(label, worker_id = %worker_id, queue, "worker.stopped");
}

fn reap_finished(in_flight: &mut JoinSet<()>, label: &str) {
    while let Some(res) = in_flight.try_join_next() {
        if let Err(err) = res
            && !err.is_cancelled()
        {
            tracing::error!(label, error = %redact_str(&err.to_string()), "worker.job_crashed");
        }
    }
}

async fn drain_in_flight(
    in_flight: &mut JoinSet<()>,
    drain_cancel: &CancellationToken,
    timeout: Duration,
    label: &str,
) {
    if in_flight.is_empty() {
        return;
    }

    tracing::info!(
        label,
        pending = in_flight.len(),
        timeout_seconds = timeout.as_secs_f64(),
        "worker.draining"
    );

    let drained = tokio::time::timeout(timeout, async {
        while let Some(res) = in_flight.join_next().await {
            if let Err(err) = res
                && !err.is_cancelled()
            {
                tracing::error!(
                    label,
                    error = %redact_str(&err.to_string()),
                    "worker.job_crashed"
                );
            }
        }
    })
    .await;

    if drained.is_err() {
        tracing::warn!(label, pending = in_flight.len(), "worker.drain_timeout");
        drain_cancel.cancel();
        let _ = tokio::time::timeout(Duration::from_millis(200), async {
            while let Some(res) = in_flight.join_next().await {
                if let Err(err) = res
                    && !err.is_cancelled()
                {
                    tracing::error!(
                        label,
                        error = %redact_str(&err.to_string()),
                        "worker.job_crashed"
                    );
                }
            }
        })
        .await;
        in_flight.abort_all();
        while in_flight.join_next().await.is_some() {}
    }
}

fn build_job_request_context(job: &JobRecord, worker_id: &str) -> RequestContext {
    let correlation_id = job
        .correlation_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| Uuid::new_v4().to_string());
    let trace_id = job.traceparent.as_deref().and_then(extract_trace_id);

    RequestContext {
        correlation_id,
        workspace_id: job.workspace_id,
        actor: Actor::system(worker_id),
        trace_id,
    }
}

fn extract_trace_id(traceparent: &str) -> Option<String> {
    let mut parts = traceparent.trim().split('-');
    let _version = parts.next()?;
    let trace_id = parts.next()?;
    let _parent_id = parts.next()?;
    let _flags = parts.next()?;
    if parts.next().is_some() {
        return None;
    }
    if trace_id.len() == 32 && trace_id.bytes().all(|b| b.is_ascii_hexdigit()) {
        Some(trace_id.to_ascii_lowercase())
    } else {
        None
    }
}

fn duration_secs_non_negative(delta: chrono::Duration) -> f64 {
    delta
        .num_microseconds()
        .map(|us| (us as f64) / 1_000_000.0)
        .unwrap_or(0.0)
        .max(0.0)
}

fn format_job_error(err: &AppError) -> String {
    let raw = format!("{}: {}", err.code, err.message);
    truncate_utf8(&redact_str(&raw), MAX_LAST_ERROR_BYTES)
}

fn format_join_error(err: &tokio::task::JoinError) -> String {
    let prefix = if err.is_panic() {
        "JobPanic"
    } else {
        "JobJoinError"
    };
    let raw = format!("{prefix}: {err}");
    truncate_utf8(&redact_str(&raw), MAX_LAST_ERROR_BYTES)
}

fn truncate_utf8(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    s[..end].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;

    struct CountingHandler {
        calls: Arc<AtomicUsize>,
        seen_worker_id: Arc<tokio::sync::Mutex<Option<String>>>,
    }

    #[async_trait]
    impl JobHandler for CountingHandler {
        async fn handle(&self, ctx: JobContext) -> Result<()> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let mut guard = self.seen_worker_id.lock().await;
            *guard = Some(ctx.worker_id);
            Ok(())
        }
    }

    struct DummyDeadLetterHook;

    #[async_trait]
    impl DeadLetterHook for DummyDeadLetterHook {
        async fn on_dead_letter(&self, _conn: &mut PgConnection, _job: &JobRecord) -> Result<()> {
            Ok(())
        }
    }

    #[test]
    fn generate_worker_id_uses_setting_or_unique_process_id() {
        let custom = Settings {
            worker_id: Some("  custom-worker-42  ".to_string()),
            ..Settings::default()
        };
        assert_eq!(generate_worker_id(&custom), "custom-worker-42");

        let blank = Settings {
            worker_id: Some("   ".to_string()),
            ..Settings::default()
        };
        let first = generate_worker_id(&blank);
        let second = generate_worker_id(&blank);
        assert_ne!(first, second);
        let pid_marker = format!("-{}-", std::process::id());
        assert!(first.contains(&pid_marker), "worker_id={first}");
        let suffix = first.rsplit('-').next().unwrap();
        assert_eq!(suffix.len(), 8);
        assert!(suffix.bytes().all(|b| b.is_ascii_hexdigit()));
    }

    #[test]
    fn make_worker_id_truncates_hostname_to_64_chars() {
        let long_host = "h".repeat(120);
        let id = make_worker_id(Some(&long_host));
        let host_part = id.split('-').next().unwrap();
        assert_eq!(host_part.len(), 64);
    }

    #[test]
    fn retry_backoff_is_linear_and_safe() {
        assert_eq!(retry_backoff_seconds(5, 0), 5);
        assert_eq!(retry_backoff_seconds(5, 1), 5);
        assert_eq!(retry_backoff_seconds(5, 2), 10);
        assert_eq!(retry_backoff_seconds(5, 3), 15);
        assert_eq!(retry_backoff_seconds(-10, 4), 0);
        assert_eq!(retry_backoff_seconds(i64::MAX, 2), i64::MAX);
    }

    #[tokio::test]
    async fn registry_registers_and_dispatches_handlers_and_hooks() {
        let calls = Arc::new(AtomicUsize::new(0));
        let seen_worker_id = Arc::new(tokio::sync::Mutex::new(None));

        let mut registry = WorkerRegistry::new();
        registry
            .register_builtin_handlers()
            .register_handler_typed(
                "custom.echo",
                CountingHandler {
                    calls: Arc::clone(&calls),
                    seen_worker_id: Arc::clone(&seen_worker_id),
                },
            )
            .register_dead_letter_hook_typed("custom.echo", DummyDeadLetterHook)
            .register_periodic(PeriodicScheduleSpec::new("custom.tick", 30))
            .register_periodic(PeriodicScheduleSpec::new("custom.tick", 60));

        assert!(registry.has_handler(NOOP_JOB));
        assert!(registry.has_handler(JOBS_CLEANUP_JOB));
        assert!(registry.has_handler(MIGRATION_CHECK_JOB));
        assert!(registry.has_handler("custom.echo"));
        assert!(!registry.has_handler("missing.job"));
        assert!(registry.get_dead_letter_hook("custom.echo").is_some());
        assert!(registry.get_dead_letter_hook("missing.job").is_none());
        assert_eq!(registry.periodic_schedules().len(), 1);
        assert_eq!(registry.periodic_schedules()[0].interval_seconds, 60);

        let pool = PgPool::connect_lazy("postgres://berry:berry@127.0.0.1:5433/berry").unwrap();
        let db = Database::from_pool(pool, "postgres://berry:berry@127.0.0.1:5433/berry");
        let now = Utc::now();
        let job = JobRecord {
            id: Uuid::new_v4(),
            queue: DEFAULT_QUEUE.to_string(),
            job_type: "custom.echo".to_string(),
            payload: json!({ "k": "v" }),
            status: JobStatus::Running,
            attempts: 1,
            max_attempts: 3,
            available_at: now,
            lease_owner: Some("worker-test-1".to_string()),
            lease_expires_at: Some(now + chrono::Duration::seconds(60)),
            last_error: None,
            correlation_id: Some("corr-1".to_string()),
            workspace_id: None,
            traceparent: None,
            created_at: now,
            updated_at: now,
            finished_at: None,
        };

        let handler = registry.get_handler("custom.echo").unwrap();
        let ctx = JobContext {
            db,
            settings: Arc::new(Settings::default()),
            worker_id: "worker-test-1".to_string(),
            cancel: CancellationToken::new(),
            job,
        };
        handler.handle(ctx).await.unwrap();

        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            seen_worker_id.lock().await.as_deref(),
            Some("worker-test-1")
        );
    }

    #[test]
    fn extract_trace_id_validates_w3c_traceparent() {
        assert_eq!(
            extract_trace_id("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"),
            Some("4bf92f3577b34da6a3ce929d0e0e4736".to_string())
        );
        assert_eq!(extract_trace_id("invalid"), None);
        assert_eq!(extract_trace_id("00-short-00f067aa0ba902b7-01"), None);
        assert_eq!(
            extract_trace_id("00-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz-00f067aa0ba902b7-01"),
            None
        );
    }

    #[test]
    fn truncate_utf8_respects_char_boundaries() {
        let text = "Ошибка базы данных";
        let truncated = truncate_utf8(text, 7);
        assert!(truncated.len() <= 7);
        assert!(text.starts_with(&truncated));
    }

    struct PanickingHandler;

    #[async_trait]
    impl JobHandler for PanickingHandler {
        async fn handle(&self, _ctx: JobContext) -> Result<()> {
            panic!("boom with secret sk-1234567890abcdef1234567890");
        }
    }

    struct HangingHandler;

    #[async_trait]
    impl JobHandler for HangingHandler {
        async fn handle(&self, _ctx: JobContext) -> Result<()> {
            tokio::time::sleep(Duration::from_secs(60)).await;
            Ok(())
        }
    }

    fn dummy_job_context(job_type: &str, cancel: CancellationToken) -> JobContext {
        let pool = PgPool::connect_lazy("postgres://berry:berry@127.0.0.1:5433/berry").unwrap();
        let db = Database::from_pool(pool, "postgres://berry:berry@127.0.0.1:5433/berry");
        let now = Utc::now();
        JobContext {
            db,
            settings: Arc::new(Settings::default()),
            worker_id: "worker-unit-1".to_string(),
            cancel,
            job: JobRecord {
                id: Uuid::new_v4(),
                queue: DEFAULT_QUEUE.to_string(),
                job_type: job_type.to_string(),
                payload: json!({}),
                status: JobStatus::Running,
                attempts: 1,
                max_attempts: 3,
                available_at: now,
                lease_owner: Some("worker-unit-1".to_string()),
                lease_expires_at: Some(now + chrono::Duration::seconds(60)),
                last_error: None,
                correlation_id: Some("corr-unit".to_string()),
                workspace_id: None,
                traceparent: None,
                created_at: now,
                updated_at: now,
                finished_at: None,
            },
        }
    }

    #[tokio::test]
    async fn invoke_handler_isolated_catches_panics_and_aborts_on_cancel() {
        let cancel = CancellationToken::new();
        let ctx = dummy_job_context("test.panic", cancel.clone());
        let req_ctx = build_job_request_context(&ctx.job, "worker-unit-1");
        let outcome = invoke_handler_isolated(Arc::new(PanickingHandler), ctx, req_ctx, cancel)
            .await
            .unwrap();
        let join_err = outcome.unwrap_err();
        assert!(join_err.is_panic());
        let formatted = format_join_error(&join_err);
        assert!(formatted.starts_with("JobPanic:"));
        assert!(!formatted.contains("sk-1234567890abcdef1234567890"));

        let hang_cancel = CancellationToken::new();
        let ctx = dummy_job_context("test.hang", hang_cancel.clone());
        let req_ctx = build_job_request_context(&ctx.job, "worker-unit-1");
        let cancel_trigger = hang_cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(10)).await;
            cancel_trigger.cancel();
        });
        let aborted = tokio::time::timeout(
            Duration::from_secs(1),
            invoke_handler_isolated(Arc::new(HangingHandler), ctx, req_ctx, hang_cancel),
        )
        .await
        .unwrap();
        assert!(aborted.is_none());
    }
}
