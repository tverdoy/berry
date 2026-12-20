//! Маршруты предложений улучшения (IMP): список, карточка, решение, конвертация в задачу и список по задаче.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_coo::{
    DEFAULT_IMPROVEMENTS_LIMIT, ImpDecision, ImpStatus, ImprovementCard, ImprovementListFilter,
    ImprovementSummary, MAX_IMPROVEMENTS_LIMIT, convert_improvement_to_task, decide_improvement,
    get_improvement, list_improvements, list_task_improvements, load_improvement_findings,
};
use berry_core::AppError;
use berry_identity::{
    Action, policy::authorize, resolve_project_workspace_id, visible_project_ids,
};
use berry_office::get_task_by_id;
use http::{HeaderMap, StatusCode};
use serde::Deserialize;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/improvements*` и `/tasks/{task_id}/improvements`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/improvements", get(list_improvements_handler))
        .route("/improvements/{imp_id}", get(get_improvement_handler))
        .route(
            "/improvements/{imp_id}/decision",
            post(decide_improvement_handler),
        )
        .route(
            "/improvements/{imp_id}/convert",
            post(convert_improvement_handler),
        )
        .route(
            "/tasks/{task_id}/improvements",
            get(list_task_improvements_handler),
        )
}

#[derive(Debug, Deserialize)]
struct ImprovementsQuery {
    #[serde(default)]
    project_id: Option<Uuid>,
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    offset: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct ImprovementDecisionRequest {
    decision: String,
    #[serde(default)]
    comment: Option<String>,
}

async fn list_improvements_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiQuery(query): ApiQuery<ImprovementsQuery>,
) -> ApiResult<Json<Vec<ImprovementSummary>>> {
    let limit = query.limit.unwrap_or(DEFAULT_IMPROVEMENTS_LIMIT);
    let offset = query.offset.unwrap_or(0);
    if !(1..=MAX_IMPROVEMENTS_LIMIT).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_IMPROVEMENTS_LIMIT}"
        ))
        .into());
    }
    if offset < 0 {
        return Err(AppError::validation("offset должен быть неотрицательным").into());
    }
    let status: Option<ImpStatus> = match query.status.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };

    let items = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let (workspace_ids, visible_projects) = if let Some(project_id) = query.project_id {
            let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
            let _ = authorize(
                state.db.pool(),
                &mut conn,
                &actor,
                workspace_id,
                Action::ImpRead,
                Some(project_id),
            )
            .await?;
            (vec![workspace_id], None)
        } else {
            let workspace_ids: Vec<Uuid> = sqlx::query_scalar(
                "SELECT workspace_id FROM memberships WHERE user_id = $1 ORDER BY workspace_id ASC",
            )
            .bind(actor.user_id)
            .fetch_all(&mut *conn)
            .await?;
            if workspace_ids.is_empty() {
                return Err(AppError::not_found("Workspace не найден"));
            }

            let mut all_visible: Vec<Uuid> = Vec::new();
            let mut all_unrestricted = true;
            for &ws_id in &workspace_ids {
                let decision = authorize(
                    state.db.pool(),
                    &mut conn,
                    &actor,
                    ws_id,
                    Action::ImpRead,
                    None,
                )
                .await?;
                match visible_project_ids(&mut conn, actor.user_id, ws_id, decision.role).await? {
                    Some(ids) => {
                        all_unrestricted = false;
                        all_visible.extend(ids);
                    }
                    None => {
                        let ws_projects: Vec<Uuid> =
                            sqlx::query_scalar("SELECT id FROM projects WHERE workspace_id = $1")
                                .bind(ws_id)
                                .fetch_all(&mut *conn)
                                .await?;
                        all_visible.extend(ws_projects);
                    }
                }
            }
            let filter_projects = if all_unrestricted {
                None
            } else {
                Some(all_visible)
            };
            (workspace_ids, filter_projects)
        };

        let filter = ImprovementListFilter {
            workspace_ids,
            project_id: query.project_id,
            project_ids: visible_projects,
            status,
            limit: Some(limit),
            offset: Some(offset),
        };
        list_improvements(&mut conn, &filter).await
    })
    .await?;

    Ok(Json(items.iter().map(ImprovementSummary::from).collect()))
}

async fn get_improvement_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(imp_id): ApiPath<Uuid>,
) -> ApiResult<Json<ImprovementCard>> {
    let card = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let improvement = get_improvement(&mut conn, imp_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            improvement.workspace_id,
            Action::ImpRead,
            Some(improvement.project_id),
        )
        .await?;
        let findings = load_improvement_findings(&mut conn, &improvement).await?;
        Ok::<_, AppError>(ImprovementCard::from_parts(&improvement, &findings))
    })
    .await?;
    Ok(Json(card))
}

async fn decide_improvement_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(imp_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ImprovementDecisionRequest>,
) -> ApiResult<Json<ImprovementCard>> {
    require_csrf(&actor, &headers)?;
    if let Some(ref comment) = payload.comment
        && comment.chars().count() > 2000
    {
        return Err(AppError::validation("Комментарий не должен превышать 2000 символов").into());
    }
    let decision: ImpDecision = payload.decision.parse()?;

    let card = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let improvement = get_improvement(&mut tx, imp_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            improvement.workspace_id,
            Action::ImpTriage,
            Some(improvement.project_id),
        )
        .await?;
        let decided = decide_improvement(
            &mut tx,
            &state.settings,
            imp_id,
            decision,
            payload.comment.as_deref(),
            Some(actor.user_id),
            None,
        )
        .await?;
        let findings = load_improvement_findings(&mut tx, &decided).await?;
        tx.commit().await?;
        Ok::<_, AppError>(ImprovementCard::from_parts(&decided, &findings))
    })
    .await?;
    Ok(Json(card))
}

async fn convert_improvement_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(imp_id): ApiPath<Uuid>,
) -> ApiResult<(StatusCode, Json<ImprovementCard>)> {
    require_csrf(&actor, &headers)?;
    let card = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let improvement = get_improvement(&mut tx, imp_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            improvement.workspace_id,
            Action::ImpTriage,
            Some(improvement.project_id),
        )
        .await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            improvement.workspace_id,
            Action::TaskCreate,
            Some(improvement.project_id),
        )
        .await?;
        let (converted, _task) =
            convert_improvement_to_task(&mut tx, imp_id, Some(actor.user_id), None).await?;
        let findings = load_improvement_findings(&mut tx, &converted).await?;
        tx.commit().await?;
        Ok::<_, AppError>(ImprovementCard::from_parts(&converted, &findings))
    })
    .await?;
    Ok((StatusCode::CREATED, Json(card)))
}

async fn list_task_improvements_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<ImprovementSummary>>> {
    let items = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let task = get_task_by_id(&mut conn, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            task.workspace_id,
            Action::ImpRead,
            Some(task.project_id),
        )
        .await?;
        list_task_improvements(&mut conn, task.workspace_id, task.id).await
    })
    .await?;
    Ok(Json(items.iter().map(ImprovementSummary::from).collect()))
}
