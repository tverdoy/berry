//! Маршруты настроек репозитория проекта, проверки подключения и pull request'ов.

use std::collections::BTreeMap;

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize};
use berry_tools::{
    GIT_PROVIDER_GITHUB, PullRequest, RepositorySettings, SaveRepositoryInput,
    check_repository_connection, decrypt_repository_config, delete_repository, get_repository,
    get_repository_settings, list_pull_requests, save_repository, validate_api_base_url,
    validate_repository_url_dns,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер репозитория и pull request'ов проекта.
pub fn router() -> Router<AppState> {
    let base = "/workspaces/{workspace_id}/projects/{project_id}";
    Router::new()
        .route(
            &format!("{base}/repository"),
            get(get_repository_handler)
                .put(update_repository_handler)
                .delete(delete_repository_handler),
        )
        .route(
            &format!("{base}/repository/check"),
            post(check_repository_handler),
        )
        .route(
            &format!("{base}/pull-requests"),
            get(list_pull_requests_handler),
        )
}

fn default_provider() -> String {
    GIT_PROVIDER_GITHUB.to_string()
}

#[derive(Debug, Deserialize)]
struct RepositoryUpdateRequest {
    #[serde(default = "default_provider")]
    provider: String,
    url: String,
    #[serde(default)]
    api_base_url: Option<String>,
    default_branch: String,
    #[serde(default)]
    token: Option<String>,
    #[serde(default)]
    clear_token: bool,
    #[serde(default)]
    webhook_secret: Option<String>,
    #[serde(default)]
    clear_webhook_secret: bool,
}

#[derive(Debug, Serialize)]
struct RepositoryResponse {
    configured: bool,
    provider: Option<String>,
    url: Option<String>,
    api_base_url: Option<String>,
    default_branch: Option<String>,
    token_mask: Option<String>,
    webhook_secret_mask: Option<String>,
    updated_at: Option<DateTime<Utc>>,
}

impl RepositoryResponse {
    fn from_opt(settings: Option<RepositorySettings>) -> Self {
        match settings {
            None => Self {
                configured: false,
                provider: None,
                url: None,
                api_base_url: None,
                default_branch: None,
                token_mask: None,
                webhook_secret_mask: None,
                updated_at: None,
            },
            Some(s) => Self {
                configured: true,
                provider: Some(s.provider),
                url: Some(s.url),
                api_base_url: s.api_base_url,
                default_branch: Some(s.default_branch),
                token_mask: s.token_mask,
                webhook_secret_mask: s.webhook_secret_mask,
                updated_at: Some(s.updated_at),
            },
        }
    }
}

#[derive(Debug, Serialize)]
struct RepositoryCheckResponse {
    ok: bool,
    provider: String,
    repository: Option<String>,
    default_branch: Option<String>,
    permissions: BTreeMap<String, bool>,
    error_code: Option<String>,
    message: Option<String>,
}

#[derive(Debug, Deserialize)]
struct PullRequestListQuery {
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Serialize)]
struct PullRequestItem {
    id: Uuid,
    session_id: Option<Uuid>,
    turn_id: Option<Uuid>,
    task_id: Option<Uuid>,
    provider: String,
    repository: String,
    number: Option<i32>,
    url: Option<String>,
    title: String,
    head_branch: String,
    base_branch: String,
    status: String,
    ci_status: Option<String>,
    review_summary: Option<Value>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<PullRequest> for PullRequestItem {
    fn from(pr: PullRequest) -> Self {
        Self {
            id: pr.id,
            session_id: pr.session_id,
            turn_id: pr.turn_id,
            task_id: pr.task_id,
            provider: pr.provider,
            repository: pr.repository,
            number: pr.number,
            url: pr.url,
            title: pr.title,
            head_branch: pr.head_branch,
            base_branch: pr.base_branch,
            status: pr.status,
            ci_status: pr.ci_status,
            review_summary: pr.review_summary,
            created_at: pr.created_at,
            updated_at: pr.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct PullRequestListResponse {
    pull_requests: Vec<PullRequestItem>,
}

async fn get_repository_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<RepositoryResponse>> {
    let settings = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RepositoryRead,
            Some(project_id),
        )
        .await?;
        get_repository_settings(&mut conn, project_id).await
    })
    .await?;
    Ok(Json(RepositoryResponse::from_opt(settings)))
}

async fn update_repository_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<RepositoryUpdateRequest>,
) -> ApiResult<Json<RepositoryResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    // Авторизация в коротком соединении и асинхронная DNS/SSRF-валидация URL строго ДО `pool.begin()`.
    with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RepositoryManage,
            Some(project_id),
        )
        .await?;
        Ok::<(), AppError>(())
    })
    .await?;
    validate_repository_url_dns(&payload.url, &state.settings).await?;
    if let Some(ref raw_api_url) = payload.api_base_url
        && !raw_api_url.trim().is_empty()
    {
        let allow_private = state.settings.agent_allow_private_provider_urls
            || state.settings.git_allow_local_repos;
        let _ = validate_api_base_url(
            Some(raw_api_url),
            allow_private,
            state.settings.is_production(),
        )?;
        berry_agent::validate_provider_urls_dns(Some(raw_api_url), None, allow_private).await?;
    }
    let saved = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RepositoryManage,
            Some(project_id),
        )
        .await?;
        let res = save_repository(
            &mut tx,
            &state.settings,
            &keyring,
            workspace_id,
            project_id,
            SaveRepositoryInput {
                provider: payload.provider,
                url: payload.url,
                api_base_url: payload.api_base_url,
                default_branch: payload.default_branch,
                token: payload.token,
                clear_token: payload.clear_token,
                webhook_secret: payload.webhook_secret,
                clear_webhook_secret: payload.clear_webhook_secret,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(res)
    })
    .await?;
    Ok(Json(RepositoryResponse::from_opt(Some(saved))))
}

async fn delete_repository_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RepositoryManage,
            Some(project_id),
        )
        .await?;
        let _ = delete_repository(&mut tx, workspace_id, project_id).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn check_repository_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<RepositoryCheckResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;

    // Чтение конфигурации в короткой DB-сессии; внешний HTTP-вызов выполняется вне транзакции БД.
    let config = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RepositoryManage,
            Some(project_id),
        )
        .await?;
        let row = get_repository(&mut conn, project_id)
            .await?
            .ok_or_else(|| AppError::not_found("Репозиторий проекта не настроен"))?;
        decrypt_repository_config(&row, &keyring)
    })
    .await?;

    let result = check_repository_connection(&config, &state.settings).await;
    Ok(Json(RepositoryCheckResponse {
        ok: result.ok,
        provider: result.provider,
        repository: result.repository,
        default_branch: result.default_branch,
        permissions: result.permissions,
        error_code: result.error_code,
        message: result.message,
    }))
}

async fn list_pull_requests_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiQuery(query): ApiQuery<PullRequestListQuery>,
) -> ApiResult<Json<PullRequestListResponse>> {
    let limit = query.limit.unwrap_or(50);
    if !(1..=200).contains(&limit) {
        return Err(AppError::validation("limit должен быть в диапазоне 1..=200").into());
    }
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RepositoryRead,
            Some(project_id),
        )
        .await?;
        list_pull_requests(&mut conn, project_id, limit).await
    })
    .await?;

    Ok(Json(PullRequestListResponse {
        pull_requests: rows.into_iter().map(PullRequestItem::from).collect(),
    }))
}
