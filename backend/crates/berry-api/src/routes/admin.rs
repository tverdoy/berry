//! Системные административные маршруты (строго для суперадминистраторов установки).

use axum::extract::State;
use axum::routing::post;
use axum::{Json, Router};
use berry_identity::deactivate_user;
use http::HeaderMap;
use serde::Serialize;
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context};
use crate::state::AppState;

/// Подроутер `/admin`.
pub fn router() -> Router<AppState> {
    Router::new().route(
        "/admin/users/{user_id}/deactivate",
        post(deactivate_user_handler),
    )
}

#[derive(Debug, Serialize)]
struct DeactivateUserResponse {
    user_id: Uuid,
    username: String,
    is_active: bool,
    sessions_revoked: u64,
    tokens_revoked: u64,
}

async fn deactivate_user_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(user_id): ApiPath<Uuid>,
) -> ApiResult<Json<DeactivateUserResponse>> {
    require_csrf(&actor, &headers)?;
    let result = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let res = deactivate_user(state.db.pool(), &mut tx, &actor, user_id).await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(res)
    })
    .await?;

    Ok(Json(DeactivateUserResponse {
        user_id: result.user_id,
        username: result.username,
        is_active: result.is_active,
        sessions_revoked: result.sessions_revoked,
        tokens_revoked: result.tokens_revoked,
    }))
}
