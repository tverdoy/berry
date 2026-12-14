//! Маршруты личных уведомлений участника: список, счётчик непрочитанных и отметка прочтения.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_events::global_head_cursor_conn;
use berry_identity::{Action, AuthActor, policy::authorize};
use berry_office::{
    MAX_NOTIFICATIONS_LIMIT, Notification, list_notifications, mark_all_notifications_read,
    mark_notification_read, unread_count,
};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::extractors::{
    ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

const DEFAULT_NOTIFICATIONS_LIMIT: i64 = 50;

/// Подроутер `/notifications`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/notifications", get(list_notifications_handler))
        .route("/notifications/unread-count", get(unread_count_handler))
        .route(
            "/notifications/{notification_id}/read",
            post(mark_notification_read_handler),
        )
        .route(
            "/notifications/read-all",
            post(mark_all_notifications_read_handler),
        )
}

#[derive(Debug, Deserialize)]
struct NotificationsQuery {
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    offset: Option<i64>,
}

#[derive(Debug, Serialize)]
struct NotificationItemResponse {
    id: Uuid,
    kind: String,
    task_id: Option<Uuid>,
    imp_id: Option<Uuid>,
    created_at: DateTime<Utc>,
    read_at: Option<DateTime<Utc>>,
}

impl From<Notification> for NotificationItemResponse {
    fn from(n: Notification) -> Self {
        Self {
            id: n.id,
            kind: n.kind.as_str().to_string(),
            task_id: n.task_id,
            imp_id: n.imp_id,
            created_at: n.created_at,
            read_at: n.read_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct NotificationListResponse {
    notifications: Vec<NotificationItemResponse>,
    head_cursor: String,
}

#[derive(Debug, Serialize)]
struct UnreadCountResponse {
    unread_count: i64,
    head_cursor: String,
}

#[derive(Debug, Serialize)]
struct ReadAllResponse {
    marked: u64,
}

async fn authorized_workspace_ids(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    action: Action,
) -> berry_core::Result<Vec<Uuid>> {
    let workspace_ids: Vec<Uuid> = sqlx::query_scalar(
        "SELECT workspace_id FROM memberships WHERE user_id = $1 ORDER BY workspace_id ASC",
    )
    .bind(actor.user_id)
    .fetch_all(&mut *conn)
    .await?;
    if workspace_ids.is_empty() {
        return Err(AppError::not_found("Workspace не найден"));
    }
    for &ws_id in &workspace_ids {
        let _ = authorize(pool, conn, actor, ws_id, action, None).await?;
    }
    Ok(workspace_ids)
}

async fn list_notifications_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiQuery(query): ApiQuery<NotificationsQuery>,
) -> ApiResult<Json<NotificationListResponse>> {
    let limit = query.limit.unwrap_or(DEFAULT_NOTIFICATIONS_LIMIT);
    let offset = query.offset.unwrap_or(0);
    if !(1..=MAX_NOTIFICATIONS_LIMIT).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_NOTIFICATIONS_LIMIT}"
        ))
        .into());
    }
    if offset < 0 {
        return Err(AppError::validation("offset должен быть неотрицательным").into());
    }

    let (page, head) = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_ids =
            authorized_workspace_ids(state.db.pool(), &mut conn, &actor, Action::NotificationRead)
                .await?;
        let fetch_cap = limit.saturating_add(offset);
        let mut all: Vec<Notification> = Vec::new();
        for ws_id in workspace_ids {
            let chunk =
                list_notifications(&mut conn, actor.user_id, Some(ws_id), fetch_cap, 0).await?;
            all.extend(chunk);
        }
        all.sort_by_key(|a| std::cmp::Reverse((a.created_at, a.id)));
        let page: Vec<Notification> = all
            .into_iter()
            .skip(offset as usize)
            .take(limit as usize)
            .collect();
        let head = global_head_cursor_conn(&mut conn).await?;
        Ok::<_, AppError>((page, head))
    })
    .await?;

    Ok(Json(NotificationListResponse {
        notifications: page
            .into_iter()
            .map(NotificationItemResponse::from)
            .collect(),
        head_cursor: head.format(),
    }))
}

async fn unread_count_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
) -> ApiResult<Json<UnreadCountResponse>> {
    let (total, head) = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_ids =
            authorized_workspace_ids(state.db.pool(), &mut conn, &actor, Action::NotificationRead)
                .await?;
        let mut total = 0i64;
        for ws_id in workspace_ids {
            total += unread_count(&mut conn, actor.user_id, Some(ws_id)).await?;
        }
        let head = global_head_cursor_conn(&mut conn).await?;
        Ok::<_, AppError>((total, head))
    })
    .await?;

    Ok(Json(UnreadCountResponse {
        unread_count: total,
        head_cursor: head.format(),
    }))
}

async fn mark_notification_read_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(notification_id): ApiPath<Uuid>,
) -> ApiResult<Json<NotificationItemResponse>> {
    require_csrf(&actor, &headers)?;
    let marked = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id: Uuid =
            sqlx::query_scalar("SELECT workspace_id FROM notifications WHERE id = $1")
                .bind(notification_id)
                .fetch_optional(&mut *tx)
                .await?
                .ok_or_else(|| AppError::not_found("Уведомление не найдено"))?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::NotificationWrite,
            None,
        )
        .await?;
        let updated = mark_notification_read(
            &mut tx,
            notification_id,
            actor.user_id,
            Some(workspace_id),
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(updated)
    })
    .await?;

    Ok(Json(NotificationItemResponse::from(marked)))
}

async fn mark_all_notifications_read_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
) -> ApiResult<Json<ReadAllResponse>> {
    require_csrf(&actor, &headers)?;
    let marked = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_ids =
            authorized_workspace_ids(state.db.pool(), &mut tx, &actor, Action::NotificationWrite)
                .await?;
        let count =
            mark_all_notifications_read(&mut tx, actor.user_id, Some(&workspace_ids), None).await?;
        tx.commit().await?;
        Ok::<_, AppError>(count)
    })
    .await?;

    Ok(Json(ReadAllResponse { marked }))
}
