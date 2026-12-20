//! Направляющие заметки (`steering`) участника в активный узел DAG без отмены прогона.
//!
//! Гарантии:
//! - Прикрепляются к активному `NodeExecution` активного `ExecutionRun`;
//! - Возвращают `409 Conflict`, если активно несколько параллельных узлов и
//!   `node_execution_id` не указан;
//! - Публикуют событие `workflow.steering_sent` строго с `content_length` (без текста заметки);
//! - `pop_pending_steering_notes_for_turn` атомарно забирает заметки под `FOR UPDATE`
//!   и проставляет `delivered_at`.

use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use chrono::Utc;
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    EVENT_WORKFLOW_STEERING_SENT, NODE_EXEC_ACTIVE_STATUSES, RUN_ACTIVE_STATUSES,
};
use crate::models::{
    EXECUTION_RUN_COLUMNS, ExecutionRun, NODE_EXECUTION_COLUMNS, NodeExecution, NodeSteeringNote,
    STEERING_NOTE_COLUMNS,
};

/// Максимальная длина текста направляющей заметки.
pub const MAX_STEERING_CONTENT_CHARS: usize = 10_000;

/// Сохраняет направляющую заметку для активного узла задачи и публикует `workflow.steering_sent`.
pub async fn create_steering_note(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
    content: &str,
    author_id: Option<Uuid>,
    node_execution_id: Option<Uuid>,
) -> Result<NodeSteeringNote> {
    let text = content.trim();
    if text.is_empty() {
        return Err(AppError::validation(
            "Текст направляющего сообщения не может быть пустым",
        ));
    }
    if text.chars().count() > MAX_STEERING_CONTENT_CHARS {
        return Err(AppError::validation(format!(
            "Текст направляющего сообщения длиннее {MAX_STEERING_CONTENT_CHARS} символов"
        )));
    }

    let project_id: Option<Uuid> =
        sqlx::query_scalar("SELECT project_id FROM tasks WHERE id = $1 AND workspace_id = $2")
            .bind(task_id)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some(project_id) = project_id else {
        return Err(AppError::not_found("Задача не найдена"));
    };

    let run_sql = format!(
        "SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs \
         WHERE task_id = $1 AND status = ANY($2) \
         LIMIT 1 \
         FOR UPDATE"
    );
    let run: Option<ExecutionRun> = sqlx::query_as(&run_sql)
        .bind(task_id)
        .bind(RUN_ACTIVE_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(run) = run else {
        return Err(AppError::conflict(
            "У задачи нет активного прогона для отправки steering",
        ));
    };

    let nodes_sql = format!(
        "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
         WHERE run_id = $1 AND status = ANY($2) \
         ORDER BY created_at ASC, id ASC"
    );
    let active_nodes: Vec<NodeExecution> = sqlx::query_as(&nodes_sql)
        .bind(run.id)
        .bind(NODE_EXEC_ACTIVE_STATUSES)
        .fetch_all(&mut *conn)
        .await?;

    if active_nodes.is_empty() {
        return Err(AppError::conflict(
            "У прогона нет активного узла для отправки steering",
        ));
    }

    let target = if let Some(target_id) = node_execution_id {
        active_nodes
            .iter()
            .find(|n| n.id == target_id)
            .ok_or_else(|| AppError::conflict("Указанный узел не активен в текущем прогоне"))?
    } else if active_nodes.len() == 1 {
        &active_nodes[0]
    } else {
        return Err(AppError::conflict(
            "В прогоне выполняется несколько параллельных узлов: укажите node_execution_id",
        ));
    };

    let id = Uuid::new_v4();
    let now = Utc::now();
    let insert_sql = format!(
        "INSERT INTO node_steering_notes ( \
            id, workspace_id, task_id, run_id, node_execution_id, turn_id, \
            author_id, content, created_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) \
         RETURNING {STEERING_NOTE_COLUMNS}"
    );
    let note: NodeSteeringNote = sqlx::query_as(&insert_sql)
        .bind(id)
        .bind(workspace_id)
        .bind(task_id)
        .bind(run.id)
        .bind(target.id)
        .bind(target.turn_id)
        .bind(author_id)
        .bind(text)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_STEERING_SENT,
        format!("node_steering:{}:sent", note.id),
        json!({
            "entity_type": "node_steering_note",
            "entity_id": note.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "task_id": task_id.to_string(),
            "run_id": run.id.to_string(),
            "node_execution_id": target.id.to_string(),
            "author_id": author_id.map(|u| u.to_string()),
            "content_length": text.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
    .with_task_id(task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(note)
}

/// Возвращает все заметки steering задачи в порядке создания.
pub async fn list_task_steering_notes(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<Vec<NodeSteeringNote>> {
    let sql = format!(
        "SELECT {STEERING_NOTE_COLUMNS} FROM node_steering_notes \
         WHERE workspace_id = $1 AND task_id = $2 \
         ORDER BY created_at ASC, id ASC"
    );
    let rows: Vec<NodeSteeringNote> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(task_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Атомарно забирает недоставленные заметки steering для следующей итерации хода (`FOR UPDATE`)
/// и проставляет `delivered_at` и `turn_id`.
pub async fn pop_pending_steering_notes_for_turn(
    conn: &mut PgConnection,
    turn_id: Uuid,
) -> Result<Vec<String>> {
    let exec_id: Option<Uuid> =
        sqlx::query_scalar("SELECT id FROM node_executions WHERE turn_id = $1 LIMIT 1")
            .bind(turn_id)
            .fetch_optional(&mut *conn)
            .await?;

    let rows: Vec<NodeSteeringNote> = if let Some(eid) = exec_id {
        let sql = format!(
            "SELECT {STEERING_NOTE_COLUMNS} FROM node_steering_notes \
             WHERE (turn_id = $1 OR node_execution_id = $2) \
               AND delivered_at IS NULL \
             ORDER BY created_at ASC, id ASC \
             FOR UPDATE"
        );
        sqlx::query_as(&sql)
            .bind(turn_id)
            .bind(eid)
            .fetch_all(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {STEERING_NOTE_COLUMNS} FROM node_steering_notes \
             WHERE turn_id = $1 AND delivered_at IS NULL \
             ORDER BY created_at ASC, id ASC \
             FOR UPDATE"
        );
        sqlx::query_as(&sql)
            .bind(turn_id)
            .fetch_all(&mut *conn)
            .await?
    };

    if rows.is_empty() {
        return Ok(Vec::new());
    }

    let now = Utc::now();
    let ids: Vec<Uuid> = rows.iter().map(|r| r.id).collect();
    sqlx::query(
        "UPDATE node_steering_notes \
         SET delivered_at = $2, turn_id = $3 \
         WHERE id = ANY($1)",
    )
    .bind(&ids)
    .bind(now)
    .bind(turn_id)
    .execute(&mut *conn)
    .await?;

    Ok(rows.into_iter().map(|r| r.content).collect())
}
