//! Вопросы роли и безмодельных узлов `question` человеку (`questions`):
//! создание вопроса, список вопросов проекта, атомарный ответ с фиксацией просрочки
//! в изолированном пуле ДО 409, возобновление durable-хода (`agent.resume_turn`),
//! сигнал `execution.tick`, отмена и массовое истечение просроченных вопросов.

use berry_agent::{
    STREAM_QUESTION_ANSWERED, STREAM_QUESTION_ASKED, TURN_WAITING_HUMAN, append_stream_event,
    enqueue_resume_turn, get_turn_opt, question_answered_data, question_asked_data,
};
use berry_core::{AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Duration, Utc};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::contracts::{
    ERROR_INVALID_ARGUMENTS, ERROR_QUESTION_ALREADY_PENDING, EVENT_QUESTION_ANSWERED,
    EVENT_QUESTION_ASKED, EVENT_QUESTION_CANCELLED, EVENT_QUESTION_EXPIRED, NotificationKind,
    QUESTION_ANSWERED, QUESTION_CANCELLED, QUESTION_EXPIRED, QUESTION_PENDING, QuestionStatus,
    RecipientResolver, STEP_REASON_QUESTION, TaskStatus,
};
use crate::models::Question;
use crate::notifications::{FanoutNotificationInput, fanout_notifications};
use crate::tasks::{change_task_status, resume_step, wait_step_for_human};
use crate::workflow_signals::signal_advance;

/// Максимальное число вопросов проекта за один запрос.
pub const MAX_QUESTIONS_LIMIT: i64 = 200;
/// Размер страницы вопросов по умолчанию.
pub const DEFAULT_QUESTIONS_LIMIT: i64 = 50;

pub(crate) const QUESTION_COLUMNS: &str = "id, workspace_id, project_id, task_id, step_id, \
    node_execution_id, session_id, turn_id, question, context, status, answer, answered_by, \
    asked_at, expires_at, answered_at";

/// Входные параметры создания вопроса человеку (модельный ход или безмодельный узел `question`).
#[derive(Debug, Clone)]
pub struct AskQuestionInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub question: String,
    pub context: Option<String>,
    pub deadline: Option<DateTime<Utc>>,
    pub timeout_seconds: Option<i64>,
    pub now: Option<DateTime<Utc>>,
}

/// Вычисляет срок истечения вопроса с учётом дедлайна хода/узла.
pub fn question_expiry(
    now: DateTime<Utc>,
    timeout_seconds: i64,
    deadline: Option<DateTime<Utc>>,
) -> DateTime<Utc> {
    let expires = now + Duration::seconds(timeout_seconds.max(1));
    match deadline {
        Some(dl) if dl < expires => dl,
        _ => expires,
    }
}

/// Проверяет и очищает текст вопроса.
pub fn validate_question_text(raw: &str) -> Result<String> {
    let text = raw.trim();
    if text.is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Текст вопроса не может быть пустым",
        ));
    }
    Ok(text.to_string())
}

