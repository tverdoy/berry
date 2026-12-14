//! Маршруты артефактов офиса: список, просмотр с усечением, редактирование `spec` и ревизии.

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize};
use berry_office::{
    Artifact, ArtifactDetail, ArtifactRevisionView, MAX_ARTIFACT_CONTENT_BYTES, get_artifact,
    get_task_by_id, list_artifact_revisions, list_task_artifacts, to_artifact_detail,
    to_revision_view, update_spec_artifact,
};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/tasks/{task_id}/artifacts` и `/artifacts/{artifact_id}/*`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/tasks/{task_id}/artifacts",
            get(list_task_artifacts_handler),
        )
        .route(
            "/artifacts/{artifact_id}",
            get(get_artifact_handler).patch(update_artifact_handler),
        )
        .route(
            "/artifacts/{artifact_id}/revisions",
            get(list_artifact_revisions_handler),
        )
}

#[derive(Debug, Deserialize)]
struct ArtifactUpdateRequest {
    #[serde(default)]
    content: Option<String>,
    /// Алиас frontend (`ArtifactSurface.tsx`).
    #[serde(default)]
    content_text: Option<String>,
    #[serde(default)]
    title: Option<String>,
}

#[derive(Debug, Deserialize)]
struct RevisionsQuery {
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    offset: Option<i64>,
}

#[derive(Debug, Serialize)]
struct ArtifactItemResponse {
    id: Uuid,
    kind: String,
    title: String,
    content: Option<String>,
    url: Option<String>,
    version: i32,
    metadata: Value,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<Artifact> for ArtifactItemResponse {
    fn from(a: Artifact) -> Self {
        Self {
            id: a.id,
            kind: a.kind.as_str().to_string(),
            title: a.title,
            content: a.content,
            url: a.url,
            version: a.version,
            metadata: a.metadata,
            created_at: a.created_at,
            updated_at: a.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct ArtifactListResponse {
    artifacts: Vec<ArtifactItemResponse>,
}

#[derive(Debug, Serialize)]
struct ArtifactDetailResponse {
    id: Uuid,
    kind: String,
    title: String,
    content: Option<String>,
    url: Option<String>,
    version: i32,
    metadata: Value,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    size: usize,
    size_bytes: usize,
    truncated: bool,
}

impl From<ArtifactDetail> for ArtifactDetailResponse {
    fn from(d: ArtifactDetail) -> Self {
        Self {
            id: d.id,
            kind: d.kind.as_str().to_string(),
            title: d.title,
            content: d.content,
            url: d.url,
            version: d.version,
            metadata: d.metadata,
            created_at: d.created_at,
            updated_at: d.updated_at,
            size: d.size,
            size_bytes: d.size_bytes,
            truncated: d.truncated,
        }
    }
}

#[derive(Debug, Serialize)]
struct ArtifactRevisionListResponse {
    revisions: Vec<ArtifactRevisionView>,
}

async fn resolve_artifact_scope(
    conn: &mut PgConnection,
    artifact_id: Uuid,
) -> berry_core::Result<(Uuid, Option<Uuid>)> {
    let row: Option<(Uuid, Option<Uuid>)> = sqlx::query_as(
        "SELECT a.workspace_id, t.project_id \
         FROM artifacts a \
         LEFT JOIN tasks t ON t.id = a.task_id \
         WHERE a.id = $1",
    )
    .bind(artifact_id)
    .fetch_optional(&mut *conn)
    .await?;
    row.ok_or_else(|| AppError::not_found("Артефакт не найден"))
}

async fn list_task_artifacts_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<ArtifactListResponse>> {
    let artifacts = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let task = get_task_by_id(&mut conn, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            task.workspace_id,
            Action::ArtifactRead,
            Some(task.project_id),
        )
        .await?;
        list_task_artifacts(&mut conn, task.workspace_id, task.id).await
    })
    .await?;

    Ok(Json(ArtifactListResponse {
        artifacts: artifacts
            .into_iter()
            .map(ArtifactItemResponse::from)
            .collect(),
    }))
}

async fn get_artifact_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(artifact_id): ApiPath<Uuid>,
) -> ApiResult<Json<ArtifactDetailResponse>> {
    let max_bytes = state.settings.surface_artifact_max_bytes.max(1);
    let detail = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let (workspace_id, project_id) = resolve_artifact_scope(&mut conn, artifact_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ArtifactRead,
            project_id,
        )
        .await?;
        get_artifact(&mut conn, workspace_id, artifact_id, max_bytes).await
    })
    .await?;
    Ok(Json(ArtifactDetailResponse::from(detail)))
}

async fn update_artifact_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(artifact_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ArtifactUpdateRequest>,
) -> ApiResult<Json<ArtifactDetailResponse>> {
    require_csrf(&actor, &headers)?;
    let content = payload.content.or(payload.content_text).ok_or_else(|| {
        AppError::validation("Необходимо передать поле `content` или `content_text`")
    })?;
    if content.len() > MAX_ARTIFACT_CONTENT_BYTES {
        return Err(AppError::validation(format!(
            "Содержимое артефакта не должно превышать {MAX_ARTIFACT_CONTENT_BYTES} байт"
        ))
        .into());
    }
    let max_bytes = state.settings.surface_artifact_max_bytes.max(1);

    let updated = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let (workspace_id, project_id) = resolve_artifact_scope(&mut tx, artifact_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ArtifactWrite,
            project_id,
        )
        .await?;
        let art = update_spec_artifact(
            &mut tx,
            workspace_id,
            artifact_id,
            &content,
            payload.title.as_deref(),
            Some(actor.user_id),
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(art)
    })
    .await?;

    Ok(Json(ArtifactDetailResponse::from(to_artifact_detail(
        &updated, max_bytes,
    ))))
}

async fn list_artifact_revisions_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(artifact_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<RevisionsQuery>,
) -> ApiResult<Json<ArtifactRevisionListResponse>> {
    let limit = query.limit.unwrap_or(50);
    let offset = query.offset.unwrap_or(0);
    if !(1..=200).contains(&limit) {
        return Err(AppError::validation("limit должен быть в диапазоне 1..=200").into());
    }
    if offset < 0 {
        return Err(AppError::validation("offset должен быть неотрицательным").into());
    }
    let max_bytes = state.settings.surface_artifact_max_bytes.max(1);

    let revisions = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let (workspace_id, project_id) = resolve_artifact_scope(&mut conn, artifact_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ArtifactRead,
            project_id,
        )
        .await?;
        list_artifact_revisions(&mut conn, workspace_id, artifact_id, limit, offset).await
    })
    .await?;

    Ok(Json(ArtifactRevisionListResponse {
        revisions: revisions
            .iter()
            .map(|r| to_revision_view(r, max_bytes))
            .collect(),
    }))
}
