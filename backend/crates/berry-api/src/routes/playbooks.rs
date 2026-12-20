//! Маршруты шаблонов DAG-плейбуков проекта (`/projects/{project_id}/playbooks`).

use axum::extract::State;
use axum::routing::{get, put};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_office::known_profile_keys;
use berry_workflow::{
    CreatePlaybookInput, ResolvedPlaybook, UpdatePlaybookInput, create_playbook,
    delete_project_playbook, list_project_playbooks, resolved_from_row, upsert_project_playbook,
};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/projects/{project_id}/playbooks`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/projects/{project_id}/playbooks",
            get(list_playbooks_handler).post(create_playbook_handler),
        )
        .route(
            "/projects/{project_id}/playbooks/{slug}",
            put(update_playbook_handler).delete(delete_playbook_handler),
        )
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
struct IncludeDisabledQuery {
    #[serde(default)]
    include_disabled: bool,
}

#[derive(Debug, Deserialize)]
struct PlaybookCreateRequest {
    slug: String,
    name: String,
    #[serde(default)]
    description: String,
    definition: Value,
    #[serde(default = "default_true")]
    enabled: bool,
}

#[derive(Debug, Deserialize)]
struct PlaybookUpdateRequest {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    description: Option<String>,
    #[serde(default)]
    definition: Option<Value>,
    #[serde(default)]
    enabled: Option<bool>,
}

#[derive(Debug, Serialize)]
struct PlaybookItemResponse {
    id: Option<Uuid>,
    slug: String,
    key: String,
    name: String,
    description: String,
    definition: Value,
    is_builtin: bool,
    enabled: bool,
    scope: String,
}

impl From<ResolvedPlaybook> for PlaybookItemResponse {
    fn from(pb: ResolvedPlaybook) -> Self {
        Self {
            id: pb.id,
            key: pb.slug.clone(),
            slug: pb.slug,
            name: pb.name,
            description: pb.description,
            definition: pb.definition,
            is_builtin: pb.is_builtin,
            enabled: pb.enabled,
            scope: pb.scope,
        }
    }
}

async fn list_playbooks_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<IncludeDisabledQuery>,
) -> ApiResult<Json<Vec<PlaybookItemResponse>>> {
    let playbooks = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::WorkflowRead,
            Some(project_id),
        )
        .await?;
        list_project_playbooks(&mut conn, workspace_id, project_id, query.include_disabled).await
    })
    .await?;

    Ok(Json(
        playbooks
            .into_iter()
            .map(PlaybookItemResponse::from)
            .collect(),
    ))
}

async fn create_playbook_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<PlaybookCreateRequest>,
) -> ApiResult<(StatusCode, Json<PlaybookItemResponse>)> {
    require_csrf(&actor, &headers)?;
    let row = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let known_roles = known_profile_keys(&mut tx, workspace_id, project_id).await?;
        let created = create_playbook(
            &mut tx,
            &state.settings,
            CreatePlaybookInput {
                workspace_id,
                project_id: Some(project_id),
                slug: payload.slug,
                name: payload.name,
                description: payload.description,
                definition: payload.definition,
                known_roles,
                enabled: payload.enabled,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;

    Ok((
        StatusCode::CREATED,
        Json(PlaybookItemResponse::from(resolved_from_row(&row))),
    ))
}

async fn update_playbook_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, slug)): ApiPath<(Uuid, String)>,
    ApiJson(payload): ApiJson<PlaybookUpdateRequest>,
) -> ApiResult<Json<PlaybookItemResponse>> {
    require_csrf(&actor, &headers)?;
    let row = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let known_roles = known_profile_keys(&mut tx, workspace_id, project_id).await?;
        let updated = upsert_project_playbook(
            &mut tx,
            &state.settings,
            workspace_id,
            project_id,
            &slug,
            known_roles,
            UpdatePlaybookInput {
                name: payload.name,
                description: payload.description,
                definition: payload.definition,
                enabled: payload.enabled,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(updated)
    })
    .await?;

    Ok(Json(PlaybookItemResponse::from(resolved_from_row(&row))))
}

async fn delete_playbook_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, slug)): ApiPath<(Uuid, String)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        delete_project_playbook(&mut tx, workspace_id, project_id, &slug).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
