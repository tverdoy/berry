//! Маршруты среды выполнения проекта (`ProjectEnvironment`), сборки образа и frontend-алиас `/projects/{id}/environments`.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_tools::{
    DockerCli, HostGitService, ProjectEnvironment, SidecarConfig, UpsertEnvironmentInput,
    build_environment, get_environment, upsert_environment,
};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер среды выполнения проекта и frontend-алиаса `/projects/{project_id}/environments`.
pub fn router() -> Router<AppState> {
    let base = "/workspaces/{workspace_id}/projects/{project_id}";
    Router::new()
        .route(
            &format!("{base}/environment"),
            get(get_environment_handler).put(update_environment_handler),
        )
        .route(
            &format!("{base}/environment/build"),
            post(build_environment_handler),
        )
        .route(
            "/projects/{project_id}/environments",
            get(list_project_environments_alias_handler),
        )
}

fn default_base_image() -> String {
    "alpine:3.20".to_string()
}

fn default_cpu_limit() -> String {
    "1.0".to_string()
}

fn default_memory_mb() -> i32 {
    1024
}

fn default_disk_quota_mb() -> i32 {
    4096
}

fn default_pids_limit() -> i32 {
    256
}

#[derive(Debug, Deserialize)]
struct EnvironmentUpdateRequest {
    #[serde(default = "default_base_image")]
    base_image: String,
    #[serde(default)]
    dockerfile_path: Option<String>,
    #[serde(default)]
    build_context: Option<String>,
    #[serde(default)]
    setup_commands: Vec<String>,
    #[serde(default)]
    cache_paths: Vec<String>,
    #[serde(default)]
    sidecars: Vec<SidecarConfig>,
    #[serde(default = "default_cpu_limit")]
    cpu_limit: String,
    #[serde(default = "default_memory_mb")]
    memory_mb: i32,
    #[serde(default = "default_disk_quota_mb")]
    disk_quota_mb: i32,
    #[serde(default = "default_pids_limit")]
    pids_limit: i32,
    #[serde(default)]
    allowed_domains: Vec<String>,
}

#[derive(Debug, Serialize)]
struct EnvironmentResponse {
    configured: bool,
    id: Option<Uuid>,
    project_id: Uuid,
    base_image: Option<String>,
    dockerfile_path: Option<String>,
    build_context: Option<String>,
    setup_commands: Vec<String>,
    cache_paths: Vec<String>,
    sidecars: Vec<SidecarConfig>,
    cpu_limit: Option<String>,
    memory_mb: Option<i32>,
    disk_quota_mb: Option<i32>,
    pids_limit: Option<i32>,
    allowed_domains: Vec<String>,
    built_image_tag: Option<String>,
    built_commit_sha: Option<String>,
    build_status: Option<String>,
    build_log: Option<String>,
    approved_by: Option<Uuid>,
    approved_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
}

impl EnvironmentResponse {
    fn from_opt(project_id: Uuid, row: Option<ProjectEnvironment>) -> Self {
        match row {
            None => Self {
                configured: false,
                id: None,
                project_id,
                base_image: None,
                dockerfile_path: None,
                build_context: None,
                setup_commands: Vec::new(),
                cache_paths: Vec::new(),
                sidecars: Vec::new(),
                cpu_limit: None,
                memory_mb: None,
                disk_quota_mb: None,
                pids_limit: None,
                allowed_domains: Vec::new(),
                built_image_tag: None,
                built_commit_sha: None,
                build_status: None,
                build_log: None,
                approved_by: None,
                approved_at: None,
                updated_at: None,
            },
            Some(env) => Self {
                configured: true,
                id: Some(env.id),
                project_id: env.project_id,
                base_image: Some(env.base_image),
                dockerfile_path: env.dockerfile_path,
                build_context: env.build_context,
                setup_commands: env.setup_commands,
                cache_paths: env.cache_paths,
                sidecars: env.sidecars,
                cpu_limit: Some(env.cpu_limit),
                memory_mb: Some(env.memory_mb),
                disk_quota_mb: Some(env.disk_quota_mb),
                pids_limit: Some(env.pids_limit),
                allowed_domains: env.allowed_domains,
                built_image_tag: env.built_image_tag,
                built_commit_sha: env.built_commit_sha,
                build_status: Some(env.build_status),
                build_log: env.build_log,
                approved_by: env.approved_by,
                approved_at: env.approved_at,
                updated_at: Some(env.updated_at),
            },
        }
    }
}

