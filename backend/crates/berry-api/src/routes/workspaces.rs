//! Маршруты рабочих пространств (`workspaces`): список, создание, чтение, обновление и удаление.

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_identity::{
    WorkspaceWithRole, create_workspace, delete_workspace, get_workspace, list_user_workspaces,
    update_workspace,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/workspaces`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/workspaces",
            get(list_workspaces_handler).post(create_workspace_handler),
        )
        .route(
            "/workspaces/{workspace_id}",
            get(get_workspace_handler)
                .patch(update_workspace_handler)
                .delete(delete_workspace_handler),
        )
}

#[derive(Debug, Deserialize)]
struct WorkspaceRequest {
    name: String,
}

#[derive(Debug, Serialize)]
struct WorkspaceResponse {
    id: Uuid,
    name: String,
    slug: String,
    role: Option<String>,
    created_at: DateTime<Utc>,
}

fn to_response(item: WorkspaceWithRole) -> WorkspaceResponse {
    WorkspaceResponse {
        id: item.workspace.id,
        name: item.workspace.name,
        slug: item.workspace.slug,
        role: Some(item.role.as_str().to_string()),
        created_at: item.workspace.created_at,
    }
}

async fn list_workspaces_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
) -> ApiResult<Json<Vec<WorkspaceResponse>>> {
    let items = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        list_user_workspaces(state.db.pool(), &mut conn, &actor).await
    })
    .await?;
    Ok(Json(items.into_iter().map(to_response).collect()))
}

async fn create_workspace_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<WorkspaceRequest>,
) -> ApiResult<(StatusCode, Json<WorkspaceResponse>)> {
    require_csrf(&actor, &headers)?;
    let created = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let ws = create_workspace(state.db.pool(), &mut tx, &actor, &payload.name).await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(ws)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(to_response(created))))
}

async fn get_workspace_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<WorkspaceResponse>> {
    let ws = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        get_workspace(state.db.pool(), &mut conn, &actor, workspace_id).await
    })
    .await?;
    Ok(Json(to_response(ws)))
}

async fn update_workspace_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<WorkspaceRequest>,
) -> ApiResult<Json<WorkspaceResponse>> {
    require_csrf(&actor, &headers)?;
    let ws = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let updated = update_workspace(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            &payload.name,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(updated)
    })
    .await?;
    Ok(Json(to_response(ws)))
}

async fn delete_workspace_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        delete_workspace(state.db.pool(), &mut tx, &actor, workspace_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
