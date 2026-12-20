//! Персональные уведомления участникам: создание, веерная рассылка через `RecipientResolver`,
//! выборка, счётчик непрочитанных и отметка прочитанным.
//!
//! При создании каждой записи публикуется событие `notification.created` с `user_id` в payload
//! для персональной доставки по SSE (отметка прочитанным — личное состояние без событий).

use std::collections::HashSet;

use berry_core::{Actor, AppError, Result};
use berry_events::{PublishInput, publish_event};
use chrono::{DateTime, Utc};
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{EVENT_NOTIFICATION_CREATED, NotificationKind, RecipientResolver};
use crate::models::Notification;

/// Верхняя граница выборки уведомлений за один запрос.
pub const MAX_NOTIFICATIONS_LIMIT: i64 = 200;

const NOTIFICATION_COLUMNS: &str = "id, workspace_id, user_id, kind, task_id, question_id, \
    approval_id, imp_id, created_at, read_at";

/// Входные параметры создания одного персонального уведомления.
#[derive(Debug, Clone)]
pub struct CreateNotificationInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub user_id: Uuid,
    pub kind: NotificationKind,
    pub task_id: Option<Uuid>,
    pub question_id: Option<Uuid>,
    pub approval_id: Option<Uuid>,
    pub imp_id: Option<Uuid>,
    pub actor: Option<Actor>,
}

/// Входные параметры веерной рассылки уведомлений участникам проекта.
#[derive(Debug, Clone)]
pub struct FanoutNotificationInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub kind: NotificationKind,
    pub task_id: Option<Uuid>,
    pub question_id: Option<Uuid>,
    pub approval_id: Option<Uuid>,
    pub imp_id: Option<Uuid>,
    pub actor: Option<Actor>,
}

/// Проверяет обязательные ссылки уведомления для данного `kind`.
pub fn validate_notification_links(
    kind: NotificationKind,
    question_id: Option<Uuid>,
    approval_id: Option<Uuid>,
    imp_id: Option<Uuid>,
) -> Result<()> {
    match kind {
        NotificationKind::QuestionAsked if question_id.is_none() => {
            Err(AppError::validation("Уведомление о вопросе требует вопрос"))
        }
        NotificationKind::AcceptanceRequested if approval_id.is_none() => Err(
            AppError::validation("Уведомление о приёмке требует подтверждение"),
        ),
        NotificationKind::ImpProposed if imp_id.is_none() => Err(AppError::validation(
            "Уведомление о предложении улучшения требует предложение",
        )),
        _ => Ok(()),
    }
}

