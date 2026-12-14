//! Маршруты участников, приглашений и активных сессий workspace.

use axum::extract::State;
use axum::routing::{delete, get, patch};
use axum::{Json, Router};
use berry_identity::{
    InviteRecord, MemberWithUser, Role, WorkspaceSessionRecord, create_invite, list_invites,
    list_members, list_workspace_sessions, remove_member, revoke_invite, revoke_workspace_session,
    update_member_role,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер участников, приглашений и сессий workspace.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/workspaces/{workspace_id}/members",
            get(list_members_handler),
        )
        .route(
            "/workspaces/{workspace_id}/members/{user_id}",
            patch(update_member_role_handler).delete(remove_member_handler),
        )
        .route(
            "/workspaces/{workspace_id}/invites",
            get(list_invites_handler).post(create_invite_handler),
        )
        .route(
            "/workspaces/{workspace_id}/invites/{invite_id}",
            delete(revoke_invite_handler),
        )
        .route(
            "/workspaces/{workspace_id}/sessions",
            get(list_sessions_handler),
        )
        .route(
            "/workspaces/{workspace_id}/sessions/{session_id}",
            delete(revoke_session_handler),
        )
}

#[derive(Debug, Serialize)]
struct MemberResponse {
    user_id: Uuid,
    username: String,
    role: String,
    joined_at: DateTime<Utc>,
}

impl From<MemberWithUser> for MemberResponse {
    fn from(row: MemberWithUser) -> Self {
        Self {
            user_id: row.user_id,
            username: row.username,
            role: row.role,
            joined_at: row.joined_at,
        }
    }
}

#[derive(Debug, Deserialize)]
struct RoleRequest {
    role: String,
}

#[derive(Debug, Deserialize)]
struct InviteRequest {
    #[serde(default = "default_member_role")]
    role: String,
}

fn default_member_role() -> String {
    Role::Member.as_str().to_string()
}

#[derive(Debug, Serialize)]
struct InviteResponse {
    id: Uuid,
    role: String,
    status: String,
    expires_at: DateTime<Utc>,
    created_at: DateTime<Utc>,
}

impl From<InviteRecord> for InviteResponse {
    fn from(inv: InviteRecord) -> Self {
        let status = inv.status().as_str().to_string();
        Self {
            id: inv.id,
            role: inv.role,
            status,
            expires_at: inv.expires_at,
            created_at: inv.created_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct InviteIssuedResponse {
    id: Uuid,
    role: String,
    status: String,
    expires_at: DateTime<Utc>,
    created_at: DateTime<Utc>,
    token: String,
    invite_path: String,
}

async fn list_members_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<MemberResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        list_members(state.db.pool(), &mut conn, &actor, workspace_id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(MemberResponse::from).collect()))
}

async fn update_member_role_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, user_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<RoleRequest>,
) -> ApiResult<Json<MemberResponse>> {
    require_csrf(&actor, &headers)?;
    let new_role: Role = payload.role.parse()?;
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let row = update_member_role(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            user_id,
            new_role,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(row)
    })
    .await?;
    Ok(Json(MemberResponse::from(updated)))
}

async fn remove_member_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, user_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        remove_member(state.db.pool(), &mut tx, &actor, workspace_id, user_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_invites_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<InviteResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        list_invites(state.db.pool(), &mut conn, &actor, workspace_id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(InviteResponse::from).collect()))
}

async fn create_invite_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<InviteRequest>,
) -> ApiResult<(StatusCode, Json<InviteIssuedResponse>)> {
    require_csrf(&actor, &headers)?;
    let role: Role = payload.role.parse()?;
    let issued = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let inv = create_invite(
            state.db.pool(),
            &mut tx,
            &state.settings,
            &actor,
            workspace_id,
            role,
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(inv)
    })
    .await?;
    let status = issued.invite.status().as_str().to_string();
    Ok((
        StatusCode::CREATED,
        Json(InviteIssuedResponse {
            id: issued.invite.id,
            role: issued.invite.role,
            status,
            expires_at: issued.invite.expires_at,
            created_at: issued.invite.created_at,
            token: issued.raw_token,
            invite_path: issued.invite_path,
        }),
    ))
}

async fn revoke_invite_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, invite_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = revoke_invite(state.db.pool(), &mut tx, &actor, workspace_id, invite_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_sessions_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<WorkspaceSessionRecord>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        list_workspace_sessions(state.db.pool(), &mut conn, &actor, workspace_id).await
    })
    .await?;
    Ok(Json(rows))
}

async fn revoke_session_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, session_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        revoke_workspace_session(state.db.pool(), &mut tx, &actor, workspace_id, session_id)
            .await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
