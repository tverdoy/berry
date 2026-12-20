//! Маршруты DAG-воркфлоу задачи: план, версии, прогон `ExecutionRun`, рестарт, бюджет и live `steering`.

use axum::extract::State;
use axum::routing::{get, post, put};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize};
use berry_office::{get_task_by_id, known_profile_keys};
use berry_workflow::{
    BudgetUpdateInput, MAX_STEERING_CONTENT_CHARS, SaveWorkflowVersionInput, SteeringNoteView,
    WorkflowBudgetResponse, WorkflowPlanResponse, WorkflowRunResponse, WorkflowVersionView,
    build_budget_response, create_steering_note, get_latest_run, get_task_workflow_plan,
    get_task_workflow_run, list_task_steering_notes, restart_task_workflow_run,
    save_workflow_version, start_run_for_version, update_run_budget,
};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, deserialize_double_option, require_csrf,
    with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/tasks/{task_id}/workflow*` и алиас `POST /tasks/{task_id}/steering`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/tasks/{task_id}/workflow", get(get_workflow_plan_handler))
        .route(
            "/tasks/{task_id}/workflow/versions",
            post(create_workflow_version_handler),
        )
        .route(
            "/tasks/{task_id}/workflow/run",
            get(get_workflow_run_handler),
        )
        .route(
            "/tasks/{task_id}/workflow/restart",
            post(restart_workflow_run_handler),
        )
        .route(
            "/tasks/{task_id}/workflow/budget",
            put(update_workflow_budget_handler),
        )
        .route(
            "/tasks/{task_id}/workflow/steering",
            get(list_steering_handler).post(create_steering_handler),
        )
        .route("/tasks/{task_id}/steering", post(create_steering_handler))
}

#[derive(Debug, Deserialize)]
struct VersionCreateRequest {
    definition: Value,
    #[serde(default)]
    summary: Option<String>,
}

#[derive(Debug, Deserialize)]
struct BudgetLimitsRequest {
    #[serde(default, deserialize_with = "deserialize_double_option")]
    cost_usd: Option<Option<f64>>,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    tokens: Option<Option<i64>>,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    max_iterations: Option<Option<i32>>,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    max_rework: Option<Option<i32>>,
}

#[derive(Debug, Deserialize)]
struct BudgetChangeRequest {
    limits: BudgetLimitsRequest,
}

#[derive(Debug, Deserialize)]
struct SteeringCreateRequest {
    #[serde(default)]
    content: Option<String>,
    /// Алиас frontend (`sendTaskSteering` отправляет `{ content, note }`).
    #[serde(default)]
    note: Option<String>,
    #[serde(default)]
    node_execution_id: Option<Uuid>,
}

#[derive(Debug, Serialize)]
struct SteeringListResponse {
    notes: Vec<SteeringNoteView>,
}

async fn get_workflow_plan_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<WorkflowPlanResponse>> {
    let plan = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let task = get_task_by_id(&mut conn, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            task.workspace_id,
            Action::WorkflowRead,
            Some(task.project_id),
        )
        .await?;
        get_task_workflow_plan(&mut conn, task.workspace_id, task.id).await
    })
    .await?;
    Ok(Json(plan))
}

async fn create_workflow_version_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<VersionCreateRequest>,
) -> ApiResult<(StatusCode, Json<WorkflowVersionView>)> {
    require_csrf(&actor, &headers)?;
    let view = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let task = get_task_by_id(&mut tx, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            task.workspace_id,
            Action::WorkflowWrite,
            Some(task.project_id),
        )
        .await?;
        let known_roles = known_profile_keys(&mut tx, task.workspace_id, task.project_id).await?;
        let version = save_workflow_version(
            &mut tx,
            &state.settings,
            Some(state.recipients.as_ref()),
            SaveWorkflowVersionInput {
                workspace_id: task.workspace_id,
                task_id: task.id,
                definition: payload.definition,
                known_roles,
                created_by_step_id: None,
                created_by_execution_id: None,
                created_by_user_id: Some(actor.user_id),
                summary: payload.summary,
                from_approved_playbook: false,
            },
        )
        .await?;
        let _ = start_run_for_version(
            &mut tx,
            &state.settings,
            Some(state.recipients.as_ref()),
            task.workspace_id,
            task.id,
            &version,
            None,
            None,
            "human",
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(WorkflowVersionView::from(&version))
    })
    .await?;

    Ok((StatusCode::CREATED, Json(view)))
}

async fn get_workflow_run_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<WorkflowRunResponse>> {
    let run_resp = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let task = get_task_by_id(&mut conn, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            task.workspace_id,
            Action::WorkflowRead,
            Some(task.project_id),
        )
        .await?;
        get_task_workflow_run(&mut conn, &state.settings, task.workspace_id, task.id).await
    })
    .await?;
    Ok(Json(run_resp))
}

async fn restart_workflow_run_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<(StatusCode, Json<WorkflowRunResponse>)> {
    require_csrf(&actor, &headers)?;
    let resp = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let task = get_task_by_id(&mut tx, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            task.workspace_id,
            Action::WorkflowWrite,
            Some(task.project_id),
        )
        .await?;
        let restarted = restart_task_workflow_run(
            &mut tx,
            &state.settings,
            Some(state.recipients.as_ref()),
            task.workspace_id,
            task.id,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(restarted)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(resp)))
}

async fn update_workflow_budget_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<BudgetChangeRequest>,
) -> ApiResult<Json<WorkflowBudgetResponse>> {
    require_csrf(&actor, &headers)?;
    let uncapping = matches!(payload.limits.cost_usd, Some(None))
        || matches!(payload.limits.tokens, Some(None))
        || matches!(payload.limits.max_iterations, Some(None))
        || matches!(payload.limits.max_rework, Some(None));

    let resp = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let task = get_task_by_id(&mut tx, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            task.workspace_id,
            Action::WorkflowWrite,
            Some(task.project_id),
        )
        .await?;
        if uncapping {
            let _ = authorize(
                state.db.pool(),
                &mut tx,
                &actor,
                task.workspace_id,
                Action::WorkflowBudgetUncap,
                Some(task.project_id),
            )
            .await?;
        }
        let run = get_latest_run(&mut tx, task.workspace_id, task.id).await?;
        let updated = update_run_budget(
            &mut tx,
            &state.settings,
            run.id,
            BudgetUpdateInput {
                cost_usd: payload.limits.cost_usd,
                tokens: payload.limits.tokens,
                max_iterations: payload.limits.max_iterations,
                max_rework: payload.limits.max_rework,
            },
            Some(actor.user_id),
        )
        .await?;
        let out = build_budget_response(&mut tx, &state.settings, &updated).await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(resp))
}

async fn create_steering_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<SteeringCreateRequest>,
) -> ApiResult<(StatusCode, Json<SteeringNoteView>)> {
    require_csrf(&actor, &headers)?;
    let content = payload
        .content
        .or(payload.note)
        .ok_or_else(|| AppError::validation("Необходимо указать текст заметки steering"))?;
    if content.trim().is_empty() || content.chars().count() > MAX_STEERING_CONTENT_CHARS {
        return Err(AppError::validation(format!(
            "Заметка steering должна содержать от 1 до {MAX_STEERING_CONTENT_CHARS} символов"
        ))
        .into());
    }

    let view = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let task = get_task_by_id(&mut tx, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            task.workspace_id,
            Action::TaskWrite,
            Some(task.project_id),
        )
        .await?;
        let note = create_steering_note(
            &mut tx,
            task.workspace_id,
            task.id,
            &content,
            Some(actor.user_id),
            payload.node_execution_id,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(SteeringNoteView::from(&note))
    })
    .await?;

    Ok((StatusCode::CREATED, Json(view)))
}

async fn list_steering_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<SteeringListResponse>> {
    let notes = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let task = get_task_by_id(&mut conn, task_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            task.workspace_id,
            Action::TaskRead,
            Some(task.project_id),
        )
        .await?;
        list_task_steering_notes(&mut conn, task.workspace_id, task.id).await
    })
    .await?;

    Ok(Json(SteeringListResponse {
        notes: notes.iter().map(SteeringNoteView::from).collect(),
    }))
}
