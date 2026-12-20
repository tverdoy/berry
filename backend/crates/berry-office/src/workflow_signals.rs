//! Сигналы офиса единому DAG-движку: `execution.tick` и `execution.cancel_run`.
//!
//! `berry-office` не импортирует `berry-workflow`: активный прогон задачи определяется
//! SQL-запросом по таблице `execution_runs`, а сигнал ставится в очередь `workflow`
//! в той же транзакции БД.

use berry_core::Result;
use berry_worker::{EnqueueInput, JobRecord, WORKFLOW_QUEUE, enqueue};
use chrono::{DateTime, Utc};
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

/// Тип фоновой задачи продвижения DAG-прогона.
pub const WORKFLOW_ADVANCE_JOB: &str = "execution.tick";
/// Тип фоновой задачи отмены активного DAG-прогона.
pub const WORKFLOW_CANCEL_JOB: &str = "execution.cancel_run";
/// Очередь сигналов DAG-движку.
pub const SIGNAL_QUEUE: &str = WORKFLOW_QUEUE;
/// Максимальное число попыток доставки сигнала.
pub const SIGNAL_MAX_ATTEMPTS: i32 = 3;

/// Краткая сводка по последнему прогону задачи в `execution_runs`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TaskRun {
    pub id: Uuid,
    pub finished: bool,
}

/// Возвращает идентификатор активного (незавершённого) прогона задачи.
pub async fn active_run_id(conn: &mut PgConnection, task_id: Uuid) -> Result<Option<Uuid>> {
    let row: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM execution_runs \
         WHERE task_id = $1 AND finished_at IS NULL \
         LIMIT 1",
    )
    .bind(task_id)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(row)
}

/// Возвращает последний прогон задачи (независимо от завершения).
pub async fn task_run(conn: &mut PgConnection, task_id: Uuid) -> Result<Option<TaskRun>> {
    let row: Option<(Uuid, Option<DateTime<Utc>>)> = sqlx::query_as(
        "SELECT id, finished_at FROM execution_runs \
         WHERE task_id = $1 \
         ORDER BY created_at DESC, id DESC \
         LIMIT 1",
    )
    .bind(task_id)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(row.map(|(id, finished_at)| TaskRun {
        id,
        finished: finished_at.is_some(),
    }))
}

/// Возвращает `(run_id, status)` последнего прогона задачи (для ответов действий человека).
pub async fn latest_run_status(
    conn: &mut PgConnection,
    task_id: Uuid,
) -> Result<Option<(Uuid, String)>> {
    let row: Option<(Uuid, String)> = sqlx::query_as(
        "SELECT id, status FROM execution_runs \
         WHERE task_id = $1 \
         ORDER BY created_at DESC, id DESC \
         LIMIT 1",
    )
    .bind(task_id)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(row)
}

/// Ставит фоновую задачу `execution.tick` для активного прогона задачи (если он существует).
pub async fn signal_advance(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<Option<JobRecord>> {
    let Some(run_id) = active_run_id(conn, task_id).await? else {
        return Ok(None);
    };
    let input = EnqueueInput::new(WORKFLOW_ADVANCE_JOB)
        .with_queue(SIGNAL_QUEUE)
        .with_max_attempts(SIGNAL_MAX_ATTEMPTS)
        .with_workspace_id(workspace_id)
        .with_payload(json!({
            "run_id": run_id.to_string(),
            "task_id": task_id.to_string(),
        }));
    let job = enqueue(conn, &input).await?;
    Ok(Some(job))
}

/// Ставит фоновую задачу `execution.cancel_run` для отмены активного прогона задачи.
pub async fn signal_cancel(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
    run_id: Uuid,
) -> Result<JobRecord> {
    let input = EnqueueInput::new(WORKFLOW_CANCEL_JOB)
        .with_queue(SIGNAL_QUEUE)
        .with_max_attempts(SIGNAL_MAX_ATTEMPTS)
        .with_workspace_id(workspace_id)
        .with_payload(json!({
            "run_id": run_id.to_string(),
            "task_id": task_id.to_string(),
        }));
    enqueue(conn, &input).await
}
