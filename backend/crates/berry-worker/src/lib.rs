//! `berry-worker` — рантайм фоновых воркеров поверх PostgreSQL, планировщик
//! периодических задач (`periodic_schedules`) и HTTP-сервер метрик воркера.

pub mod metrics_server;
pub mod models;
pub mod queue;

pub use metrics_server::{
    HEALTH_PATH, METRICS_CONTENT_TYPE, METRICS_PATH, metrics_router, serve_metrics,
    serve_metrics_addr, serve_metrics_on_listener,
};
pub use models::{
    AGENT_QUEUE, CLEANUP_ATTEMPTS_JOB, DEAD_LETTER_SWEEP_LIMIT, DEFAULT_QUEUE, EnqueueInput,
    GIT_SYNC_PR_JOB, HEARTBEAT_MAX_CONSECUTIVE_FAILURES, JOBS_CLEANUP_BATCH_SIZE, JOBS_CLEANUP_JOB,
    JobRecord, JobStatus, MIGRATION_CHECK_JOB, NOOP_JOB, PeriodicScheduleRecord,
    PeriodicScheduleSpec, WORKFLOW_QUEUE, default_periodic_schedules,
};
pub use queue::{
    DeadLetterHook, JobContext, JobHandler, JobsCleanupHandler, MigrationCheckHandler, NoopHandler,
    WorkerRegistry, claim, claim_next, cleanup_old_jobs, cleanup_old_jobs_with_options, enqueue,
    enqueue_pool, ensure_periodic_jobs, execute_claimed_job, generate_worker_id, heartbeat,
    make_worker_id, mark_done, mark_failed, process_next, record_background_job,
    record_dead_letter_job, record_job_pickup_delay, retry_backoff_seconds, run_worker_pools,
    run_worker_pools_with_id, sweep_dead_letter_jobs,
};
