//! Маршрут реестра поверхностей проекта: `GET /projects/{project_id}/surfaces`.

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_office::{SURFACE_DESCRIPTORS, SurfaceDescriptor};
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiResult, Authenticated, with_actor_context};
use crate::state::AppState;

/// Подроутер `/projects/{project_id}/surfaces`.
pub fn router() -> Router<AppState> {
    Router::new().route(
        "/projects/{project_id}/surfaces",
        get(list_surfaces_handler),
    )
}

async fn list_surfaces_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<&'static SurfaceDescriptor>>> {
    with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::SurfaceRead,
            Some(project_id),
        )
        .await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;

    Ok(Json(SURFACE_DESCRIPTORS.iter().collect()))
}
