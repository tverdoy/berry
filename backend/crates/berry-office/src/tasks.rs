//! Задачи офиса (`tasks`, `task_steps`, `task_comments`): доска, карточка задачи
//! с проекцией `node_executions -> steps` (и fallback на legacy `task_steps`), статусы,
//! комментарии, отмена задачи и `OfficeTaskGitHook` (`berry_tools::TaskGitHook`).

use std::collections::HashMap;
use std::str::FromStr;

use async_trait::async_trait;
use berry_agent::{
    ASSISTANT_MODE_PAIR, FINAL_TURN_STATUSES, TurnRuntimeHooks, get_session_by_id, get_turn_opt,
    request_cancel,
};
use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use berry_tools::{PullRequest, TaskGitHook, task_branch};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::approvals::{cancel_pending_turn_approvals, cancel_task_approvals, list_task_approvals};
use crate::artifacts::{
    CreateArtifactInput, MAX_ARTIFACT_TITLE_LENGTH, MAX_ARTIFACT_URL_LENGTH, create_artifact,
    list_task_artifacts,
};
use crate::contracts::{
    ArtifactKind, ERROR_INVALID_ARGUMENTS, ERROR_STEP_LIMIT_REACHED, ERROR_TASK_BUSY,
    EVENT_TASK_CANCELLED, EVENT_TASK_COMMENT_ADDED, EVENT_TASK_CREATED, EVENT_TASK_STATUS_CHANGED,
    EVENT_TASK_STEP_FINISHED, EVENT_TASK_STEP_RESUMED, EVENT_TASK_STEP_STARTED,
    EVENT_TASK_STEP_STATUS_CHANGED, NotificationKind, RecipientResolver, STEP_ACTIVE_STATUSES,
    STEP_QUEUED, STEP_RUNNING, STEP_SOURCE_AGENT, STEP_SOURCES, STEP_WAITING_HUMAN, StepStatus,
    TASK_CANCELLED, TASK_NEW, TaskStatus,
};
use crate::models::{
    Artifact, HandoffEntry, Question, Task, TaskCard, TaskComment, TaskStep, TaskSummary,
    TimelineEntry,
};
use crate::notifications::{FanoutNotificationInput, fanout_notifications};
use crate::questions::{QUESTION_COLUMNS, cancel_pending_turn_questions, cancel_task_questions};
use crate::roles::{builtin_role_exists, pair_mode_session_branch};
use crate::workflow_signals::{signal_advance, signal_cancel, task_run};

/// Максимальная длина названия задачи (ограничение колонки БД).
pub const MAX_TASK_TITLE_LENGTH: usize = 500;

/// Виды записей объединённого таймлайна карточки задачи.
pub const TIMELINE_STEP: &str = "step";
pub const TIMELINE_HANDOFF: &str = "handoff";
pub const TIMELINE_QUESTION: &str = "question";
pub const TIMELINE_APPROVAL: &str = "approval";
pub const TIMELINE_ARTIFACT: &str = "artifact";
pub const TIMELINE_COMMENT: &str = "comment";

const TASK_COLUMNS: &str = "id, workspace_id, project_id, imp_id, title, description, status, \
    \"current_role\", git_branch, head_commit_sha, created_by, created_at, updated_at";

const STEP_COLUMNS: &str = "id, task_id, seq, role_key, status, session_id, turn_id, attempt_id, \
    from_role, source, input_payload, error_code, started_at, finished_at, created_at";

const COMMENT_COLUMNS: &str = "id, task_id, author_id, content, created_at";

/// Входные параметры создания задачи проекта.
#[derive(Debug, Clone)]
pub struct CreateTaskInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub description: String,
    pub created_by: Option<Uuid>,
    pub imp_id: Option<Uuid>,
}

/// Проверяет и нормализует название задачи (`1..=500` символов).
pub fn validate_task_title(title: &str) -> Result<String> {
    let cleaned = title.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Название задачи не может быть пустым",
        ));
    }
    if cleaned.chars().count() > MAX_TASK_TITLE_LENGTH {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            format!("Название задачи длиннее {MAX_TASK_TITLE_LENGTH} символов"),
        ));
    }
    Ok(cleaned.to_string())
}

/// Проверяет допустимость перехода статуса задачи (из `done`/`cancelled` переходы запрещены).
pub fn validate_task_transition(current: TaskStatus, _next: TaskStatus) -> Result<()> {
    if current.is_final() {
        return Err(AppError::conflict(format!(
            "Задача в итоговом статусе {current}: переход запрещён"
        )));
    }
    Ok(())
}

