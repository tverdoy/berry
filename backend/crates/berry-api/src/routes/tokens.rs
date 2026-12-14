//! Маршруты Personal Access Tokens: список, выпуск и отзыв (только из браузерной сессии).

use axum::extract::State;
use axum::routing::{delete, get};
use axum::{Json, Router};
use berry_identity::{PatRecord, create_token, list_tokens, revoke_token};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/tokens`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/tokens",
            get(list_tokens_handler).post(create_token_handler),
        )
        .route("/tokens/{token_id}", delete(revoke_token_handler))
}

fn default_scopes() -> Vec<String> {
    vec!["workspaces:read".to_string()]
}

#[derive(Debug, Deserialize)]
struct TokenRequest {
    name: String,
    #[serde(default = "default_scopes")]
    scopes: Vec<String>,
    #[serde(default)]
    expires_in_seconds: Option<i64>,
}

#[derive(Debug, Serialize)]
struct TokenResponse {
    id: Uuid,
    name: String,
    scopes: Vec<String>,
    created_at: DateTime<Utc>,
    expires_at: Option<DateTime<Utc>>,
    revoked_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
}

impl From<PatRecord> for TokenResponse {
    fn from(pat: PatRecord) -> Self {
        Self {
            id: pat.id,
            name: pat.name,
            scopes: pat.scopes,
            created_at: pat.created_at,
            expires_at: pat.expires_at,
            revoked_at: pat.revoked_at,
            last_used_at: pat.last_used_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct TokenIssuedResponse {
    id: Uuid,
    name: String,
    scopes: Vec<String>,
    created_at: DateTime<Utc>,
    expires_at: Option<DateTime<Utc>>,
    revoked_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
    token: String,
}

async fn list_tokens_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
) -> ApiResult<Json<Vec<TokenResponse>>> {
    let mut conn = state.db.pool().acquire().await?;
    let rows = list_tokens(&mut conn, &actor).await?;
    Ok(Json(rows.into_iter().map(TokenResponse::from).collect()))
}

async fn create_token_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<TokenRequest>,
) -> ApiResult<(StatusCode, Json<TokenIssuedResponse>)> {
    require_csrf(&actor, &headers)?;
    let issued = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let res = create_token(
            &mut tx,
            &state.settings,
            &actor,
            &payload.name,
            &payload.scopes,
            payload.expires_in_seconds,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(res)
    })
    .await?;

    Ok((
        StatusCode::CREATED,
        Json(TokenIssuedResponse {
            id: issued.token.id,
            name: issued.token.name,
            scopes: issued.token.scopes,
            created_at: issued.token.created_at,
            expires_at: issued.token.expires_at,
            revoked_at: issued.token.revoked_at,
            last_used_at: issued.token.last_used_at,
            token: issued.raw_token,
        }),
    ))
}

async fn revoke_token_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(token_id): ApiPath<Uuid>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let _ = revoke_token(&mut tx, &actor, token_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
