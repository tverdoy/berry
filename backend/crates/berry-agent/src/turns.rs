//! Ходы агента: отправка сообщения с идемпотентностью, переходы состояний и отмена (`pg_notify`).

use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use berry_worker::{AGENT_QUEUE, EnqueueInput, enqueue};
use chrono::Utc;
use serde_json::{Value, json};
use sqlx::{Connection, PgConnection, PgPool};
use uuid::Uuid;

use crate::assignments::resolve_chain;
use crate::errors::{model_not_configured_error, session_archived_error, turn_active_error};
use crate::models::{
    ACTIVE_TURN_STATUSES, AgentMessage, AgentSession, AgentTurn, EVENT_AGENT_TURN_CANCELLED,
    EVENT_AGENT_TURN_COMPLETED, EVENT_AGENT_TURN_FAILED, EVENT_AGENT_TURN_STARTED,
    EVENT_AGENT_TURN_WAITING_HUMAN, FINAL_TURN_STATUSES, MESSAGE_ROLE_USER, SESSION_ACTIVE,
    STREAM_TURN_CANCELLED, TURN_CANCELLED, TURN_FAILED, TURN_QUEUED, TURN_RUNNING, TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
};
use crate::sessions::{add_message, find_message_by_client_id, get_session_by_id};
use crate::stream::append_stream_event;
use crate::tool_contract::TurnRuntimeHooks;

/// Тип задачи запуска нового хода агента в очереди `agent`.
pub const RUN_TURN_JOB: &str = "agent.run_turn";
/// Тип задачи возобновления приостановленного хода агента (`waiting_human`) в очереди `agent`.
pub const RESUME_TURN_JOB: &str = "agent.resume_turn";
/// Канал PostgreSQL `LISTEN/NOTIFY` мгновенной отмены активного хода.
pub const TURN_CANCEL_CHANNEL: &str = "turn_cancel";

pub(crate) const TURN_COLUMNS: &str = "id, session_id, status, model_id, served_model, job_id, \
    lease_owner, lease_expires_at, current_iteration, active_elapsed_ms, wip_ref, attempts, \
    error_code, error_message, cancel_requested, started_at, finished_at, created_at, updated_at";

/// Результат отправки пользовательского сообщения в сессию.
#[derive(Debug, Clone)]
pub struct SendMessageResult {
    pub message: AgentMessage,
    pub turn: AgentTurn,
    pub created: bool,
}

/// Пост-коммитная задача очистки WIP-снимка после прямой отмены `waiting_human`-хода.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingWipCleanup {
    pub project_id: Uuid,
    pub wip_ref: String,
}

/// Проверяет допустимость перехода состояния хода по графу `running <-> waiting_human` и финалам.
pub fn validate_turn_transition(from: &str, to: &str) -> Result<()> {
    let allowed = match from {
        TURN_QUEUED => matches!(to, TURN_RUNNING | TURN_FAILED | TURN_CANCELLED),
        TURN_RUNNING => matches!(
            to,
            TURN_WAITING_HUMAN | TURN_SUCCEEDED | TURN_FAILED | TURN_CANCELLED
        ),
        TURN_WAITING_HUMAN => matches!(to, TURN_RUNNING | TURN_FAILED | TURN_CANCELLED),
        _ => false,
    };
    if allowed {
        Ok(())
    } else {
        Err(AppError::conflict(format!(
            "Недопустимый переход хода: {from} -> {to}"
        )))
    }
}