/// Создаёт задачу проекта со статусом `new`, публикует `task.created` и обновляет метрику.
pub async fn create_task(conn: &mut PgConnection, input: CreateTaskInput) -> Result<Task> {
    let clean_title = validate_task_title(&input.title)?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO tasks ( \
            id, workspace_id, project_id, imp_id, title, description, status, \
            created_by, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9) \
         RETURNING {TASK_COLUMNS}"
    );
    let task: Task = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(input.imp_id)
        .bind(&clean_title)
        .bind(&input.description)
        .bind(TASK_NEW)
        .bind(input.created_by)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_TASK_CREATED,
        format!("task:{}:created", task.id),
        json!({
            "entity_type": "task",
            "entity_id": task.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.to_string(),
            "status": task.status.as_str(),
            "created_by": input.created_by.map(|u| u.to_string()),
            "title_length": clean_title.chars().count(),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(input.project_id)
    .with_task_id(task.id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("office_tasks_total", &[("result", "created")]);

    Ok(task)
}

/// Возвращает задачу в рамках workspace или 404.
pub async fn get_task(conn: &mut PgConnection, workspace_id: Uuid, task_id: Uuid) -> Result<Task> {
    let sql = format!("SELECT {TASK_COLUMNS} FROM tasks WHERE id = $1 AND workspace_id = $2");
    let row: Option<Task> = sqlx::query_as(&sql)
        .bind(task_id)
        .bind(workspace_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| AppError::not_found("Задача не найдена"))
}

/// Возвращает задачу по `id` (для разрешения workspace/project на уровне маршрутов API).
pub async fn get_task_by_id(conn: &mut PgConnection, task_id: Uuid) -> Result<Task> {
    let sql = format!("SELECT {TASK_COLUMNS} FROM tasks WHERE id = $1");
    let row: Option<Task> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| AppError::not_found("Задача не найдена"))
}

/// Возвращает список задач проекта для доски (от свежих к старым) с активным шагом.
pub async fn list_project_tasks(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<Vec<TaskSummary>> {
    let sql = format!(
        "SELECT {TASK_COLUMNS} FROM tasks \
         WHERE workspace_id = $1 AND project_id = $2 \
         ORDER BY updated_at DESC, created_at DESC"
    );
    let tasks: Vec<Task> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .fetch_all(&mut *conn)
        .await?;
    if tasks.is_empty() {
        return Ok(Vec::new());
    }

    let task_ids: Vec<Uuid> = tasks.iter().map(|t| t.id).collect();
    let mut active_map = load_active_steps(conn, &task_ids).await?;

    Ok(tasks
        .into_iter()
        .map(|task| TaskSummary {
            active_step: active_map.remove(&task.id),
            id: task.id,
            title: task.title,
            status: task.status,
            current_role: task.current_role,
            updated_at: task.updated_at,
        })
        .collect())
}

/// Возвращает полную карточку задачи: шаги (проекция v2 `node_executions` с fallback на
/// `task_steps`), передачи, вопросы, подтверждения, артефакты, комментарии и таймлайн.
pub async fn get_task_card(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<TaskCard> {
    let task = get_task(conn, workspace_id, task_id).await?;
    let steps = load_task_steps_projected(conn, task.id).await?;
    let step_ids: Vec<Uuid> = steps.iter().map(|s| s.id).collect();
    let questions = load_task_questions(conn, task.id).await?;
    let approvals = list_task_approvals(conn, task.id, &step_ids).await?;
    let artifacts = list_task_artifacts(conn, workspace_id, task.id).await?;
    let comments = load_task_comments(conn, task.id).await?;
    let handoffs = build_handoffs(&steps);
    let timeline = build_timeline(
        &steps, &handoffs, &questions, &approvals, &artifacts, &comments,
    );

    Ok(TaskCard {
        task,
        steps,
        handoffs,
        questions,
        approvals,
        artifacts,
        comments,
        timeline,
    })
}

/// Атомарно меняет статус и/или `current_role` задачи (`FOR UPDATE`), публикует
/// `task.status_changed`, обновляет метрики и при переходе в `blocked` / `done`
/// отправляет уведомления через `RecipientResolver`.
pub async fn change_task_status(
    conn: &mut PgConnection,
    resolver: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    task_id: Uuid,
    new_status: TaskStatus,
    current_role: Option<&str>,
) -> Result<Task> {
    let lock_sql = format!("SELECT {TASK_COLUMNS} FROM tasks WHERE id = $1 FOR UPDATE");
    let target: Task = sqlx::query_as(&lock_sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Задача не найдена"))?;

    validate_task_transition(target.status, new_status)?;

    let previous_status = target.status;
    let role_changed = current_role.is_some_and(|r| target.current_role.as_deref() != Some(r));
    let status_changed = previous_status != new_status;
    if !status_changed && !role_changed {
        return Ok(target);
    }

    let next_role: Option<String> = current_role
        .map(str::to_string)
        .or_else(|| target.current_role.clone());
    let now = Utc::now();
    let update_sql = format!(
        "UPDATE tasks \
         SET status = $2, \"current_role\" = $3, updated_at = $4 \
         WHERE id = $1 \
         RETURNING {TASK_COLUMNS}"
    );
    let updated: Task = sqlx::query_as(&update_sql)
        .bind(target.id)
        .bind(new_status.as_str())
        .bind(&next_role)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_TASK_STATUS_CHANGED,
        format!("task:{}:status:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "task",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": updated.project_id.to_string(),
            "previous_status": previous_status.as_str(),
            "status": new_status.as_str(),
            "current_role": updated.current_role,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(updated.project_id)
    .with_task_id(updated.id);
    let _ = publish_event(conn, &ev).await?;

    if matches!(
        new_status,
        TaskStatus::Done | TaskStatus::Cancelled | TaskStatus::Blocked
    ) {
        metrics().inc_counter("office_tasks_total", &[("result", new_status.as_str())]);
    }

    if status_changed {
        let notif_kind = match new_status {
            TaskStatus::Blocked => Some(NotificationKind::TaskBlocked),
            TaskStatus::Done => Some(NotificationKind::TaskDone),
            _ => None,
        };
        if let Some(kind) = notif_kind {
            if let Some(res) = resolver {
                let _ = fanout_notifications(
                    conn,
                    res,
                    FanoutNotificationInput {
                        workspace_id,
                        project_id: Some(updated.project_id),
                        kind,
                        task_id: Some(updated.id),
                        question_id: None,
                        approval_id: None,
                        imp_id: None,
                        actor: None,
                    },
                )
                .await?;
            } else {
                tracing::warn!(
                    kind = kind.as_str(),
                    task_id = %updated.id,
                    workspace_id = %workspace_id,
                    "office.notification_resolver_missing"
                );
            }
        }
    }

    Ok(updated)
}

/// Добавляет комментарий к задаче и публикует `task.comment_added` (только длина текста).
pub async fn add_task_comment(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    task_id: Uuid,
    content: &str,
    author_id: Option<Uuid>,
) -> Result<TaskComment> {
    let text = content.trim();
    if text.is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Комментарий не может быть пустым",
        ));
    }

    let id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO task_comments (id, task_id, author_id, content, created_at) \
         VALUES ($1, $2, $3, $4, $5) \
         RETURNING {COMMENT_COLUMNS}"
    );
    let comment: TaskComment = sqlx::query_as(&sql)
        .bind(id)
        .bind(task_id)
        .bind(author_id)
        .bind(text)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_TASK_COMMENT_ADDED,
        format!("task_comment:{}:added", comment.id),
        json!({
            "entity_type": "task_comment",
            "entity_id": comment.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "task_id": task_id.to_string(),
            "author_id": author_id.map(|u| u.to_string()),
            "content_length": text.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
    .with_task_id(task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(comment)
}

/// Отменяет задачу:
/// - отклоняет отмену для итоговых статусов (`done`/`cancelled`) с `409 Conflict`;
/// - отменяет активные шаги, активные ходы (`request_cancel`), ожидающие вопросы и подтверждения;
/// - переводит задачу в `cancelled` и публикует `task.status_changed` и `task.cancelled`;
/// - ставит `execution.cancel_run`, если у задачи есть активный прогон `execution_runs`.
pub async fn cancel_task(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
    cancelled_by: Option<Uuid>,
    turn_hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<Task> {
    let lock_sql = format!("SELECT {TASK_COLUMNS} FROM tasks WHERE id = $1 FOR UPDATE");
    let target: Task = sqlx::query_as(&lock_sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Задача не найдена"))?;

    if target.status.is_final() {
        return Err(AppError::conflict(format!(
            "Задача в итоговом статусе {}: отмена запрещена",
            target.status
        )));
    }

    let run = task_run(conn, target.id).await?;
    let now = Utc::now();

    let legacy_steps = load_legacy_task_steps(conn, target.id).await?;
    let step_ids: Vec<Uuid> = legacy_steps.iter().map(|s| s.id).collect();
    for step in &legacy_steps {
        if step.status.is_active() {
            let _ = cancel_step(conn, workspace_id, step, turn_hooks, Some(now)).await?;
        }
    }

    // Дополнительно запрашиваем отмену активных ходов v2 `node_executions`.
    let active_exec_turns: Vec<Uuid> = sqlx::query_scalar(
        "SELECT turn_id FROM node_executions \
         WHERE task_id = $1 AND status = ANY($2) AND turn_id IS NOT NULL",
    )
    .bind(target.id)
    .bind(STEP_ACTIVE_STATUSES)
    .fetch_all(&mut *conn)
    .await?;
    for turn_id in active_exec_turns {
        cancel_turn_if_active(conn, workspace_id, turn_id, turn_hooks, now).await?;
    }

    let _ = cancel_task_questions(conn, target.id).await?;
    let _ = cancel_task_approvals(conn, workspace_id, target.id, &step_ids, Some(now)).await?;

    let previous_status = target.status;
    let update_sql = format!(
        "UPDATE tasks SET status = $2, updated_at = $3 WHERE id = $1 RETURNING {TASK_COLUMNS}"
    );
    let updated: Task = sqlx::query_as(&update_sql)
        .bind(target.id)
        .bind(TASK_CANCELLED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let status_ev = PublishInput::new(
        EVENT_TASK_STATUS_CHANGED,
        format!("task:{}:status:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "task",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": updated.project_id.to_string(),
            "previous_status": previous_status.as_str(),
            "status": TASK_CANCELLED,
            "current_role": updated.current_role,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(updated.project_id)
    .with_task_id(updated.id);
    let _ = publish_event(conn, &status_ev).await?;

    let cancel_ev = PublishInput::new(
        EVENT_TASK_CANCELLED,
        format!("task:{}:cancelled", updated.id),
        json!({
            "entity_type": "task",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": updated.project_id.to_string(),
            "previous_status": previous_status.as_str(),
            "status": TASK_CANCELLED,
            "cancelled_by": cancelled_by.map(|u| u.to_string()),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(updated.project_id)
    .with_task_id(updated.id);
    let _ = publish_event(conn, &cancel_ev).await?;

    metrics().inc_counter("office_tasks_total", &[("result", TASK_CANCELLED)]);

    if let Some(active_run) = run
        && !active_run.finished
    {
        let _ = signal_cancel(conn, workspace_id, updated.id, active_run.id).await?;
    }

    Ok(updated)
}

// --- Операции над legacy `task_steps` (используются вопросами и отменой) ---

/// Создаёт legacy-шаг задачи (`queued`), проверяя лимит шагов и отсутствие активного шага.
#[allow(clippy::too_many_arguments)]
pub async fn create_step(
    conn: &mut PgConnection,
    resolver: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    task: &Task,
    role_key: &str,
    source: &str,
    from_role: Option<&str>,
    input_payload: Value,
    session_id: Option<Uuid>,
    turn_id: Option<Uuid>,
    max_steps: usize,
) -> Result<TaskStep> {
    if !builtin_role_exists(role_key) {
        return Err(AppError::validation(format!(
            "Неизвестная роль офиса: {role_key}"
        )));
    }
    if !STEP_SOURCES.contains(&source) {
        return Err(AppError::validation(format!(
            "Неизвестный источник шага: {source}"
        )));
    }
    if task.status.is_final() {
        return Err(AppError::conflict(format!(
            "Задача в итоговом статусе {}: шаг не создаётся",
            task.status
        )));
    }

    let steps = load_legacy_task_steps(conn, task.id).await?;
    if steps.iter().any(|s| s.status.is_active()) {
        return Err(AppError::conflict_code(
            ERROR_TASK_BUSY,
            "У задачи уже есть активный шаг",
        ));
    }
    if steps.len() >= max_steps {
        let _ = change_task_status(
            conn,
            resolver,
            workspace_id,
            task.id,
            TaskStatus::Blocked,
            None,
        )
        .await?;
        return Err(AppError::conflict_code(
            ERROR_STEP_LIMIT_REACHED,
            format!("Достигнут лимит шагов задачи: {max_steps}"),
        ));
    }

    let next_seq = steps.iter().map(|s| s.seq).max().unwrap_or(0) + 1;
    let id = Uuid::new_v4();
    let now = Utc::now();
    let safe_payload = if input_payload.is_object() {
        input_payload
    } else {
        json!({})
    };

    let sql = format!(
        "INSERT INTO task_steps ( \
            id, task_id, seq, role_key, status, session_id, turn_id, \
            from_role, source, input_payload, started_at, created_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $11) \
         RETURNING {STEP_COLUMNS}"
    );
    let res: std::result::Result<TaskStep, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(task.id)
        .bind(next_seq)
        .bind(role_key)
        .bind(STEP_QUEUED)
        .bind(session_id)
        .bind(turn_id)
        .bind(from_role)
        .bind(source)
        .bind(&safe_payload)
        .bind(now)
        .fetch_one(&mut *conn)
        .await;

    let step = match res {
        Ok(s) => s,
        Err(sqlx::Error::Database(db)) if db.code().as_deref() == Some("23505") => {
            return Err(AppError::conflict_code(
                ERROR_TASK_BUSY,
                "У задачи уже есть активный шаг",
            ));
        }
        Err(err) => return Err(AppError::from(err)),
    };

    let ev = PublishInput::new(
        EVENT_TASK_STEP_STARTED,
        format!("task_step:{}:started", step.id),
        json!({
            "entity_type": "task_step",
            "entity_id": step.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": task.project_id.to_string(),
            "task_id": task.id.to_string(),
            "seq": step.seq,
            "role_key": step.role_key,
            "from_role": step.from_role,
            "source": step.source,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(task.project_id)
    .with_task_id(task.id);
    let _ = publish_event(conn, &ev).await?;

    let _ = change_task_status(
        conn,
        resolver,
        workspace_id,
        task.id,
        TaskStatus::InProgress,
        Some(role_key),
    )
    .await?;

    Ok(step)
}

/// Переводит legacy-шаг из `queued`/`running` в `waiting_human`.
pub async fn wait_step_for_human(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    step_id: Uuid,
    reason: &str,
) -> Result<Option<TaskStep>> {
    let sql = format!("SELECT {STEP_COLUMNS} FROM task_steps WHERE id = $1");
    let Some(step): Option<TaskStep> = sqlx::query_as(&sql)
        .bind(step_id)
        .fetch_optional(&mut *conn)
        .await?
    else {
        return Ok(None);
    };
    if !matches!(step.status, StepStatus::Queued | StepStatus::Running) {
        return Ok(Some(step));
    }
    let updated =
        change_active_step_status(conn, workspace_id, &step, StepStatus::WaitingHuman, reason)
            .await?;
    Ok(Some(updated))
}

/// Возвращает legacy-шаг из `waiting_human` в `running` и задачу из `blocked_on_human` в `in_progress`.
pub async fn resume_step(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    step_id: Uuid,
) -> Result<Option<TaskStep>> {
    let sql = format!("SELECT {STEP_COLUMNS} FROM task_steps WHERE id = $1");
    let Some(step): Option<TaskStep> = sqlx::query_as(&sql)
        .bind(step_id)
        .fetch_optional(&mut *conn)
        .await?
    else {
        return Ok(None);
    };
    if step.status != StepStatus::WaitingHuman {
        return Ok(Some(step));
    }

    let update_sql =
        format!("UPDATE task_steps SET status = $2 WHERE id = $1 RETURNING {STEP_COLUMNS}");
    let updated: TaskStep = sqlx::query_as(&update_sql)
        .bind(step.id)
        .bind(STEP_RUNNING)
        .fetch_one(&mut *conn)
        .await?;

    let task = get_task_by_id(conn, updated.task_id).await?;
    let ev = PublishInput::new(
        EVENT_TASK_STEP_RESUMED,
        format!("task_step:{}:resumed:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "task_step",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": task.project_id.to_string(),
            "task_id": updated.task_id.to_string(),
            "seq": updated.seq,
            "role_key": updated.role_key,
            "previous_status": STEP_WAITING_HUMAN,
            "status": STEP_RUNNING,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(task.project_id)
    .with_task_id(updated.task_id);
    let _ = publish_event(conn, &ev).await?;

    if task.status == TaskStatus::BlockedOnHuman {
        let _ = change_task_status(
            conn,
            None,
            workspace_id,
            task.id,
            TaskStatus::InProgress,
            None,
        )
        .await?;
    }

    Ok(Some(updated))
}

/// Завершает legacy-шаг (`succeeded` / `failed` / `cancelled`) и публикует `task.step_finished`.
pub async fn finish_step(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    step: &TaskStep,
    status: StepStatus,
    error_code: Option<&str>,
    now: Option<DateTime<Utc>>,
) -> Result<TaskStep> {
    if !status.is_final() {
        return Err(AppError::validation(format!(
            "Шаг не может перейти в статус {status}"
        )));
    }
    if step.status.is_final() {
        if step.status == status {
            return Ok(step.clone());
        }
        return Err(AppError::conflict(format!(
            "Шаг уже в итоговом статусе {}",
            step.status
        )));
    }

    let moment = now.unwrap_or_else(Utc::now);
    let update_sql = format!(
        "UPDATE task_steps \
         SET status = $2, finished_at = $3, error_code = $4 \
         WHERE id = $1 \
         RETURNING {STEP_COLUMNS}"
    );
    let updated: TaskStep = sqlx::query_as(&update_sql)
        .bind(step.id)
        .bind(status.as_str())
        .bind(moment)
        .bind(error_code)
        .fetch_one(&mut *conn)
        .await?;

    let task = get_task_by_id(conn, updated.task_id).await?;
    let duration_ms: Option<i64> = updated
        .started_at
        .map(|s| (moment - s).num_milliseconds().max(0));

    let ev = PublishInput::new(
        EVENT_TASK_STEP_FINISHED,
        format!("task_step:{}:finished", updated.id),
        json!({
            "entity_type": "task_step",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": task.project_id.to_string(),
            "task_id": updated.task_id.to_string(),
            "seq": updated.seq,
            "role_key": updated.role_key,
            "status": status.as_str(),
            "error_code": error_code,
            "duration_ms": duration_ms,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(task.project_id)
    .with_task_id(updated.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter(
        "office_task_steps_total",
        &[("role", &updated.role_key), ("result", status.as_str())],
    );
    metrics().observe_histogram(
        "office_step_duration_seconds",
        &[("role", &updated.role_key)],
        duration_ms.unwrap_or(0) as f64 / 1000.0,
    );

    if updated.attempt_id.is_none() && status != StepStatus::Cancelled {
        let _ = signal_advance(conn, workspace_id, updated.task_id).await?;
    }

    Ok(updated)
}

/// Отменяет активный legacy-шаг, его ход, ожидающие вопросы и подтверждения.
pub async fn cancel_step(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    step: &TaskStep,
    turn_hooks: Option<&dyn TurnRuntimeHooks>,
    now: Option<DateTime<Utc>>,
) -> Result<TaskStep> {
    let moment = now.unwrap_or_else(Utc::now);
    if let Some(turn_id) = step.turn_id {
        cancel_turn_if_active(conn, workspace_id, turn_id, turn_hooks, moment).await?;
    }
    finish_step(
        conn,
        workspace_id,
        step,
        StepStatus::Cancelled,
        None,
        Some(moment),
    )
    .await
}

async fn cancel_turn_if_active(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    turn_id: Uuid,
    turn_hooks: Option<&dyn TurnRuntimeHooks>,
    now: DateTime<Utc>,
) -> Result<()> {
    if let Some(turn) = get_turn_opt(conn, turn_id).await?
        && !FINAL_TURN_STATUSES.contains(&turn.status.as_str())
    {
        let _ = request_cancel(conn, &turn, turn_hooks).await?;
    }
    let _ = cancel_pending_turn_questions(conn, turn_id).await?;
    let _ = cancel_pending_turn_approvals(conn, workspace_id, turn_id, Some(now)).await?;
    Ok(())
}

async fn change_active_step_status(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    step: &TaskStep,
    next_status: StepStatus,
    reason: &str,
) -> Result<TaskStep> {
    let update_sql =
        format!("UPDATE task_steps SET status = $2 WHERE id = $1 RETURNING {STEP_COLUMNS}");
    let updated: TaskStep = sqlx::query_as(&update_sql)
        .bind(step.id)
        .bind(next_status.as_str())
        .fetch_one(&mut *conn)
        .await?;

    let task = get_task_by_id(conn, updated.task_id).await?;
    let ev = PublishInput::new(
        EVENT_TASK_STEP_STATUS_CHANGED,
        format!("task_step:{}:status:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "task_step",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": task.project_id.to_string(),
            "task_id": updated.task_id.to_string(),
            "seq": updated.seq,
            "role_key": updated.role_key,
            "previous_status": step.status.as_str(),
            "status": next_status.as_str(),
            "reason": reason,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(task.project_id)
    .with_task_id(updated.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

// --- Реализация `OfficeTaskGitHook` для `berry_tools::TaskGitHook` ---

/// Реализация `berry_tools::TaskGitHook`: персистентные ветки `berry/task-<short8>` и
/// `berry/session-<id>` (для `Direct Pair Mode`), фиксация `git_branch`/`head_commit_sha`
/// и идемпотентное создание/обновление артефакта `pull_request`.
#[derive(Debug, Default, Clone, Copy)]
pub struct OfficeTaskGitHook;

#[async_trait]
impl TaskGitHook for OfficeTaskGitHook {
    async fn resolve_task_branch(
        &self,
        conn: &mut PgConnection,
        session_id: Uuid,
    ) -> Result<Option<String>> {
        let Some(agent_session) = get_session_by_id(conn, session_id).await? else {
            return Ok(None);
        };

        // В параллельной ветке DAG ветка задаётся на `node_executions.git_branch`.
        if let Some(exec_id) = agent_session.node_execution_id {
            let node_branch: Option<Option<String>> =
                sqlx::query_scalar("SELECT git_branch FROM node_executions WHERE id = $1")
                    .bind(exec_id)
                    .fetch_optional(&mut *conn)
                    .await?;
            if let Some(Some(b)) = node_branch {
                let trimmed = b.trim();
                if !trimmed.is_empty() {
                    return Ok(Some(trimmed.to_string()));
                }
            }
        }

        let Some(task_id) = agent_session.task_id else {
            if agent_session.assistant_mode == ASSISTANT_MODE_PAIR {
                return Ok(Some(pair_mode_session_branch(agent_session.id)));
            }
            return Ok(None);
        };

        let existing: Option<Option<String>> =
            sqlx::query_scalar("SELECT git_branch FROM tasks WHERE id = $1")
                .bind(task_id)
                .fetch_optional(&mut *conn)
                .await?;
        let Some(branch_opt) = existing else {
            return Ok(Some(task_branch(task_id, None)));
        };
        if let Some(branch) = branch_opt.filter(|b| !b.trim().is_empty()) {
            return Ok(Some(branch));
        }

        let computed = task_branch(task_id, None);
        sqlx::query("UPDATE tasks SET git_branch = $2, updated_at = $3 WHERE id = $1")
            .bind(task_id)
            .bind(&computed)
            .bind(Utc::now())
            .execute(&mut *conn)
            .await?;
        Ok(Some(computed))
    }

    async fn on_commit_recorded(
        &self,
        conn: &mut PgConnection,
        session_id: Uuid,
        branch: &str,
        commit_sha: &str,
    ) -> Result<()> {
        let Some(agent_session) = get_session_by_id(conn, session_id).await? else {
            return Ok(());
        };
        if let Some(exec_id) = agent_session.node_execution_id {
            sqlx::query(
                "UPDATE node_executions \
                 SET git_branch = COALESCE(git_branch, $2), head_commit_sha = $3 \
                 WHERE id = $1",
            )
            .bind(exec_id)
            .bind(branch)
            .bind(commit_sha)
            .execute(&mut *conn)
            .await?;
        }
        if let Some(task_id) = agent_session.task_id {
            sqlx::query(
                "UPDATE tasks \
                 SET git_branch = $2, head_commit_sha = $3, updated_at = $4 \
                 WHERE id = $1",
            )
            .bind(task_id)
            .bind(branch)
            .bind(commit_sha)
            .bind(Utc::now())
            .execute(&mut *conn)
            .await?;
        }
        Ok(())
    }

    async fn on_pull_request_recorded(
        &self,
        conn: &mut PgConnection,
        pr: &PullRequest,
    ) -> Result<()> {
        let Some(session_id) = pr.session_id else {
            return Ok(());
        };
        let Some(agent_session) = get_session_by_id(conn, session_id).await? else {
            return Ok(());
        };
        let Some(task_id) = agent_session.task_id else {
            return Ok(());
        };
        let task = match get_task(conn, agent_session.workspace_id, task_id).await {
            Ok(t) => t,
            Err(_) => return Ok(()),
        };

        let raw_title = pr.title.trim();
        let title_full = if !raw_title.is_empty() {
            raw_title.to_string()
        } else if let Some(num) = pr.number {
            format!("Pull request #{num}")
        } else {
            "Pull request".to_string()
        };
        let title: String = title_full.chars().take(MAX_ARTIFACT_TITLE_LENGTH).collect();

        let number_label = pr.number.map(|n| format!("#{n}")).unwrap_or_default();
        let location = format!(
            "Pull request {number_label} в {}: {} -> {}",
            pr.repository, pr.head_branch, pr.base_branch
        );
        let url_opt: Option<String> = pr
            .url
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.chars().take(MAX_ARTIFACT_URL_LENGTH).collect());
        let content_opt = if url_opt.is_some() {
            None
        } else {
            Some(location)
        };
        let metadata = json!({
            "provider": pr.provider,
            "repository": pr.repository,
            "number": pr.number,
            "head_branch": pr.head_branch,
            "base_branch": pr.base_branch,
        });

        // Идемпотентное обновление существующего PR-артефакта при повторной публикации.
        if let Some(num) = pr.number {
            let existing =
                find_existing_pr_artifact(conn, task.id, &pr.provider, &pr.repository, num).await?;
            if let Some(existing_id) = existing {
                sqlx::query(
                    "UPDATE artifacts \
                     SET title = $2, content = $3, url = $4, metadata = $5, updated_at = $6 \
                     WHERE id = $1",
                )
                .bind(existing_id)
                .bind(&title)
                .bind(&content_opt)
                .bind(&url_opt)
                .bind(&metadata)
                .bind(Utc::now())
                .execute(&mut *conn)
                .await?;
                return Ok(());
            }
        }

        let _ = create_artifact(
            conn,
            CreateArtifactInput {
                workspace_id: task.workspace_id,
                project_id: task.project_id,
                task_id: task.id,
                step_id: agent_session.step_id,
                node_execution_id: agent_session.node_execution_id,
                kind: ArtifactKind::PullRequest,
                title,
                content: content_opt,
                url: url_opt,
                metadata: Some(metadata),
                now: None,
            },
        )
        .await?;

        Ok(())
    }
}

async fn find_existing_pr_artifact(
    conn: &mut PgConnection,
    task_id: Uuid,
    provider: &str,
    repository: &str,
    number: i32,
) -> Result<Option<Uuid>> {
    let rows: Vec<(Uuid, Value)> = sqlx::query_as(
        "SELECT id, metadata FROM artifacts WHERE task_id = $1 AND kind = 'pull_request'",
    )
    .bind(task_id)
    .fetch_all(&mut *conn)
    .await?;

    for (id, meta) in rows {
        let same_provider = meta.get("provider").and_then(Value::as_str) == Some(provider);
        let same_repo = meta.get("repository").and_then(Value::as_str) == Some(repository);
        let same_num = meta.get("number").and_then(Value::as_i64) == Some(i64::from(number));
        if same_provider && same_repo && same_num {
            return Ok(Some(id));
        }
    }
    Ok(None)
}

// --- Проекция `node_executions` -> `TaskStep`, загрузка связей, handoffs и timeline ---

#[derive(sqlx::FromRow)]
struct ProjectedNodeExecutionRow {
    id: Uuid,
    task_id: Uuid,
    role_key: Option<String>,
    node_type: String,
    status: String,
    source: Option<String>,
    from_role: Option<String>,
    session_id: Option<Uuid>,
    turn_id: Option<Uuid>,
    input_payload: Value,
    error_code: Option<String>,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
}

impl ProjectedNodeExecutionRow {
    fn into_task_step(self, seq: i32) -> TaskStep {
        let status = StepStatus::from_str(&self.status).unwrap_or(StepStatus::Queued);
        TaskStep {
            id: self.id,
            task_id: self.task_id,
            seq,
            role_key: self.role_key.unwrap_or(self.node_type),
            status,
            session_id: self.session_id,
            turn_id: self.turn_id,
            attempt_id: None,
            from_role: self.from_role,
            source: self.source.unwrap_or_else(|| STEP_SOURCE_AGENT.to_string()),
            input_payload: if self.input_payload.is_object() {
                self.input_payload
            } else {
                json!({})
            },
            error_code: self.error_code,
            started_at: self.started_at,
            finished_at: self.finished_at,
            created_at: self.created_at,
        }
    }
}

async fn load_legacy_task_steps(conn: &mut PgConnection, task_id: Uuid) -> Result<Vec<TaskStep>> {
    let sql = format!("SELECT {STEP_COLUMNS} FROM task_steps WHERE task_id = $1 ORDER BY seq ASC");
    let rows: Vec<TaskStep> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

async fn load_task_steps_projected(
    conn: &mut PgConnection,
    task_id: Uuid,
) -> Result<Vec<TaskStep>> {
    let rows: Vec<ProjectedNodeExecutionRow> = sqlx::query_as(
        "SELECT id, task_id, role_key, node_type, status, source, from_role, \
                session_id, turn_id, input_payload, error_code, started_at, finished_at, \
                created_at \
         FROM node_executions \
         WHERE task_id = $1 \
         ORDER BY created_at ASC, id ASC",
    )
    .bind(task_id)
    .fetch_all(&mut *conn)
    .await?;

    if !rows.is_empty() {
        return Ok(rows
            .into_iter()
            .enumerate()
            .map(|(idx, row)| row.into_task_step((idx + 1) as i32))
            .collect());
    }
    load_legacy_task_steps(conn, task_id).await
}

async fn load_active_steps(
    conn: &mut PgConnection,
    task_ids: &[Uuid],
) -> Result<HashMap<Uuid, TaskStep>> {
    if task_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let rows: Vec<ProjectedNodeExecutionRow> = sqlx::query_as(
        "SELECT id, task_id, role_key, node_type, status, source, from_role, \
                session_id, turn_id, input_payload, error_code, started_at, finished_at, \
                created_at \
         FROM node_executions \
         WHERE task_id = ANY($1) AND status = ANY($2) \
         ORDER BY created_at DESC, id DESC",
    )
    .bind(task_ids)
    .bind(STEP_ACTIVE_STATUSES)
    .fetch_all(&mut *conn)
    .await?;

    let mut active: HashMap<Uuid, TaskStep> = HashMap::new();
    for row in rows {
        let tid = row.task_id;
        active.entry(tid).or_insert_with(|| row.into_task_step(1));
    }

    let missing: Vec<Uuid> = task_ids
        .iter()
        .copied()
        .filter(|id| !active.contains_key(id))
        .collect();
    if !missing.is_empty() {
        let sql = format!(
            "SELECT {STEP_COLUMNS} FROM task_steps \
             WHERE task_id = ANY($1) AND status = ANY($2)"
        );
        let legacy: Vec<TaskStep> = sqlx::query_as(&sql)
            .bind(&missing)
            .bind(STEP_ACTIVE_STATUSES)
            .fetch_all(&mut *conn)
            .await?;
        for step in legacy {
            active.entry(step.task_id).or_insert(step);
        }
    }

    Ok(active)
}

async fn load_task_questions(conn: &mut PgConnection, task_id: Uuid) -> Result<Vec<Question>> {
    let sql = format!(
        "SELECT {QUESTION_COLUMNS} FROM questions WHERE task_id = $1 ORDER BY asked_at ASC, id ASC"
    );
    let rows: Vec<Question> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

async fn load_task_comments(conn: &mut PgConnection, task_id: Uuid) -> Result<Vec<TaskComment>> {
    let sql = format!(
        "SELECT {COMMENT_COLUMNS} FROM task_comments WHERE task_id = $1 ORDER BY created_at ASC, id ASC"
    );
    let rows: Vec<TaskComment> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Восстанавливает список передач между ролями по последовательности шагов.
pub fn build_handoffs(steps: &[TaskStep]) -> Vec<HandoffEntry> {
    let mut latest_by_role: HashMap<&str, Uuid> = HashMap::new();
    let mut entries = Vec::new();
    for step in steps {
        if step.source == STEP_SOURCE_AGENT
            && let Some(ref from_role) = step.from_role
            && !from_role.is_empty()
        {
            let from_step_id = latest_by_role.get(from_role.as_str()).copied();
            entries.push(HandoffEntry {
                from_step_id,
                from_role: from_role.clone(),
                to_step_id: step.id,
                to_role: step.role_key.clone(),
                created_at: step.created_at,
            });
        }
        latest_by_role.insert(step.role_key.as_str(), step.id);
    }
    entries
}

/// Строит отсортированный по `(created_at, kind, id)` таймлайн карточки задачи.
pub fn build_timeline(
    steps: &[TaskStep],
    handoffs: &[HandoffEntry],
    questions: &[Question],
    approvals: &[crate::models::Approval],
    artifacts: &[Artifact],
    comments: &[TaskComment],
) -> Vec<TimelineEntry> {
    let mut entries = Vec::with_capacity(
        steps.len()
            + handoffs.len()
            + questions.len()
            + approvals.len()
            + artifacts.len()
            + comments.len(),
    );
    for s in steps {
        entries.push(TimelineEntry {
            kind: TIMELINE_STEP.to_string(),
            id: s.id,
            created_at: s.created_at,
        });
    }
    for h in handoffs {
        entries.push(TimelineEntry {
            kind: TIMELINE_HANDOFF.to_string(),
            id: h.to_step_id,
            created_at: h.created_at,
        });
    }
    for q in questions {
        entries.push(TimelineEntry {
            kind: TIMELINE_QUESTION.to_string(),
            id: q.id,
            created_at: q.asked_at,
        });
    }
    for a in approvals {
        entries.push(TimelineEntry {
            kind: TIMELINE_APPROVAL.to_string(),
            id: a.id,
            created_at: a.requested_at,
        });
    }
    for art in artifacts {
        entries.push(TimelineEntry {
            kind: TIMELINE_ARTIFACT.to_string(),
            id: art.id,
            created_at: art.created_at,
        });
    }
    for c in comments {
        entries.push(TimelineEntry {
            kind: TIMELINE_COMMENT.to_string(),
            id: c.id,
            created_at: c.created_at,
        });
    }
    entries.sort_by(|a, b| {
        a.created_at
            .cmp(&b.created_at)
            .then_with(|| a.kind.cmp(&b.kind))
            .then_with(|| a.id.to_string().cmp(&b.id.to_string()))
    });
    entries
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_task_title_and_status_transitions() {
        assert_eq!(
            validate_task_title("  Fix auth bug  ").unwrap(),
            "Fix auth bug"
        );
        assert!(validate_task_title("   ").is_err());
        assert!(validate_task_title(&"a".repeat(MAX_TASK_TITLE_LENGTH + 1)).is_err());

        assert!(validate_task_transition(TaskStatus::New, TaskStatus::InProgress).is_ok());
        assert!(validate_task_transition(TaskStatus::Blocked, TaskStatus::Cancelled).is_ok());
        assert!(validate_task_transition(TaskStatus::Done, TaskStatus::InProgress).is_err());
        assert!(validate_task_transition(TaskStatus::Cancelled, TaskStatus::InProgress).is_err());
    }

    #[test]
    fn builds_handoffs_and_sorted_timeline() {
        let task_id = Uuid::new_v4();
        let t1 = Utc::now();
        let t2 = t1 + chrono::Duration::seconds(5);
        let s1 = TaskStep {
            id: Uuid::new_v4(),
            task_id,
            seq: 1,
            role_key: "planner".to_string(),
            status: StepStatus::Succeeded,
            session_id: None,
            turn_id: None,
            attempt_id: None,
            from_role: None,
            source: "human".to_string(),
            input_payload: json!({}),
            error_code: None,
            started_at: Some(t1),
            finished_at: Some(t2),
            created_at: t1,
        };
        let s2 = TaskStep {
            id: Uuid::new_v4(),
            task_id,
            seq: 2,
            role_key: "engineer".to_string(),
            status: StepStatus::Running,
            session_id: None,
            turn_id: None,
            attempt_id: None,
            from_role: Some("planner".to_string()),
            source: "agent".to_string(),
            input_payload: json!({"summary": "go"}),
            error_code: None,
            started_at: Some(t2),
            finished_at: None,
            created_at: t2,
        };

        let handoffs = build_handoffs(&[s1.clone(), s2.clone()]);
        assert_eq!(handoffs.len(), 1);
        assert_eq!(handoffs[0].from_step_id, Some(s1.id));
        assert_eq!(handoffs[0].from_role, "planner");
        assert_eq!(handoffs[0].to_step_id, s2.id);
        assert_eq!(handoffs[0].to_role, "engineer");

        let timeline = build_timeline(&[s1, s2], &handoffs, &[], &[], &[], &[]);
        assert_eq!(timeline.len(), 3);
        assert!(timeline[0].created_at <= timeline[1].created_at);
        assert!(timeline[1].created_at <= timeline[2].created_at);
    }
}
