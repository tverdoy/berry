//! Активность workspace: чтение проекции `workspace_activity` с явной пометкой свежести.

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_events::{
    ProjectionEngine, WORKSPACE_ACTIVITY_PROJECTION_NAME, WorkspaceActivityProjection,
    global_head_cursor,
};
use berry_identity::{Action, policy::authorize};
use chrono::{DateTime, Utc};
use serde::Serialize;
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiResult, Authenticated, with_actor_context};
use crate::state::AppState;

/// Подроутер активности workspace.
pub fn router() -> Router<AppState> {
    Router::new().route(
        "/workspaces/{workspace_id}/activity",
        get(workspace_activity_handler),
    )
}

#[derive(Debug, Serialize)]
struct ActivityItem {
    event_type: String,
    event_count: i64,
    last_seq: i64,
    last_occurred_at: DateTime<Utc>,
}

#[derive(Debug, Serialize)]
struct ActivityResponse {
    projection: String,
    consistency: &'static str,
    lag_events: i64,
    head_cursor: String,
    items: Vec<ActivityItem>,
}

async fn workspace_activity_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<ActivityResponse>> {
    let resp = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::EventsRead,
            None,
        )
        .await?;
        drop(conn);

        let engine = ProjectionEngine::new(state.db.clone());
        let lag = engine
            .projection_lag_by_name(WORKSPACE_ACTIVITY_PROJECTION_NAME)
            .await?;
        let head = global_head_cursor(state.db.pool()).await?;
        let ws_key = workspace_id.to_string();
        let rows = WorkspaceActivityProjection::read_state(state.db.pool(), Some(&ws_key)).await?;

        Ok::<_, berry_core::AppError>(ActivityResponse {
            projection: lag.projection,
            consistency: if lag.eventual { "eventual" } else { "current" },
            lag_events: lag.lag_events,
            head_cursor: head.format(),
            items: rows
                .into_iter()
                .map(|row| ActivityItem {
                    event_type: row.event_type,
                    event_count: row.event_count,
                    last_seq: row.last_seq,
                    last_occurred_at: row.last_occurred_at,
                })
                .collect(),
        })
    })
    .await?;

    Ok(Json(resp))
}
