//! Маршруты проектов workspace и явных участников закрытых (`restricted`) проектов.

use axum::extract::State;
use axum::routing::{delete, get};
use axum::{Json, Router};
use berry_identity::{
    Project, ProjectMemberWithUser, ProjectVisibility, add_project_member, create_project,
    delete_project, get_project, list_project_members, list_visible_projects,
    remove_project_member, resolve_project_workspace_id, update_project,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер проектов и участников проектов (включая оба пути-алиаса `/projects/{id}/members`).
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/workspaces/{workspace_id}/projects",
            get(list_projects_handler).post(create_project_handler),
        )
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}",
            get(get_project_handler)
                .patch(update_project_handler)
                .delete(delete_project_handler),
        )
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}/members",
            get(list_ws_project_members_handler).post(add_ws_project_member_handler),
        )
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}/members/{user_id}",
            delete(remove_ws_project_member_handler),
        )
        .route(
            "/projects/{project_id}/members",
            get(list_project_members_alias_handler).post(add_project_member_alias_handler),
        )
        .route(
            "/projects/{project_id}/members/{user_id}",
            delete(remove_project_member_alias_handler),
        )
}

fn default_visibility() -> String {
    ProjectVisibility::Workspace.as_str().to_string()
}

#[derive(Debug, Deserialize)]
struct ProjectRequest {
    name: String,
    #[serde(default = "default_visibility")]
    visibility: String,
    #[serde(default)]
    allow_member_acceptance: Option<bool>,
}

#[derive(Debug, Serialize)]
struct ProjectResponse {
    id: Uuid,
    workspace_id: Uuid,
    name: String,
    visibility: String,
    allow_member_acceptance: bool,
    created_at: DateTime<Utc>,
}

impl From<Project> for ProjectResponse {
    fn from(p: Project) -> Self {
        Self {
            id: p.id,
            workspace_id: p.workspace_id,
            name: p.name,
            visibility: p.visibility,
            allow_member_acceptance: p.allow_member_acceptance,
            created_at: p.created_at,
        }
    }
}

#[derive(Debug, Deserialize)]
struct ProjectMemberCreateRequest {
    user_id: Uuid,
}

async fn list_projects_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<ProjectResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        list_visible_projects(state.db.pool(), &mut conn, &actor, workspace_id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(ProjectResponse::from).collect()))
}

async fn create_project_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ProjectRequest>,
) -> ApiResult<(StatusCode, Json<ProjectResponse>)> {
    require_csrf(&actor, &headers)?;
    let visibility: ProjectVisibility = payload.visibility.parse()?;
    let project = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let created = create_project(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            &payload.name,
            visibility,
            payload.allow_member_acceptance.unwrap_or(false),
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(created)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(ProjectResponse::from(project))))
}

async fn get_project_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<ProjectResponse>> {
    let project = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        get_project(state.db.pool(), &mut conn, &actor, workspace_id, project_id).await
    })
    .await?;
    Ok(Json(ProjectResponse::from(project)))
}

async fn update_project_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<ProjectRequest>,
) -> ApiResult<Json<ProjectResponse>> {
    require_csrf(&actor, &headers)?;
    let visibility: ProjectVisibility = payload.visibility.parse()?;
    let project = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let updated = update_project(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            project_id,
            &payload.name,
            visibility,
            payload.allow_member_acceptance,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(updated)
    })
    .await?;
    Ok(Json(ProjectResponse::from(project)))
}

async fn delete_project_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        delete_project(state.db.pool(), &mut tx, &actor, workspace_id, project_id).await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_ws_project_members_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<Vec<ProjectMemberWithUser>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        list_project_members(state.db.pool(), &mut conn, &actor, workspace_id, project_id).await
    })
    .await?;
    Ok(Json(rows))
}

async fn add_ws_project_member_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<ProjectMemberCreateRequest>,
) -> ApiResult<(StatusCode, Json<ProjectMemberWithUser>)> {
    require_csrf(&actor, &headers)?;
    let row = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let added = add_project_member(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            project_id,
            payload.user_id,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(added)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(row)))
}

async fn remove_ws_project_member_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, user_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        remove_project_member(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            project_id,
            user_id,
        )
        .await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_project_members_alias_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<ProjectMemberWithUser>>> {
    let rows = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        list_project_members(state.db.pool(), &mut conn, &actor, workspace_id, project_id).await
    })
    .await?;
    Ok(Json(rows))
}

async fn add_project_member_alias_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ProjectMemberCreateRequest>,
) -> ApiResult<(StatusCode, Json<ProjectMemberWithUser>)> {
    require_csrf(&actor, &headers)?;
    let row = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let added = add_project_member(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            project_id,
            payload.user_id,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, berry_core::AppError>(added)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(row)))
}

async fn remove_project_member_alias_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, user_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        remove_project_member(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            project_id,
            user_id,
        )
        .await?;
        tx.commit().await?;
        Ok::<(), berry_core::AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