#[derive(Debug, Serialize)]
struct EnvironmentBuildResponse {
    ok: bool,
    build_status: String,
    built_image_tag: Option<String>,
    built_commit_sha: Option<String>,
    build_log: String,
}

#[derive(Debug, Serialize)]
struct ProjectEnvironmentItemResponse {
    id: Uuid,
    name: String,
    base_image: String,
    status: String,
    sidecars: Vec<SidecarConfig>,
    updated_at: DateTime<Utc>,
}

async fn get_environment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<EnvironmentResponse>> {
    let row = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::EnvironmentRead,
            Some(project_id),
        )
        .await?;
        get_environment(&mut conn, project_id).await
    })
    .await?;
    Ok(Json(EnvironmentResponse::from_opt(project_id, row)))
}

async fn update_environment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<EnvironmentUpdateRequest>,
) -> ApiResult<Json<EnvironmentResponse>> {
    require_csrf(&actor, &headers)?;
    let input = UpsertEnvironmentInput {
        base_image: payload.base_image,
        dockerfile_path: payload.dockerfile_path,
        build_context: payload.build_context,
        setup_commands: payload.setup_commands,
        cache_paths: payload.cache_paths,
        sidecars: payload.sidecars,
        cpu_limit: payload.cpu_limit,
        memory_mb: payload.memory_mb,
        disk_quota_mb: payload.disk_quota_mb,
        pids_limit: payload.pids_limit,
        allowed_domains: payload.allowed_domains,
    };

    let row = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::EnvironmentManage,
            Some(project_id),
        )
        .await?;
        let saved = upsert_environment(
            &mut tx,
            workspace_id,
            project_id,
            Some(actor.user_id),
            &input,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(saved)
    })
    .await?;
    Ok(Json(EnvironmentResponse::from_opt(project_id, Some(row))))
}

async fn build_environment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<EnvironmentBuildResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    let docker = DockerCli::from_settings(&state.settings)?;
    let git_service = HostGitService::from_settings(&state.settings, Some(state.db.pool().clone()));

    let result = with_actor_context(&actor, Some(workspace_id), async {
        // Проверка прав в короткой DB-сессии ДО запуска сборки Docker.
        {
            let mut conn = state.db.pool().acquire().await?;
            let _ = authorize(
                state.db.pool(),
                &mut conn,
                &actor,
                workspace_id,
                Action::EnvironmentManage,
                Some(project_id),
            )
            .await?;
        }
        build_environment(
            state.db.pool(),
            &state.settings,
            &keyring,
            &docker,
            Some(&git_service),
            workspace_id,
            project_id,
        )
        .await
    })
    .await?;

    Ok(Json(EnvironmentBuildResponse {
        ok: result.ok,
        build_status: result.build_status,
        built_image_tag: result.built_image_tag,
        built_commit_sha: result.built_commit_sha,
        build_log: result.build_log,
    }))
}

async fn list_project_environments_alias_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<ProjectEnvironmentItemResponse>>> {
    let row = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::EnvironmentRead,
            Some(project_id),
        )
        .await?;
        get_environment(&mut conn, project_id).await
    })
    .await?;

    let items = row
        .into_iter()
        .map(|env| ProjectEnvironmentItemResponse {
            id: env.id,
            name: env
                .built_image_tag
                .unwrap_or_else(|| env.base_image.clone()),
            base_image: env.base_image,
            status: env.build_status,
            sidecars: env.sidecars,
            updated_at: env.updated_at,
        })
        .collect();
    Ok(Json(items))
}