/// Создаёт одно уведомление пользователю и в той же транзакции публикует `notification.created`
/// с `user_id` в payload для персональной доставки в SSE.
pub async fn create_notification(
    conn: &mut PgConnection,
    input: CreateNotificationInput,
) -> Result<Notification> {
    validate_notification_links(
        input.kind,
        input.question_id,
        input.approval_id,
        input.imp_id,
    )?;

    let id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO notifications ( \
            id, workspace_id, user_id, kind, task_id, question_id, approval_id, imp_id, created_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) \
         RETURNING {NOTIFICATION_COLUMNS}"
    );
    let notification: Notification = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.user_id)
        .bind(input.kind.as_str())
        .bind(input.task_id)
        .bind(input.question_id)
        .bind(input.approval_id)
        .bind(input.imp_id)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let mut ev = PublishInput::new(
        EVENT_NOTIFICATION_CREATED,
        format!("notification:{}:created", notification.id),
        json!({
            "entity_type": "notification",
            "entity_id": notification.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.map(|p| p.to_string()),
            "user_id": input.user_id.to_string(),
            "kind": input.kind.as_str(),
            "task_id": input.task_id.map(|t| t.to_string()),
            "question_id": input.question_id.map(|q| q.to_string()),
            "approval_id": input.approval_id.map(|a| a.to_string()),
            "imp_id": input.imp_id.map(|i| i.to_string()),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id_opt(input.project_id)
    .with_task_id_opt(input.task_id);
    if let Some(actor) = input.actor {
        ev = ev.with_actor(actor);
    }
    let _ = publish_event(conn, &ev).await?;

    Ok(notification)
}

/// Разрешает получателей с правом `kind.required_action()` через `RecipientResolver`
/// и создаёт уведомление + `notification.created` каждому уникальному получателю.
pub async fn fanout_notifications(
    conn: &mut PgConnection,
    resolver: &dyn RecipientResolver,
    input: FanoutNotificationInput,
) -> Result<Vec<Notification>> {
    validate_notification_links(
        input.kind,
        input.question_id,
        input.approval_id,
        input.imp_id,
    )?;

    let recipients = resolver
        .resolve_recipients(
            conn,
            input.workspace_id,
            input.project_id,
            input.kind.required_action(),
        )
        .await?;

    let mut seen = HashSet::with_capacity(recipients.len());
    let mut created = Vec::with_capacity(recipients.len());
    for user_id in recipients {
        if !seen.insert(user_id) {
            continue;
        }
        let item = create_notification(
            conn,
            CreateNotificationInput {
                workspace_id: input.workspace_id,
                project_id: input.project_id,
                user_id,
                kind: input.kind,
                task_id: input.task_id,
                question_id: input.question_id,
                approval_id: input.approval_id,
                imp_id: input.imp_id,
                actor: input.actor.clone(),
            },
        )
        .await?;
        created.push(item);
    }
    Ok(created)
}

/// Возвращает личные уведомления пользователя от новых к старым.
pub async fn list_notifications(
    conn: &mut PgConnection,
    user_id: Uuid,
    workspace_id: Option<Uuid>,
    limit: i64,
    offset: i64,
) -> Result<Vec<Notification>> {
    let clamped_limit = limit.clamp(1, MAX_NOTIFICATIONS_LIMIT);
    let clamped_offset = offset.max(0);

    let rows: Vec<Notification> = if let Some(ws_id) = workspace_id {
        let sql = format!(
            "SELECT {NOTIFICATION_COLUMNS} FROM notifications \
             WHERE user_id = $1 AND workspace_id = $2 \
             ORDER BY created_at DESC, id DESC \
             LIMIT $3 OFFSET $4"
        );
        sqlx::query_as(&sql)
            .bind(user_id)
            .bind(ws_id)
            .bind(clamped_limit)
            .bind(clamped_offset)
            .fetch_all(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {NOTIFICATION_COLUMNS} FROM notifications \
             WHERE user_id = $1 \
             ORDER BY created_at DESC, id DESC \
             LIMIT $2 OFFSET $3"
        );
        sqlx::query_as(&sql)
            .bind(user_id)
            .bind(clamped_limit)
            .bind(clamped_offset)
            .fetch_all(&mut *conn)
            .await?
    };

    Ok(rows)
}

/// Возвращает количество непрочитанных уведомлений пользователя.
pub async fn unread_count(
    conn: &mut PgConnection,
    user_id: Uuid,
    workspace_id: Option<Uuid>,
) -> Result<i64> {
    let count: i64 = if let Some(ws_id) = workspace_id {
        sqlx::query_scalar(
            "SELECT COUNT(*)::bigint FROM notifications \
             WHERE user_id = $1 AND workspace_id = $2 AND read_at IS NULL",
        )
        .bind(user_id)
        .bind(ws_id)
        .fetch_one(&mut *conn)
        .await?
    } else {
        sqlx::query_scalar(
            "SELECT COUNT(*)::bigint FROM notifications \
             WHERE user_id = $1 AND read_at IS NULL",
        )
        .bind(user_id)
        .fetch_one(&mut *conn)
        .await?
    };
    Ok(count)
}

/// Отмечает своё уведомление прочитанным (чужие уведомления дают 404, событий не публикует).
pub async fn mark_notification_read(
    conn: &mut PgConnection,
    notification_id: Uuid,
    user_id: Uuid,
    workspace_id: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<Notification> {
    let moment = now.unwrap_or_else(Utc::now);
    let updated: Option<Notification> = if let Some(ws_id) = workspace_id {
        let sql = format!(
            "UPDATE notifications \
             SET read_at = COALESCE(read_at, $1) \
             WHERE id = $2 AND user_id = $3 AND workspace_id = $4 \
             RETURNING {NOTIFICATION_COLUMNS}"
        );
        sqlx::query_as(&sql)
            .bind(moment)
            .bind(notification_id)
            .bind(user_id)
            .bind(ws_id)
            .fetch_optional(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "UPDATE notifications \
             SET read_at = COALESCE(read_at, $1) \
             WHERE id = $2 AND user_id = $3 \
             RETURNING {NOTIFICATION_COLUMNS}"
        );
        sqlx::query_as(&sql)
            .bind(moment)
            .bind(notification_id)
            .bind(user_id)
            .fetch_optional(&mut *conn)
            .await?
    };

    updated.ok_or_else(|| AppError::not_found("Уведомление не найдено"))
}

/// Отмечает все непрочитанные уведомления пользователя прочитанными (событий не публикует).
pub async fn mark_all_notifications_read(
    conn: &mut PgConnection,
    user_id: Uuid,
    workspace_ids: Option<&[Uuid]>,
    now: Option<DateTime<Utc>>,
) -> Result<u64> {
    let moment = now.unwrap_or_else(Utc::now);
    let res = match workspace_ids {
        Some([]) => return Ok(0),
        Some(ws_ids) => {
            sqlx::query(
                "UPDATE notifications \
                 SET read_at = $1 \
                 WHERE user_id = $2 AND read_at IS NULL AND workspace_id = ANY($3)",
            )
            .bind(moment)
            .bind(user_id)
            .bind(ws_ids)
            .execute(&mut *conn)
            .await?
        }
        None => {
            sqlx::query(
                "UPDATE notifications \
                 SET read_at = $1 \
                 WHERE user_id = $2 AND read_at IS NULL",
            )
            .bind(moment)
            .bind(user_id)
            .execute(&mut *conn)
            .await?
        }
    };
    Ok(res.rows_affected())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_required_notification_links() {
        let id = Uuid::new_v4();
        assert!(
            validate_notification_links(NotificationKind::QuestionAsked, None, None, None).is_err()
        );
        assert!(
            validate_notification_links(NotificationKind::QuestionAsked, Some(id), None, None)
                .is_ok()
        );
        assert!(
            validate_notification_links(NotificationKind::AcceptanceRequested, None, None, None)
                .is_err()
        );
        assert!(
            validate_notification_links(
                NotificationKind::AcceptanceRequested,
                None,
                Some(id),
                None
            )
            .is_ok()
        );
        assert!(
            validate_notification_links(NotificationKind::ImpProposed, None, None, None).is_err()
        );
        assert!(
            validate_notification_links(NotificationKind::ImpProposed, None, None, Some(id))
                .is_ok()
        );
        assert!(validate_notification_links(NotificationKind::TaskDone, None, None, None).is_ok());
        assert!(
            validate_notification_links(NotificationKind::TaskBlocked, None, None, None).is_ok()
        );
        assert!(
            validate_notification_links(NotificationKind::ApprovalRequested, None, None, None)
                .is_ok()
        );
    }
}