/// Создаёт вопрос человеку для хода/шага или безмодельного узла `node_execution_id`,
/// публикует `question.asked`, записывает потоковое событие (если есть сессия и ход),
/// рассылает уведомления через `RecipientResolver` и переводит шаг/задачу в ожидание человека.
pub async fn ask_question(
    conn: &mut PgConnection,
    settings: &Settings,
    resolver: Option<&dyn RecipientResolver>,
    input: AskQuestionInput,
) -> Result<Question> {
    let text = validate_question_text(&input.question)?;
    let timeout = input
        .timeout_seconds
        .unwrap_or(settings.office_question_timeout_seconds);
    let moment = input.now.unwrap_or_else(Utc::now);
    let expires_at = question_expiry(moment, timeout, input.deadline);
    let clean_context = input
        .context
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    if let Some(step_id) = input.step_id {
        let existing: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM questions WHERE step_id = $1 AND status = $2 LIMIT 1",
        )
        .bind(step_id)
        .bind(QUESTION_PENDING)
        .fetch_optional(&mut *conn)
        .await?;
        if existing.is_some() {
            return Err(AppError::conflict_code(
                ERROR_QUESTION_ALREADY_PENDING,
                "В шаге уже есть ожидающий вопрос",
            ));
        }
    }
    if let Some(node_exec_id) = input.node_execution_id {
        let existing: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM questions WHERE node_execution_id = $1 AND status = $2 LIMIT 1",
        )
        .bind(node_exec_id)
        .bind(QUESTION_PENDING)
        .fetch_optional(&mut *conn)
        .await?;
        if existing.is_some() {
            return Err(AppError::conflict_code(
                ERROR_QUESTION_ALREADY_PENDING,
                "В узле уже есть ожидающий вопрос",
            ));
        }
    }

    let id = Uuid::new_v4();
    let sql = format!(
        "INSERT INTO questions ( \
            id, workspace_id, project_id, task_id, step_id, node_execution_id, \
            session_id, turn_id, question, context, status, asked_at, expires_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) \
         RETURNING {QUESTION_COLUMNS}"
    );
    let res: std::result::Result<Question, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(input.task_id)
        .bind(input.step_id)
        .bind(input.node_execution_id)
        .bind(input.session_id)
        .bind(input.turn_id)
        .bind(&text)
        .bind(&clean_context)
        .bind(QUESTION_PENDING)
        .bind(moment)
        .bind(expires_at)
        .fetch_one(&mut *conn)
        .await;

    let record = match res {
        Ok(r) => r,
        Err(sqlx::Error::Database(db)) if db.code().as_deref() == Some("23505") => {
            return Err(AppError::conflict_code(
                ERROR_QUESTION_ALREADY_PENDING,
                "Уже есть ожидающий вопрос",
            ));
        }
        Err(err) => return Err(AppError::from(err)),
    };

    let ev = PublishInput::new(
        EVENT_QUESTION_ASKED,
        format!("question:{}:asked", record.id),
        json!({
            "entity_type": "question",
            "entity_id": record.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.to_string(),
            "task_id": input.task_id.to_string(),
            "step_id": input.step_id.map(|s| s.to_string()),
            "node_execution_id": input.node_execution_id.map(|n| n.to_string()),
            "session_id": input.session_id.map(|s| s.to_string()),
            "turn_id": input.turn_id.map(|t| t.to_string()),
            "status": QUESTION_PENDING,
            "expires_at": expires_at.to_rfc3339(),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(input.project_id)
    .with_task_id(input.task_id);
    let _ = publish_event(conn, &ev).await?;

    if let (Some(session_id), Some(turn_id)) = (input.session_id, input.turn_id) {
        let stream_step_id = input
            .step_id
            .or(input.node_execution_id)
            .unwrap_or(record.id);
        let _ = append_stream_event(
            conn,
            session_id,
            turn_id,
            STREAM_QUESTION_ASKED,
            question_asked_data(
                record.id,
                turn_id,
                input.task_id,
                stream_step_id,
                &text,
                QUESTION_PENDING,
                &expires_at.to_rfc3339(),
                clean_context.as_deref(),
            ),
        )
        .await?;
    }

    if let Some(res) = resolver {
        let _ = fanout_notifications(
            conn,
            res,
            FanoutNotificationInput {
                workspace_id: input.workspace_id,
                project_id: Some(input.project_id),
                kind: NotificationKind::QuestionAsked,
                task_id: Some(input.task_id),
                question_id: Some(record.id),
                approval_id: None,
                imp_id: None,
                actor: None,
            },
        )
        .await?;
    } else {
        tracing::warn!(
            kind = NotificationKind::QuestionAsked.as_str(),
            task_id = %input.task_id,
            question_id = %record.id,
            workspace_id = %input.workspace_id,
            "office.notification_resolver_missing"
        );
    }

    if let Some(step_id) = input.step_id {
        let _ =
            wait_step_for_human(conn, input.workspace_id, step_id, STEP_REASON_QUESTION).await?;
    }

    let task_status_row: Option<String> =
        sqlx::query_scalar("SELECT status FROM tasks WHERE id = $1")
            .bind(input.task_id)
            .fetch_optional(&mut *conn)
            .await?;
    if let Some(st_raw) = task_status_row
        && let Ok(st) = st_raw.parse::<TaskStatus>()
        && !st.is_final()
        && st != TaskStatus::AwaitingAcceptance
    {
        let _ = change_task_status(
            conn,
            resolver,
            input.workspace_id,
            input.task_id,
            TaskStatus::BlockedOnHuman,
            None,
        )
        .await?;
    }

    Ok(record)
}

/// Загружает вопрос по `id` или возвращает 404.
pub async fn get_question(conn: &mut PgConnection, question_id: Uuid) -> Result<Question> {
    let sql = format!("SELECT {QUESTION_COLUMNS} FROM questions WHERE id = $1");
    let row: Option<Question> = sqlx::query_as(&sql)
        .bind(question_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| AppError::not_found("Вопрос не найден"))
}

/// Возвращает вопросы проекта от свежих к старым с опциональным фильтром статуса и лимитом.
pub async fn list_project_questions(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    status: Option<QuestionStatus>,
    limit: i64,
) -> Result<Vec<Question>> {
    let clamped_limit = limit.clamp(1, MAX_QUESTIONS_LIMIT);
    let rows: Vec<Question> = if let Some(st) = status {
        let sql = format!(
            "SELECT {QUESTION_COLUMNS} FROM questions \
             WHERE workspace_id = $1 AND project_id = $2 AND status = $3 \
             ORDER BY asked_at DESC, id DESC \
             LIMIT $4"
        );
        sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(project_id)
            .bind(st.as_str())
            .bind(clamped_limit)
            .fetch_all(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {QUESTION_COLUMNS} FROM questions \
             WHERE workspace_id = $1 AND project_id = $2 \
             ORDER BY asked_at DESC, id DESC \
             LIMIT $3"
        );
        sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(project_id)
            .bind(clamped_limit)
            .fetch_all(&mut *conn)
            .await?
    };
    Ok(rows)
}

/// Принимает ответ человека на ожидающий вопрос:
/// - при просроченном сроке фиксирует `expired` в изолированной транзакции `isolated_pool`
///   ДО возврата `409 Conflict` (чтобы откат HTTP-транзакции не терял переход);
/// - атомарно переводит `pending -> answered` (`WHERE status = 'pending'`);
/// - публикует `question.answered`, пишет потоковое событие и ставит `agent.resume_turn`;
/// - сигнализирует `execution.tick` для активного прогона задачи и возобновляет legacy-шаг.
pub async fn answer_question(
    conn: &mut PgConnection,
    isolated_pool: Option<&PgPool>,
    question: &Question,
    answer: &str,
    answered_by: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<Question> {
    let text = answer.trim();
    if text.is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Ответ не может быть пустым",
        ));
    }

    let moment = now.unwrap_or_else(Utc::now);
    if question.status == QuestionStatus::Pending && moment >= question.expires_at {
        let expired = expire_question_isolated(conn, isolated_pool, question.id).await?;
        if expired {
            return Err(AppError::conflict("Срок ожидания ответа на вопрос истёк"));
        }
        return Err(AppError::conflict("По вопросу уже дан ответ"));
    }

    let update_sql = format!(
        "UPDATE questions \
         SET status = $2, answer = $3, answered_by = $4, answered_at = $5 \
         WHERE id = $1 AND status = $6 \
         RETURNING {QUESTION_COLUMNS}"
    );
    let updated: Option<Question> = sqlx::query_as(&update_sql)
        .bind(question.id)
        .bind(QUESTION_ANSWERED)
        .bind(text)
        .bind(answered_by)
        .bind(moment)
        .bind(QUESTION_PENDING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(stored) = updated else {
        let existing = get_question(conn, question.id).await?;
        if existing.status == QuestionStatus::Expired {
            return Err(AppError::conflict("Срок ожидания ответа на вопрос истёк"));
        }
        return Err(AppError::conflict("По вопросу уже дан ответ"));
    };

    let wait_seconds = (moment - stored.asked_at)
        .to_std()
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    metrics().inc_counter("office_questions_total", &[("result", QUESTION_ANSWERED)]);
    metrics().observe_histogram("office_question_wait_seconds", &[], wait_seconds);

    let ev = PublishInput::new(
        EVENT_QUESTION_ANSWERED,
        format!("question:{}:answered", stored.id),
        json!({
            "entity_type": "question",
            "entity_id": stored.id.to_string(),
            "workspace_id": stored.workspace_id.to_string(),
            "project_id": stored.project_id.to_string(),
            "task_id": stored.task_id.to_string(),
            "step_id": stored.step_id.map(|s| s.to_string()),
            "node_execution_id": stored.node_execution_id.map(|n| n.to_string()),
            "session_id": stored.session_id.map(|s| s.to_string()),
            "turn_id": stored.turn_id.map(|t| t.to_string()),
            "status": QUESTION_ANSWERED,
            "answered_by": answered_by.map(|u| u.to_string()),
            "answer_length": text.chars().count(),
        }),
    )
    .with_workspace_id(stored.workspace_id)
    .with_project_id(stored.project_id)
    .with_task_id(stored.task_id);
    let _ = publish_event(conn, &ev).await?;

    if let (Some(session_id), Some(turn_id)) = (stored.session_id, stored.turn_id) {
        let stream_step_id = stored
            .step_id
            .or(stored.node_execution_id)
            .unwrap_or(stored.id);
        let answered_by_str = answered_by.map(|u| u.to_string());
        let answered_at_str = moment.to_rfc3339();
        let _ = append_stream_event(
            conn,
            session_id,
            turn_id,
            STREAM_QUESTION_ANSWERED,
            question_answered_data(
                stored.id,
                turn_id,
                stored.task_id,
                stream_step_id,
                text,
                QUESTION_ANSWERED,
                answered_by_str.as_deref(),
                Some(&answered_at_str),
            ),
        )
        .await?;

        if let Some(turn) = get_turn_opt(conn, turn_id).await?
            && turn.status == TURN_WAITING_HUMAN
        {
            let _ =
                enqueue_resume_turn(conn, turn.id, turn.session_id, stored.workspace_id).await?;
        }
    }

    let _ = signal_advance(conn, stored.workspace_id, stored.task_id).await?;
    if let Some(step_id) = stored.step_id {
        let _ = resume_step(conn, stored.workspace_id, step_id).await?;
    }

    Ok(stored)
}

/// Переводит ожидающий вопрос в `expired` и публикует `question.expired`.
pub async fn expire_question(conn: &mut PgConnection, question_id: Uuid) -> Result<Question> {
    let (stored, transitioned) =
        close_question(conn, question_id, QUESTION_EXPIRED, EVENT_QUESTION_EXPIRED).await?;
    if transitioned {
        let wait_seconds = (Utc::now() - stored.asked_at)
            .to_std()
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        metrics().inc_counter("office_questions_total", &[("result", QUESTION_EXPIRED)]);
        metrics().observe_histogram("office_question_wait_seconds", &[], wait_seconds);
    }
    Ok(stored)
}

/// Переводит ожидающий вопрос в `cancelled` и публикует `question.cancelled`.
pub async fn cancel_question(conn: &mut PgConnection, question_id: Uuid) -> Result<Question> {
    let (stored, _) = close_question(
        conn,
        question_id,
        QUESTION_CANCELLED,
        EVENT_QUESTION_CANCELLED,
    )
    .await?;
    Ok(stored)
}

/// Отменяет все ожидающие вопросы конкретного хода (`turn_id`).
pub async fn cancel_pending_turn_questions(conn: &mut PgConnection, turn_id: Uuid) -> Result<u64> {
    let ids: Vec<Uuid> =
        sqlx::query_scalar("SELECT id FROM questions WHERE turn_id = $1 AND status = $2")
            .bind(turn_id)
            .bind(QUESTION_PENDING)
            .fetch_all(&mut *conn)
            .await?;

    let mut cancelled = 0u64;
    for id in ids {
        let (_, changed) =
            close_question(conn, id, QUESTION_CANCELLED, EVENT_QUESTION_CANCELLED).await?;
        if changed {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Отменяет все ожидающие вопросы конкретного `node_execution_id`.
pub async fn cancel_node_questions(
    conn: &mut PgConnection,
    node_execution_id: Uuid,
) -> Result<u64> {
    let ids: Vec<Uuid> =
        sqlx::query_scalar("SELECT id FROM questions WHERE node_execution_id = $1 AND status = $2")
            .bind(node_execution_id)
            .bind(QUESTION_PENDING)
            .fetch_all(&mut *conn)
            .await?;

    let mut cancelled = 0u64;
    for id in ids {
        let (_, changed) =
            close_question(conn, id, QUESTION_CANCELLED, EVENT_QUESTION_CANCELLED).await?;
        if changed {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Отменяет все ожидающие вопросы задачи и публикует `question.cancelled`.
pub async fn cancel_task_questions(conn: &mut PgConnection, task_id: Uuid) -> Result<u64> {
    let ids: Vec<Uuid> =
        sqlx::query_scalar("SELECT id FROM questions WHERE task_id = $1 AND status = $2")
            .bind(task_id)
            .bind(QUESTION_PENDING)
            .fetch_all(&mut *conn)
            .await?;

    let mut cancelled = 0u64;
    for id in ids {
        let (_, changed) =
            close_question(conn, id, QUESTION_CANCELLED, EVENT_QUESTION_CANCELLED).await?;
        if changed {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Протухает все просроченные `pending`-вопросы (`expires_at <= now`),
/// будит приостановленные ходы (`agent.resume_turn`) и сигнализирует `execution.tick`.
pub async fn expire_overdue_questions(
    conn: &mut PgConnection,
    now: Option<DateTime<Utc>>,
) -> Result<Vec<Question>> {
    let moment = now.unwrap_or_else(Utc::now);
    let ids: Vec<Uuid> = sqlx::query_scalar(
        "SELECT id FROM questions \
         WHERE status = $1 AND expires_at <= $2 \
         ORDER BY expires_at ASC, id ASC",
    )
    .bind(QUESTION_PENDING)
    .bind(moment)
    .fetch_all(&mut *conn)
    .await?;

    let mut expired = Vec::with_capacity(ids.len());
    for id in ids {
        let (stored, changed) =
            close_question(conn, id, QUESTION_EXPIRED, EVENT_QUESTION_EXPIRED).await?;
        if !changed {
            continue;
        }
        let wait_seconds = (moment - stored.asked_at)
            .to_std()
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        metrics().inc_counter("office_questions_total", &[("result", QUESTION_EXPIRED)]);
        metrics().observe_histogram("office_question_wait_seconds", &[], wait_seconds);

        if let Some(turn_id) = stored.turn_id
            && let Some(turn) = get_turn_opt(conn, turn_id).await?
            && turn.status == TURN_WAITING_HUMAN
        {
            let _ =
                enqueue_resume_turn(conn, turn.id, turn.session_id, stored.workspace_id).await?;
        }
        let _ = signal_advance(conn, stored.workspace_id, stored.task_id).await?;
        expired.push(stored);
    }
    Ok(expired)
}

async fn expire_question_isolated(
    conn: &mut PgConnection,
    isolated_pool: Option<&PgPool>,
    question_id: Uuid,
) -> Result<bool> {
    if let Some(pool) = isolated_pool {
        let mut tx = pool.begin().await?;
        let exists: Option<Uuid> = sqlx::query_scalar("SELECT id FROM questions WHERE id = $1")
            .bind(question_id)
            .fetch_optional(&mut *tx)
            .await?;
        if exists.is_some() {
            let (stored, changed) = close_question(
                &mut tx,
                question_id,
                QUESTION_EXPIRED,
                EVENT_QUESTION_EXPIRED,
            )
            .await?;
            if changed {
                let wait_seconds = (Utc::now() - stored.asked_at)
                    .to_std()
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0);
                metrics().inc_counter("office_questions_total", &[("result", QUESTION_EXPIRED)]);
                metrics().observe_histogram("office_question_wait_seconds", &[], wait_seconds);

                if let Some(turn_id) = stored.turn_id
                    && let Some(turn) = get_turn_opt(&mut tx, turn_id).await?
                    && turn.status == TURN_WAITING_HUMAN
                {
                    let _ =
                        enqueue_resume_turn(&mut tx, turn.id, turn.session_id, stored.workspace_id)
                            .await?;
                }
                let _ = signal_advance(&mut tx, stored.workspace_id, stored.task_id).await?;
            }
            tx.commit().await?;
            return Ok(stored.status == QuestionStatus::Expired);
        }
        tx.rollback().await?;
    }

    // Fallback для юнит/интеграционных тестов внутри незакоммиченной транзакции.
    let (stored, _) =
        close_question(conn, question_id, QUESTION_EXPIRED, EVENT_QUESTION_EXPIRED).await?;
    Ok(stored.status == QuestionStatus::Expired)
}

async fn close_question(
    conn: &mut PgConnection,
    question_id: Uuid,
    target_status: &str,
    event_type: &str,
) -> Result<(Question, bool)> {
    let sql = format!(
        "UPDATE questions \
         SET status = $2 \
         WHERE id = $1 AND status = $3 \
         RETURNING {QUESTION_COLUMNS}"
    );
    let updated: Option<Question> = sqlx::query_as(&sql)
        .bind(question_id)
        .bind(target_status)
        .bind(QUESTION_PENDING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(stored) = updated else {
        let existing = get_question(conn, question_id).await?;
        return Ok((existing, false));
    };

    let ev = PublishInput::new(
        event_type,
        format!("question:{}:{target_status}", stored.id),
        json!({
            "entity_type": "question",
            "entity_id": stored.id.to_string(),
            "workspace_id": stored.workspace_id.to_string(),
            "project_id": stored.project_id.to_string(),
            "task_id": stored.task_id.to_string(),
            "step_id": stored.step_id.map(|s| s.to_string()),
            "node_execution_id": stored.node_execution_id.map(|n| n.to_string()),
            "session_id": stored.session_id.map(|s| s.to_string()),
            "turn_id": stored.turn_id.map(|t| t.to_string()),
            "status": target_status,
        }),
    )
    .with_workspace_id(stored.workspace_id)
    .with_project_id(stored.project_id)
    .with_task_id(stored.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok((stored, true))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn question_expiry_clamps_to_turn_deadline_and_validates_text() {
        let now = Utc::now();
        let later = now + Duration::seconds(1200);
        let sooner = now + Duration::seconds(60);

        assert_eq!(
            question_expiry(now, 600, None),
            now + Duration::seconds(600)
        );
        assert_eq!(
            question_expiry(now, 600, Some(later)),
            now + Duration::seconds(600)
        );
        assert_eq!(question_expiry(now, 600, Some(sooner)), sooner);

        assert_eq!(
            validate_question_text("  Какой порт?  ").unwrap(),
            "Какой порт?"
        );
        let err = validate_question_text("   ").unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_ARGUMENTS);
    }
}