/// Ищет активный ход сессии (`queued`, `running`, `waiting_human`).
pub async fn find_active_turn(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<Option<AgentTurn>> {
    let sql = format!(
        "SELECT {TURN_COLUMNS} FROM agent_turns \
         WHERE session_id = $1 AND status = ANY($2) LIMIT 1"
    );
    let row: Option<AgentTurn> = sqlx::query_as(&sql)
        .bind(session_id)
        .bind(ACTIVE_TURN_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Загружает ход по `id`, возвращая `None`, если ход не найден.
pub async fn get_turn_opt(conn: &mut PgConnection, turn_id: Uuid) -> Result<Option<AgentTurn>> {
    let sql = format!("SELECT {TURN_COLUMNS} FROM agent_turns WHERE id = $1");
    let row: Option<AgentTurn> = sqlx::query_as(&sql)
        .bind(turn_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Загружает ход по `id` или возвращает `404`.
pub async fn get_turn(conn: &mut PgConnection, turn_id: Uuid) -> Result<AgentTurn> {
    get_turn_opt(conn, turn_id)
        .await?
        .ok_or_else(|| AppError::not_found("Ход не найден"))
}

/// Проверяет, запрошена ли отмена хода (или ход уже в терминальном статусе / удалён).
pub async fn is_turn_cancelled(conn: &mut PgConnection, turn_id: Uuid) -> Result<bool> {
    let row: Option<(String, bool)> =
        sqlx::query_as("SELECT status, cancel_requested FROM agent_turns WHERE id = $1")
            .bind(turn_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some((status, cancel_requested)) = row else {
        return Ok(true);
    };
    Ok(cancel_requested || FINAL_TURN_STATUSES.contains(&status.as_str()))
}

/// Атомарно сохраняет сообщение пользователя, создаёт ход (`queued`) и ставит `agent.run_turn`
/// в очередь `agent` в текущей транзакции (идемпотентно по `(session_id, client_message_id)`).
pub async fn send_message(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    content: &str,
    client_message_id: Option<&str>,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<SendMessageResult> {
    if let Some(cid) = client_message_id
        && let Some(existing) = find_message_by_client_id(conn, agent_session.id, cid).await?
    {
        let Some(turn_id) = existing.turn_id else {
            return Err(AppError::conflict(
                "Сообщение сохранено без хода: состояние сессии повреждено",
            ));
        };
        let turn = get_turn(conn, turn_id).await?;
        return Ok(SendMessageResult {
            message: existing,
            turn,
            created: false,
        });
    }

    if agent_session.status != SESSION_ACTIVE {
        return Err(session_archived_error(
            "Сессия архивирована: новые сообщения не принимаются",
        ));
    }
    if find_active_turn(conn, agent_session.id).await?.is_some() {
        return Err(turn_active_error("В сессии уже выполняется ход"));
    }

    let (effective_role, fallback_roles) = match hooks {
        Some(h) => h.role_aliases(agent_session.role_key.as_deref()),
        None => (agent_session.role_key.clone(), Vec::new()),
    };
    let chain = resolve_chain(
        conn,
        agent_session.workspace_id,
        Some(agent_session.project_id),
        effective_role.as_deref(),
        &fallback_roles,
    )
    .await?;
    if chain.is_empty() {
        return Err(model_not_configured_error(
            "Для проекта не назначена ни одна включённая модель",
        ));
    }

    let turn_id = Uuid::new_v4();
    let now = Utc::now();
    let insert_sql = format!(
        "INSERT INTO agent_turns ( \
            id, session_id, status, attempts, cancel_requested, \
            current_iteration, active_elapsed_ms, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, '[]'::jsonb, false, 0, 0, $4, $4) \
         RETURNING {TURN_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let turn_res: std::result::Result<AgentTurn, sqlx::Error> = sqlx::query_as(&insert_sql)
        .bind(turn_id)
        .bind(agent_session.id)
        .bind(TURN_QUEUED)
        .bind(now)
        .fetch_one(&mut *sp)
        .await;

    let mut turn = match turn_res {
        Ok(t) => {
            sp.commit().await?;
            t
        }
        Err(err) => {
            let _ = sp.rollback().await;
            if matches!(
                &err,
                sqlx::Error::Database(db) if db.code().as_deref() == Some("23505")
            ) {
                return Err(turn_active_error("В сессии уже выполняется ход"));
            }
            return Err(AppError::from(err));
        }
    };

    // max_attempts = 1: повторный вызов модели после падения дублировал бы расход.
    let job_input = EnqueueInput::new(RUN_TURN_JOB)
        .with_queue(AGENT_QUEUE)
        .with_max_attempts(1)
        .with_workspace_id(agent_session.workspace_id)
        .with_payload(json!({
            "turn_id": turn.id.to_string(),
            "session_id": agent_session.id.to_string(),
        }));
    let job = enqueue(conn, &job_input).await?;

    sqlx::query("UPDATE agent_turns SET job_id = $2 WHERE id = $1")
        .bind(turn.id)
        .bind(job.id)
        .execute(&mut *conn)
        .await?;
    turn.job_id = Some(job.id);

    let added = add_message(
        conn,
        agent_session,
        MESSAGE_ROLE_USER,
        content,
        None,
        client_message_id,
        Some(turn.id),
        None,
    )
    .await?;

    Ok(SendMessageResult {
        message: added.message,
        turn,
        created: true,
    })
}

/// Ставит задачу `agent.resume_turn` в очередь `agent` в текущей транзакции и обновляет `job_id`.
pub async fn enqueue_resume_turn(
    conn: &mut PgConnection,
    turn_id: Uuid,
    session_id: Uuid,
    workspace_id: Uuid,
) -> Result<Uuid> {
    let job_input = EnqueueInput::new(RESUME_TURN_JOB)
        .with_queue(AGENT_QUEUE)
        .with_max_attempts(1)
        .with_workspace_id(workspace_id)
        .with_payload(json!({
            "turn_id": turn_id.to_string(),
            "session_id": session_id.to_string(),
            "resume": true,
        }));
    let job = enqueue(conn, &job_input).await?;

    sqlx::query("UPDATE agent_turns SET job_id = $2, updated_at = $3 WHERE id = $1")
        .bind(turn_id)
        .bind(job.id)
        .bind(Utc::now())
        .execute(&mut *conn)
        .await?;

    Ok(job.id)
}

/// Создаёт дочерний ход саб-агента без постановки в очередь `jobs`.
pub async fn start_child_turn(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    content: &str,
) -> Result<AgentTurn> {
    create_unqueued_turn(conn, agent_session, content).await
}

/// Создаёт ход шага задачи / узла DAG без постановки в очередь `jobs`.
pub async fn create_step_turn(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    content: &str,
) -> Result<AgentTurn> {
    create_unqueued_turn(conn, agent_session, content).await
}

async fn create_unqueued_turn(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    content: &str,
) -> Result<AgentTurn> {
    let turn_id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO agent_turns ( \
            id, session_id, status, attempts, cancel_requested, \
            current_iteration, active_elapsed_ms, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, '[]'::jsonb, false, 0, 0, $4, $4) \
         RETURNING {TURN_COLUMNS}"
    );
    let turn: AgentTurn = sqlx::query_as(&sql)
        .bind(turn_id)
        .bind(agent_session.id)
        .bind(TURN_QUEUED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let _ = add_message(
        conn,
        agent_session,
        MESSAGE_ROLE_USER,
        content,
        None,
        None,
        Some(turn.id),
        None,
    )
    .await?;

    Ok(turn)
}

/// Загружает `(project_id, task_id)` сессии для строгой проектной изоляции событий `agent.turn_*`.
async fn resolve_session_scope(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<(Option<Uuid>, Option<Uuid>)> {
    let row: Option<(Uuid, Option<Uuid>)> =
        sqlx::query_as("SELECT project_id, task_id FROM agent_sessions WHERE id = $1")
            .bind(session_id)
            .fetch_optional(&mut *conn)
            .await?;
    Ok(match row {
        Some((project_id, task_id)) => (Some(project_id), task_id),
        None => (None, None),
    })
}

/// Строит событие `agent.turn_started` с обязательной привязкой к `workspace_id` и `project_id`.
pub(crate) fn build_turn_started_event(
    turn: &AgentTurn,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
) -> PublishInput {
    PublishInput::new(
        EVENT_AGENT_TURN_STARTED,
        format!("agent_turn:{}:started", turn.id),
        json!({
            "entity_type": "agent_turn",
            "entity_id": turn.id.to_string(),
            "session_id": turn.session_id.to_string(),
            "job_id": turn.job_id.map(|id| id.to_string()),
            "model_id": turn.model_id.map(|id| id.to_string()),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id_opt(task_id)
}

/// Строит событие `agent.turn_waiting_human` с привязкой к `workspace_id` и `project_id`.
pub(crate) fn build_turn_waiting_human_event(
    turn: &AgentTurn,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
    approval_id: Option<Uuid>,
    tool_call_id: Option<Uuid>,
) -> PublishInput {
    let waiting_key = approval_id.or(tool_call_id).unwrap_or_else(Uuid::new_v4);
    PublishInput::new(
        EVENT_AGENT_TURN_WAITING_HUMAN,
        format!("agent_turn:{}:waiting:{waiting_key}", turn.id),
        json!({
            "entity_type": "agent_turn",
            "entity_id": turn.id.to_string(),
            "session_id": turn.session_id.to_string(),
            "current_iteration": turn.current_iteration,
            "active_elapsed_ms": turn.active_elapsed_ms,
            "approval_id": approval_id.map(|id| id.to_string()),
            "tool_call_id": tool_call_id.map(|id| id.to_string()),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id_opt(task_id)
}

/// Строит событие `agent.turn_completed` с привязкой к `workspace_id` и `project_id`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn build_turn_completed_event(
    turn: &AgentTurn,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
    message_id: Option<Uuid>,
    content_length: usize,
    duration_ms: Option<i64>,
    now: chrono::DateTime<Utc>,
) -> PublishInput {
    let mut payload = turn_event_base_payload(turn);
    if let Value::Object(ref mut map) = payload {
        map.insert(
            "message_id".to_string(),
            json!(message_id.map(|id| id.to_string())),
        );
        map.insert("content_length".to_string(), json!(content_length));
        map.insert(
            "duration_ms".to_string(),
            json!(compute_duration_ms(turn, duration_ms, now)),
        );
    }

    PublishInput::new(
        EVENT_AGENT_TURN_COMPLETED,
        format!("agent_turn:{}:completed", turn.id),
        payload,
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id_opt(task_id)
}

/// Строит событие `agent.turn_failed` с привязкой к `workspace_id` и `project_id`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn build_turn_failed_event(
    turn: &AgentTurn,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
    error_code: &str,
    content_length: usize,
    duration_ms: Option<i64>,
    now: chrono::DateTime<Utc>,
) -> PublishInput {
    let mut payload = turn_event_base_payload(turn);
    if let Value::Object(ref mut map) = payload {
        map.insert("error_code".to_string(), json!(error_code));
        map.insert("content_length".to_string(), json!(content_length));
        map.insert(
            "duration_ms".to_string(),
            json!(compute_duration_ms(turn, duration_ms, now)),
        );
    }

    PublishInput::new(
        EVENT_AGENT_TURN_FAILED,
        format!("agent_turn:{}:failed", turn.id),
        payload,
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id_opt(task_id)
}

/// Строит событие `agent.turn_cancelled` с привязкой к `workspace_id` и `project_id`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn build_turn_cancelled_event(
    turn: &AgentTurn,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
    message_id: Option<Uuid>,
    content_length: usize,
    duration_ms: Option<i64>,
    now: chrono::DateTime<Utc>,
) -> PublishInput {
    let mut payload = turn_event_base_payload(turn);
    if let Value::Object(ref mut map) = payload {
        map.insert(
            "message_id".to_string(),
            json!(message_id.map(|id| id.to_string())),
        );
        map.insert("content_length".to_string(), json!(content_length));
        map.insert(
            "duration_ms".to_string(),
            json!(compute_duration_ms(turn, duration_ms, now)),
        );
    }

    PublishInput::new(
        EVENT_AGENT_TURN_CANCELLED,
        format!("agent_turn:{}:cancelled", turn.id),
        payload,
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id_opt(task_id)
}

/// Переводит ход в `running` и публикует `agent.turn_started`.
pub async fn mark_running(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    workspace_id: Uuid,
    model_id: Option<Uuid>,
) -> Result<AgentTurn> {
    validate_turn_transition(&turn.status, TURN_RUNNING)?;
    let now = Utc::now();
    let started_at = turn.started_at.unwrap_or(now);
    let effective_model_id = model_id.or(turn.model_id);

    let sql = format!(
        "UPDATE agent_turns \
         SET status = $2, started_at = $3, model_id = $4, updated_at = $5 \
         WHERE id = $1 \
         RETURNING {TURN_COLUMNS}"
    );
    let updated: AgentTurn = sqlx::query_as(&sql)
        .bind(turn.id)
        .bind(TURN_RUNNING)
        .bind(started_at)
        .bind(effective_model_id)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let (project_id, task_id) = resolve_session_scope(conn, updated.session_id).await?;
    let ev = build_turn_started_event(&updated, workspace_id, project_id, task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Приостанавливает ход в `waiting_human`, сохраняя прогресс и `wip_ref`, и публикует
/// `agent.turn_waiting_human`.
#[allow(clippy::too_many_arguments)]
pub async fn suspend_turn(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    workspace_id: Uuid,
    current_iteration: i32,
    active_elapsed_ms: i32,
    wip_ref: Option<&str>,
    approval_id: Option<Uuid>,
    tool_call_id: Option<Uuid>,
) -> Result<AgentTurn> {
    validate_turn_transition(&turn.status, TURN_WAITING_HUMAN)?;
    let now = Utc::now();
    let safe_elapsed = active_elapsed_ms.max(0);
    let effective_wip = wip_ref.map(str::to_string).or_else(|| turn.wip_ref.clone());

    let sql = format!(
        "UPDATE agent_turns \
         SET status = $2, current_iteration = $3, active_elapsed_ms = $4, \
             wip_ref = $5, lease_owner = NULL, lease_expires_at = NULL, updated_at = $6 \
         WHERE id = $1 \
         RETURNING {TURN_COLUMNS}"
    );
    let updated: AgentTurn = sqlx::query_as(&sql)
        .bind(turn.id)
        .bind(TURN_WAITING_HUMAN)
        .bind(current_iteration)
        .bind(safe_elapsed)
        .bind(&effective_wip)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let (project_id, task_id) = resolve_session_scope(conn, updated.session_id).await?;
    let ev = build_turn_waiting_human_event(
        &updated,
        workspace_id,
        project_id,
        task_id,
        approval_id,
        tool_call_id,
    );
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Завершает ход успешно (`succeeded`) и публикует `agent.turn_completed`.
pub async fn complete_turn(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    workspace_id: Uuid,
    message_id: Option<Uuid>,
    content_length: usize,
    duration_ms: Option<i64>,
) -> Result<AgentTurn> {
    validate_turn_transition(&turn.status, TURN_SUCCEEDED)?;
    let now = Utc::now();
    let sql = format!(
        "UPDATE agent_turns \
         SET status = $2, lease_owner = NULL, lease_expires_at = NULL, \
             finished_at = $3, updated_at = $3 \
         WHERE id = $1 \
         RETURNING {TURN_COLUMNS}"
    );
    let updated: AgentTurn = sqlx::query_as(&sql)
        .bind(turn.id)
        .bind(TURN_SUCCEEDED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let (project_id, task_id) = resolve_session_scope(conn, updated.session_id).await?;
    let ev = build_turn_completed_event(
        &updated,
        workspace_id,
        project_id,
        task_id,
        message_id,
        content_length,
        duration_ms,
        now,
    );
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Завершает ход отказом (`failed`) и публикует `agent.turn_failed`.
pub async fn fail_turn(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    workspace_id: Uuid,
    error_code: &str,
    error_message: Option<&str>,
    content_length: usize,
    duration_ms: Option<i64>,
) -> Result<AgentTurn> {
    validate_turn_transition(&turn.status, TURN_FAILED)?;
    let now = Utc::now();
    let sql = format!(
        "UPDATE agent_turns \
         SET status = $2, error_code = $3, error_message = $4, \
             lease_owner = NULL, lease_expires_at = NULL, \
             finished_at = $5, updated_at = $5 \
         WHERE id = $1 \
         RETURNING {TURN_COLUMNS}"
    );
    let updated: AgentTurn = sqlx::query_as(&sql)
        .bind(turn.id)
        .bind(TURN_FAILED)
        .bind(error_code)
        .bind(error_message)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let (project_id, task_id) = resolve_session_scope(conn, updated.session_id).await?;
    let ev = build_turn_failed_event(
        &updated,
        workspace_id,
        project_id,
        task_id,
        error_code,
        content_length,
        duration_ms,
        now,
    );
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Переводит ход в `cancelled` и публикует `agent.turn_cancelled`.
pub async fn cancel_turn(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    workspace_id: Uuid,
    message_id: Option<Uuid>,
    content_length: usize,
    duration_ms: Option<i64>,
) -> Result<AgentTurn> {
    validate_turn_transition(&turn.status, TURN_CANCELLED)?;
    let now = Utc::now();
    let sql = format!(
        "UPDATE agent_turns \
         SET status = $2, lease_owner = NULL, lease_expires_at = NULL, \
             finished_at = $3, updated_at = $3 \
         WHERE id = $1 \
         RETURNING {TURN_COLUMNS}"
    );
    let updated: AgentTurn = sqlx::query_as(&sql)
        .bind(turn.id)
        .bind(TURN_CANCELLED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let (project_id, task_id) = resolve_session_scope(conn, updated.session_id).await?;
    let ev = build_turn_cancelled_event(
        &updated,
        workspace_id,
        project_id,
        task_id,
        message_id,
        content_length,
        duration_ms,
        now,
    );
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Запрашивает отмену хода в текущей транзакции:
/// - `queued`: немедленный перевод в `cancelled` + `STREAM_TURN_CANCELLED`;
/// - `waiting_human`: атомарная отмена approvals/questions/open tool calls + `cancelled` + возврат
///   `PendingWipCleanup` для пост-коммитной уборки снимка;
/// - `running`: установка `cancel_requested = true` + `pg_notify('turn_cancel', turn_id)`.
pub async fn request_cancel(
    conn: &mut PgConnection,
    turn: &AgentTurn,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<Option<PendingWipCleanup>> {
    if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
        return Err(AppError::conflict("Ход уже завершён"));
    }

    let now = Utc::now();
    let agent_session = get_session_by_id(conn, turn.session_id)
        .await?
        .ok_or_else(|| AppError::not_found("Сессия агента не найдена"))?;

    if turn.status == TURN_QUEUED {
        sqlx::query(
            "UPDATE agent_turns SET cancel_requested = true, updated_at = $2 WHERE id = $1",
        )
        .bind(turn.id)
        .bind(now)
        .execute(&mut *conn)
        .await?;
        let _ = cancel_turn(conn, turn, agent_session.workspace_id, None, 0, None).await?;
        let _ = append_stream_event(
            conn,
            turn.session_id,
            turn.id,
            STREAM_TURN_CANCELLED,
            json!({ "turn_id": turn.id.to_string() }),
        )
        .await?;
        return Ok(None);
    }

    if turn.status == TURN_WAITING_HUMAN {
        let wip_ref = turn.wip_ref.clone();
        sqlx::query(
            "UPDATE agent_turns \
             SET cancel_requested = true, wip_ref = NULL, updated_at = $2 \
             WHERE id = $1",
        )
        .bind(turn.id)
        .bind(now)
        .execute(&mut *conn)
        .await?;

        if let Some(h) = hooks {
            h.on_turn_cancelled_cleanup(
                conn,
                agent_session.workspace_id,
                agent_session.id,
                turn.id,
                now,
            )
            .await?;
        } else {
            crate::tool_contract::default_cancel_turn_artifacts(conn, turn.id, now).await?;
        }

        let _ = cancel_turn(conn, turn, agent_session.workspace_id, None, 0, None).await?;
        let _ = append_stream_event(
            conn,
            turn.session_id,
            turn.id,
            STREAM_TURN_CANCELLED,
            json!({ "turn_id": turn.id.to_string() }),
        )
        .await?;

        return Ok(wip_ref.map(|w| PendingWipCleanup {
            project_id: agent_session.project_id,
            wip_ref: w,
        }));
    }

    // Статус `running`: ставим флаг и шлём мгновенное уведомление воркеру.
    sqlx::query("UPDATE agent_turns SET cancel_requested = true, updated_at = $2 WHERE id = $1")
        .bind(turn.id)
        .bind(now)
        .execute(&mut *conn)
        .await?;

    sqlx::query("SELECT pg_notify($1, $2)")
        .bind(TURN_CANCEL_CHANNEL)
        .bind(turn.id.to_string())
        .execute(&mut *conn)
        .await?;

    Ok(None)
}

/// Выполняет `request_cancel` в транзакции пула и пост-коммитно очищает WIP-снимок при необходимости.
pub async fn request_cancel_pool(
    pool: &PgPool,
    turn_id: Uuid,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<()> {
    let mut tx = pool.begin().await?;
    let turn = get_turn(&mut tx, turn_id).await?;
    let pending_wip = request_cancel(&mut tx, &turn, hooks).await?;
    tx.commit().await?;

    if let (Some(cleanup), Some(h)) = (pending_wip, hooks)
        && let Err(err) = h
            .cleanup_wip_snapshot(cleanup.project_id, &cleanup.wip_ref)
            .await
    {
        tracing::warn!(
            turn_id = %turn_id,
            error = %err.code,
            "turn.wip_cleanup_failed"
        );
    }
    Ok(())
}

fn turn_event_base_payload(turn: &AgentTurn) -> Value {
    json!({
        "entity_type": "agent_turn",
        "entity_id": turn.id.to_string(),
        "session_id": turn.session_id.to_string(),
        "model_id": turn.model_id.map(|id| id.to_string()),
        "served_model": turn.served_model,
        "attempts": turn.attempts.len().max(1),
    })
}

fn compute_duration_ms(
    turn: &AgentTurn,
    explicit: Option<i64>,
    now: chrono::DateTime<Utc>,
) -> Option<i64> {
    if explicit.is_some() {
        return explicit;
    }
    turn.started_at.map(|s| (now - s).num_milliseconds().max(0))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn turn_state_machine_transitions() {
        assert!(validate_turn_transition(TURN_QUEUED, TURN_RUNNING).is_ok());
        assert!(validate_turn_transition(TURN_QUEUED, TURN_CANCELLED).is_ok());
        assert!(validate_turn_transition(TURN_QUEUED, TURN_FAILED).is_ok());
        assert!(validate_turn_transition(TURN_QUEUED, TURN_SUCCEEDED).is_err());

        assert!(validate_turn_transition(TURN_RUNNING, TURN_WAITING_HUMAN).is_ok());
        assert!(validate_turn_transition(TURN_RUNNING, TURN_SUCCEEDED).is_ok());
        assert!(validate_turn_transition(TURN_RUNNING, TURN_FAILED).is_ok());
        assert!(validate_turn_transition(TURN_RUNNING, TURN_CANCELLED).is_ok());

        assert!(validate_turn_transition(TURN_WAITING_HUMAN, TURN_RUNNING).is_ok());
        assert!(validate_turn_transition(TURN_WAITING_HUMAN, TURN_FAILED).is_ok());
        assert!(validate_turn_transition(TURN_WAITING_HUMAN, TURN_CANCELLED).is_ok());
        assert!(validate_turn_transition(TURN_WAITING_HUMAN, TURN_SUCCEEDED).is_err());

        for final_st in FINAL_TURN_STATUSES {
            assert!(validate_turn_transition(final_st, TURN_RUNNING).is_err());
            assert!(validate_turn_transition(final_st, TURN_CANCELLED).is_err());
        }
    }

    #[test]
    fn all_five_turn_events_attach_project_id_and_respect_restricted_scope() {
        use std::collections::HashSet;

        use berry_events::{EventRecord, EventScope, RetentionClass};

        let now = Utc::now();
        let ws = Uuid::new_v4();
        let restricted_proj = Uuid::new_v4();
        let open_proj = Uuid::new_v4();
        let task_id = Uuid::new_v4();
        let turn = AgentTurn {
            id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            status: TURN_RUNNING.to_string(),
            model_id: Some(Uuid::new_v4()),
            served_model: Some("gpt-test".to_string()),
            job_id: Some(Uuid::new_v4()),
            lease_owner: None,
            lease_expires_at: None,
            current_iteration: 1,
            active_elapsed_ms: 250,
            wip_ref: None,
            attempts: Vec::new(),
            error_code: None,
            error_message: None,
            cancel_requested: false,
            started_at: Some(now),
            finished_at: None,
            created_at: now,
            updated_at: now,
        };

        let events = [
            build_turn_started_event(&turn, ws, Some(restricted_proj), Some(task_id)),
            build_turn_waiting_human_event(
                &turn,
                ws,
                Some(restricted_proj),
                Some(task_id),
                Some(Uuid::new_v4()),
                Some(Uuid::new_v4()),
            ),
            build_turn_completed_event(
                &turn,
                ws,
                Some(restricted_proj),
                Some(task_id),
                Some(Uuid::new_v4()),
                42,
                Some(250),
                now,
            ),
            build_turn_failed_event(
                &turn,
                ws,
                Some(restricted_proj),
                Some(task_id),
                "provider_timeout",
                0,
                Some(250),
                now,
            ),
            build_turn_cancelled_event(
                &turn,
                ws,
                Some(restricted_proj),
                Some(task_id),
                None,
                0,
                Some(250),
                now,
            ),
        ];

        let expected_types = [
            EVENT_AGENT_TURN_STARTED,
            EVENT_AGENT_TURN_WAITING_HUMAN,
            EVENT_AGENT_TURN_COMPLETED,
            EVENT_AGENT_TURN_FAILED,
            EVENT_AGENT_TURN_CANCELLED,
        ];

        let non_member_scope = EventScope {
            workspace_ids: HashSet::from([ws]),
            manager_workspace_ids: HashSet::new(),
            visible_project_ids: Some(HashSet::from([open_proj])),
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(Uuid::new_v4()),
        };
        let member_scope = EventScope {
            workspace_ids: HashSet::from([ws]),
            manager_workspace_ids: HashSet::new(),
            visible_project_ids: Some(HashSet::from([open_proj, restricted_proj])),
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(Uuid::new_v4()),
        };

        for (ev, expected_type) in events.into_iter().zip(expected_types) {
            assert_eq!(ev.event_type, expected_type);
            assert_eq!(ev.workspace_id, Some(ws));
            assert_eq!(ev.project_id, Some(restricted_proj));
            assert_eq!(ev.task_id, Some(task_id));

            let record = EventRecord {
                id: Uuid::new_v4(),
                seq: 1,
                txid: 100,
                occurred_at: now,
                workspace_id: ev.workspace_id,
                project_id: ev.project_id,
                task_id: ev.task_id,
                actor_type: "system".to_string(),
                actor_id: None,
                event_type: ev.event_type,
                schema_version: 1,
                correlation_id: "corr".to_string(),
                idempotency_key: ev.idempotency_key,
                retention_class: RetentionClass::Default,
                payload: ev.payload,
                created_at: now,
            };
            assert!(
                !non_member_scope.allows_event(&record),
                "{expected_type} must be hidden from non-member of restricted project"
            );
            assert!(member_scope.allows_event(&record));
        }
    }
}
