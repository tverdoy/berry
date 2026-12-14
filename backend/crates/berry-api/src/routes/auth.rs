//! Маршруты аутентификации: bootstrap, вход, регистрация по приглашению, профиль, выход, пароль и сессии.

use axum::extract::State;
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use berry_identity::{
    bootstrap_initial_admin, bootstrap_status, change_password, get_public_invite,
    list_workspaces_for_user_id, login, logout, register_with_invite, revoke_own_session,
};
use chrono::{DateTime, Utc};
use http::header::USER_AGENT;
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, PeerAddr, clear_session_cookies, client_ip,
    require_csrf, set_session_cookies, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/auth`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/auth/bootstrap/status", get(get_bootstrap_status))
        .route("/auth/bootstrap", post(post_bootstrap))
        .route("/auth/login", post(post_login))
        .route("/auth/register", post(post_register))
        .route("/auth/invites/{token}", get(get_invite_info))
        .route("/auth/me", get(get_me))
        .route("/auth/logout", post(post_logout))
        .route("/auth/password", post(post_change_password))
        .route("/auth/sessions/{session_id}", delete(delete_own_session))
}

fn default_workspace_name() -> String {
    "Основной workspace".to_string()
}

#[derive(Debug, Deserialize)]
struct BootstrapRequest {
    username: String,
    password: String,
    #[serde(default = "default_workspace_name")]
    workspace_name: String,
}

#[derive(Debug, Deserialize)]
struct LoginRequest {
    username: String,
    password: String,
}

#[derive(Debug, Deserialize)]
struct RegisterRequest {
    invite_token: String,
    username: String,
    password: String,
}

#[derive(Debug, Deserialize)]
struct ChangePasswordRequest {
    current_password: String,
    new_password: String,
}

#[derive(Debug, Serialize)]
struct UserResponse {
    id: Uuid,
    username: String,
}

#[derive(Debug, Serialize)]
struct SessionResponse {
    user: UserResponse,
    csrf_token: String,
}

#[derive(Debug, Serialize)]
struct WorkspaceMembershipResponse {
    workspace_id: Uuid,
    name: String,
    slug: String,
    role: String,
}

#[derive(Debug, Serialize)]
struct MeResponse {
    user: UserResponse,
    csrf_token: Option<String>,
    workspaces: Vec<WorkspaceMembershipResponse>,
}

#[derive(Debug, Serialize)]
struct BootstrapStatusResponse {
    open: bool,
}

#[derive(Debug, Serialize)]
struct InviteInfoResponse {
    workspace_name: String,
    role: String,
    expires_at: DateTime<Utc>,
    status: String,
}

#[derive(Debug, Serialize)]
struct ChangePasswordResponse {
    status: &'static str,
    sessions_revoked: u64,
    tokens_revoked: u64,
}

async fn get_bootstrap_status(
    State(state): State<AppState>,
) -> ApiResult<Json<BootstrapStatusResponse>> {
    let mut conn = state.db.pool().acquire().await?;
    let open = bootstrap_status(&mut conn).await?;
    Ok(Json(BootstrapStatusResponse { open }))
}

async fn post_bootstrap(
    State(state): State<AppState>,
    PeerAddr(peer): PeerAddr,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<BootstrapRequest>,
) -> ApiResult<(StatusCode, HeaderMap, Json<SessionResponse>)> {
    let source = client_ip(&headers, peer, &state.settings);
    let user_agent = headers.get(USER_AGENT).and_then(|v| v.to_str().ok());

    let mut tx = state.db.pool().begin().await?;
    let result = bootstrap_initial_admin(
        &mut tx,
        &state.settings,
        &payload.username,
        &payload.password,
        &payload.workspace_name,
        Some(source.as_str()),
        user_agent,
    )
    .await?;
    tx.commit().await?;

    let mut resp_headers = HeaderMap::new();
    set_session_cookies(
        &mut resp_headers,
        &state.settings,
        &result.raw_session_token,
        &result.session.csrf_token,
    );

    Ok((
        StatusCode::CREATED,
        resp_headers,
        Json(SessionResponse {
            user: UserResponse {
                id: result.user.id,
                username: result.user.username,
            },
            csrf_token: result.session.csrf_token,
        }),
    ))
}

async fn post_login(
    State(state): State<AppState>,
    PeerAddr(peer): PeerAddr,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<LoginRequest>,
) -> ApiResult<(HeaderMap, Json<SessionResponse>)> {
    let source = client_ip(&headers, peer, &state.settings);
    let user_agent = headers.get(USER_AGENT).and_then(|v| v.to_str().ok());

    let result = login(
        state.db.pool(),
        &state.settings,
        &payload.username,
        &payload.password,
        &source,
        user_agent,
    )
    .await?;

    let mut resp_headers = HeaderMap::new();
    set_session_cookies(
        &mut resp_headers,
        &state.settings,
        &result.raw_session_token,
        &result.session.csrf_token,
    );

    Ok((
        resp_headers,
        Json(SessionResponse {
            user: UserResponse {
                id: result.user.id,
                username: result.user.username,
            },
            csrf_token: result.session.csrf_token,
        }),
    ))
}

async fn post_register(
    State(state): State<AppState>,
    PeerAddr(peer): PeerAddr,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<RegisterRequest>,
) -> ApiResult<(StatusCode, HeaderMap, Json<SessionResponse>)> {
    let source = client_ip(&headers, peer, &state.settings);
    let user_agent = headers.get(USER_AGENT).and_then(|v| v.to_str().ok());

    let mut tx = state.db.pool().begin().await?;
    let result = register_with_invite(
        &mut tx,
        &state.settings,
        &payload.invite_token,
        &payload.username,
        &payload.password,
        Some(source.as_str()),
        user_agent,
    )
    .await?;
    tx.commit().await?;

    let mut resp_headers = HeaderMap::new();
    set_session_cookies(
        &mut resp_headers,
        &state.settings,
        &result.raw_session_token,
        &result.session.csrf_token,
    );

    Ok((
        StatusCode::CREATED,
        resp_headers,
        Json(SessionResponse {
            user: UserResponse {
                id: result.user.id,
                username: result.user.username,
            },
            csrf_token: result.session.csrf_token,
        }),
    ))
}

async fn get_invite_info(
    State(state): State<AppState>,
    ApiPath(token): ApiPath<String>,
) -> ApiResult<Json<InviteInfoResponse>> {
    let mut conn = state.db.pool().acquire().await?;
    let info = get_public_invite(&mut conn, &token).await?;
    Ok(Json(InviteInfoResponse {
        workspace_name: info.workspace_name,
        role: info.role,
        expires_at: info.expires_at,
        status: info.status.as_str().to_string(),
    }))
}

async fn get_me(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
) -> ApiResult<Json<MeResponse>> {
    let mut conn = state.db.pool().acquire().await?;
    let workspaces = list_workspaces_for_user_id(&mut conn, actor.user_id).await?;
    Ok(Json(MeResponse {
        user: UserResponse {
            id: actor.user_id,
            username: actor.username,
        },
        csrf_token: actor.csrf_token,
        workspaces: workspaces
            .into_iter()
            .map(|item| WorkspaceMembershipResponse {
                workspace_id: item.workspace.id,
                name: item.workspace.name,
                slug: item.workspace.slug,
                role: item.role.as_str().to_string(),
            })
            .collect(),
    }))
}

async fn post_logout(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
) -> ApiResult<(HeaderMap, Json<Value>)> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        logout(&mut tx, &actor).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;

    let mut resp_headers = HeaderMap::new();
    clear_session_cookies(&mut resp_headers, &state.settings);
    Ok((resp_headers, Json(json!({ "status": "ok" }))))
}

async fn post_change_password(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiJson(payload): ApiJson<ChangePasswordRequest>,
) -> ApiResult<Json<ChangePasswordResponse>> {
    require_csrf(&actor, &headers)?;
    let result = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let res = change_password(
            &mut tx,
            &actor,
            &payload.current_password,
            &payload.new_password,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(res)
    })
    .await?;

    Ok(Json(ChangePasswordResponse {
        status: "ok",
        sessions_revoked: result.sessions_revoked,
        tokens_revoked: result.tokens_revoked,
    }))
}

async fn delete_own_session(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(session_id): ApiPath<Uuid>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        revoke_own_session(&mut tx, &actor, session_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;

    Ok(StatusCode::NO_CONTENT)
}
