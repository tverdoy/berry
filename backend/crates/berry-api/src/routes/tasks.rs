//! Маршруты задач и шагов офиса: доска, карточка, комментарии, отмена и запуск шага/плейбука.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_events::global_head_cursor_conn;
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_office::{
    Approval, Artifact, CreateTaskInput, HandoffEntry, Question, Task, TaskCard, TaskComment,
    TaskStep, TaskSummary, TimelineEntry, add_task_comment, cancel_task, create_task, get_task,
    get_task_by_id, get_task_card, known_profile_keys, list_project_tasks, resolve_profile,
};
use berry_workflow::{
    CreateRunInput, NodeExecution, SaveWorkflowVersionInput, create_run, find_active_run,
    list_run_executions, resolve_playbook, save_workflow_version, single_role_plan_definition,
};
use chrono::{DateTime, Utc};
use http::header::HeaderName;
use http::{HeaderMap, HeaderValue, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::middleware::HEAD_CURSOR_HEADER;
use crate::state::AppState;

/// Подроутер задач `/projects/{project_id}/tasks` и `/tasks/{task_id}/*`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/projects/{project_id}/tasks",
            get(list_project_tasks_handler).post(create_project_task_handler),
        )
        .route("/tasks/{task_id}", get(get_task_card_handler))
        .route("/tasks/{task_id}/comments", post(add_task_comment_handler))
        .route("/tasks/{task_id}/cancel", post(cancel_task_handler))
        .route("/tasks/{task_id}/steps", post(start_task_step_handler))
}

#[derive(Debug, Deserialize)]
struct TaskCreateRequest {
    title: String,
    #[serde(default)]
    description: String,
    #[serde(default)]
    playbook_slug: Option<String>,
    /// Алиас frontend (`BoardSurface.tsx`): принимает slug или UUID плейбука.
    #[serde(default)]
    playbook_id: Option<String>,
}

#[derive(Debug, Deserialize)]
struct TaskCommentRequest {
    content: String,
}

#[derive(Debug, Deserialize)]
struct TaskStepRequest {
    #[serde(default)]
    role_key: Option<String>,
    #[serde(default)]
    playbook_slug: Option<String>,
    #[serde(default)]
    playbook_id: Option<String>,
    #[serde(default)]
    input_payload: Option<Value>,
}

#[derive(Debug, Serialize)]
struct TaskResponse {
    id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
    title: String,
    description: String,
    status: String,
    current_role: Option<String>,
    created_by: Option<Uuid>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<Task> for TaskResponse {
    fn from(t: Task) -> Self {
        Self {
            id: t.id,
            workspace_id: t.workspace_id,
            project_id: t.project_id,
            title: t.title,
            description: t.description,
            status: t.status.as_str().to_string(),
            current_role: t.current_role,
            created_by: t.created_by,
            created_at: t.created_at,
            updated_at: t.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct ActiveStepResponse {
    id: Uuid,
    seq: i32,
    role_key: String,
    status: String,
}

#[derive(Debug, Serialize)]
struct TaskSummaryResponse {
    id: Uuid,
    title: String,
    status: String,
    current_role: Option<String>,
    active_step: Option<ActiveStepResponse>,
    updated_at: DateTime<Utc>,
}

impl From<TaskSummary> for TaskSummaryResponse {
    fn from(s: TaskSummary) -> Self {
        Self {
            id: s.id,
            title: s.title,
            status: s.status.as_str().to_string(),
            current_role: s.current_role,
            active_step: s.active_step.map(|st| ActiveStepResponse {
                id: st.id,
                seq: st.seq,
                role_key: st.role_key,
                status: st.status.as_str().to_string(),
            }),
            updated_at: s.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct StepResponse {
    id: Uuid,
    seq: i32,
    role_key: String,
    status: String,
    source: String,
    from_role: Option<String>,
    session_id: Option<Uuid>,
    turn_id: Option<Uuid>,
    input_payload: Value,
    error_code: Option<String>,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
}

impl From<TaskStep> for StepResponse {
    fn from(st: TaskStep) -> Self {
        Self {
            id: st.id,
            seq: st.seq,
            role_key: st.role_key,
            status: st.status.as_str().to_string(),
            source: st.source,
            from_role: st.from_role,
            session_id: st.session_id,
            turn_id: st.turn_id,
            input_payload: st.input_payload,
            error_code: st.error_code,
            started_at: st.started_at,
            finished_at: st.finished_at,
            created_at: st.created_at,
        }
    }
}

fn node_execution_as_step(exec: NodeExecution, seq: i32) -> StepResponse {
    StepResponse {
        id: exec.id,
        seq,
        role_key: exec
            .role_key
            .unwrap_or_else(|| exec.node_type.as_str().to_string()),
        status: exec.status.as_str().to_string(),
        source: exec.source,
        from_role: exec.from_role,
        session_id: exec.session_id,
        turn_id: exec.turn_id,
        input_payload: exec.input_payload,
        error_code: exec.error_code,
        started_at: exec.started_at,
        finished_at: exec.finished_at,
        created_at: exec.created_at,
    }
}

#[derive(Debug, Serialize)]
struct CardQuestionResponse {
    id: Uuid,
    status: String,
    question: String,
    context: Option<String>,
    answer: Option<String>,
    answered_by: Option<Uuid>,
    asked_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    answered_at: Option<DateTime<Utc>>,
}

impl From<Question> for CardQuestionResponse {
    fn from(q: Question) -> Self {
        Self {
            id: q.id,
            status: q.status.as_str().to_string(),
            question: q.question,
            context: q.context,
            answer: q.answer,
            answered_by: q.answered_by,
            asked_at: q.asked_at,
            expires_at: q.expires_at,
            answered_at: q.answered_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct CardApprovalResponse {
    id: Uuid,
    kind: String,
    status: String,
    tool_name: Option<String>,
    summary: Option<String>,
    task_id: Option<Uuid>,
    step_id: Option<Uuid>,
    requested_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    decided_at: Option<DateTime<Utc>>,
    decided_by: Option<Uuid>,
    comment: Option<String>,
}

impl From<Approval> for CardApprovalResponse {
    fn from(a: Approval) -> Self {
        Self {
            id: a.id,
            kind: a.kind.as_str().to_string(),
            status: a.status.as_str().to_string(),
            tool_name: a.tool_name,
            summary: a.summary,
            task_id: a.task_id,
            step_id: a.step_id,
            requested_at: a.requested_at,
            expires_at: a.expires_at,
            decided_at: a.decided_at,
            decided_by: a.decided_by,
            comment: a.comment,
        }
    }
}

#[derive(Debug, Serialize)]
struct CardArtifactResponse {
    id: Uuid,
    kind: String,
    title: String,
    content: Option<String>,
    url: Option<String>,
    metadata: Value,
    version: i32,
    node_execution_id: Option<Uuid>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<Artifact> for CardArtifactResponse {
    fn from(a: Artifact) -> Self {
        Self {
            id: a.id,
            kind: a.kind.as_str().to_string(),
            title: a.title,
            content: a.content,
            url: a.url,
            metadata: a.metadata,
            version: a.version,
            node_execution_id: a.node_execution_id,
            created_at: a.created_at,
            updated_at: a.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct CommentResponse {
    id: Uuid,
    author_id: Option<Uuid>,
    content: String,
    created_at: DateTime<Utc>,
}

impl From<TaskComment> for CommentResponse {
    fn from(c: TaskComment) -> Self {
        Self {
            id: c.id,
            author_id: c.author_id,
            content: c.content,
            created_at: c.created_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct TaskCardResponse {
    task: TaskResponse,
    steps: Vec<StepResponse>,
    handoffs: Vec<HandoffEntry>,
    questions: Vec<CardQuestionResponse>,
    approvals: Vec<CardApprovalResponse>,
    artifacts: Vec<CardArtifactResponse>,
    comments: Vec<CommentResponse>,
    timeline: Vec<TimelineEntry>,
    head_cursor: String,
}

fn card_to_response(card: TaskCard, head_cursor: String) -> TaskCardResponse {
    TaskCardResponse {
        task: TaskResponse::from(card.task),
        steps: card.steps.into_iter().map(StepResponse::from).collect(),
        handoffs: card.handoffs,
        questions: card
            .questions
            .into_iter()
            .map(CardQuestionResponse::from)
            .collect(),
        approvals: card
            .approvals
            .into_iter()
            .map(CardApprovalResponse::from)
            .collect(),
        artifacts: card
            .artifacts
            .into_iter()
            .map(CardArtifactResponse::from)
            .collect(),
        comments: card
            .comments
            .into_iter()
            .map(CommentResponse::from)
            .collect(),
        timeline: card.timeline,
        head_cursor,
    }
}

async fn resolve_playbook_ref(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    raw_ref: &str,
) -> berry_core::Result<berry_workflow::ResolvedPlaybook> {
    let trimmed = raw_ref.trim();
    if let Some(pb) = resolve_playbook(conn, workspace_id, project_id, trimmed).await?
        && pb.enabled
    {
        return Ok(pb);
    }
    if let Ok(pb_uuid) = Uuid::parse_str(trimmed) {
        let slug: Option<String> = sqlx::query_scalar(
            "SELECT slug FROM playbook_templates \
             WHERE id = $1 AND workspace_id = $2 \
               AND (project_id IS NULL OR project_id = $3)",
        )
        .bind(pb_uuid)
        .bind(workspace_id)
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some(found_slug) = slug
            && let Some(pb) = resolve_playbook(conn, workspace_id, project_id, &found_slug).await?
            && pb.enabled
        {
            return Ok(pb);
        }
    }
    Err(AppError::validation(format!(
        "Плейбук `{trimmed}` не найден или отключён"
    )))
}

async fn list_project_tasks_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<(HeaderMap, Json<Vec<TaskSummaryResponse>>)> {
    let (head, summaries) = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::TaskRead,
            Some(project_id),
        )
        .await?;
        let head = global_head_cursor_conn(&mut conn).await?;
        let rows = list_project_tasks(&mut conn, workspace_id, project_id).await?;
        Ok::<_, AppError>((head, rows))
    })
    .await?;

    let mut resp_headers = HeaderMap::new();
    if let Ok(val) = HeaderValue::from_str(&head.format()) {
        resp_headers.insert(HeaderName::from_static(HEAD_CURSOR_HEADER), val);
    }
    Ok((
        resp_headers,
        Json(
            summaries
                .into_iter()
                .map(TaskSummaryResponse::from)
                .collect(),
        ),
    ))
}

async fn create_project_task_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<TaskCreateRequest>,
) -> ApiResult<(StatusCode, Json<TaskResponse>)> {
    require_csrf(&actor, &headers)?;
    let requested_playbook = payload
        .playbook_slug
        .as_deref()
        .or(payload.playbook_id.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    let task = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::TaskCreate,
            Some(project_id),
        )
        .await?;
        let mut task = create_task(
            &mut tx,
            CreateTaskInput {
                workspace_id,
                project_id,
                title: payload.title,
                description: payload.description,
                created_by: Some(actor.user_id),
                imp_id: None,
            },
        )
        .await?;

        if let Some(ref pb_ref) = requested_playbook {
            let playbook = resolve_playbook_ref(&mut tx, workspace_id, project_id, pb_ref).await?;
            let known_roles = known_profile_keys(&mut tx, workspace_id, project_id).await?;
            let version = save_workflow_version(
                &mut tx,
                &state.settings,
                Some(state.recipients.as_ref()),
                SaveWorkflowVersionInput {
                    workspace_id,
                    task_id: task.id,
                    definition: playbook.definition,
                    known_roles,
                    created_by_step_id: None,
                    created_by_execution_id: None,
                    created_by_user_id: Some(actor.user_id),
                    summary: None,
                    from_approved_playbook: true,
                },
            )
            .await?;
            let _ = create_run(
                &mut tx,
                &state.settings,
                Some(state.recipients.as_ref()),
                CreateRunInput {
                    workspace_id,
                    task_id: task.id,
                    version_id: Some(version.id),
                    playbook_slug: Some(playbook.slug),
                    initial_payload: None,
                    source: "human".to_string(),
                    from_role: None,
                },
            )
            .await?;
            task = get_task(&mut tx, workspace_id, task.id).await?;
        }

        tx.commit().await?;
        Ok::<_, AppError>(task)
    })
    .await?;

    Ok((StatusCode::CREATED, Json(TaskResponse::from(task))))
}

async fn get_task_card_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<TaskCardResponse>> {
    let (card, head) = with_actor_context(&actor, None, async {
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
        let head = global_head_cursor_conn(&mut conn).await?;
        let card = get_task_card(&mut conn, task.workspace_id, task.id).await?;
        Ok::<_, AppError>((card, head))
    })
    .await?;

    Ok(Json(card_to_response(card, head.format())))
}

async fn add_task_comment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<TaskCommentRequest>,
) -> ApiResult<(StatusCode, Json<CommentResponse>)> {
    require_csrf(&actor, &headers)?;
    let comment = with_actor_context(&actor, None, async {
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
        let created = add_task_comment(
            &mut tx,
            task.workspace_id,
            task.project_id,
            task.id,
            &payload.content,
            Some(actor.user_id),
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;

    Ok((StatusCode::CREATED, Json(CommentResponse::from(comment))))
}

async fn cancel_task_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
) -> ApiResult<Json<TaskResponse>> {
    require_csrf(&actor, &headers)?;
    let cancelled = with_actor_context(&actor, None, async {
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
        let updated = cancel_task(
            &mut tx,
            task.workspace_id,
            task.id,
            Some(actor.user_id),
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(updated)
    })
    .await?;

    Ok(Json(TaskResponse::from(cancelled)))
}

async fn start_task_step_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(task_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<TaskStepRequest>,
) -> ApiResult<(StatusCode, Json<StepResponse>)> {
    require_csrf(&actor, &headers)?;
    let requested_playbook = payload
        .playbook_slug
        .as_deref()
        .or(payload.playbook_id.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let requested_role = payload
        .role_key
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    let step = with_actor_context(&actor, None, async {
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

        if task.status.is_final() {
            return Err(AppError::conflict(
                "Завершённую или отменённую задачу нельзя запустить повторно",
            ));
        }
        if find_active_run(&mut tx, task.id).await?.is_some() {
            return Err(AppError::conflict("У задачи уже есть активный прогон"));
        }

        let known_roles = known_profile_keys(&mut tx, task.workspace_id, task.project_id).await?;
        let (definition, playbook_slug, from_approved_playbook) =
            if let Some(ref pb_ref) = requested_playbook {
                let pb = resolve_playbook_ref(&mut tx, task.workspace_id, task.project_id, pb_ref)
                    .await?;
                (pb.definition, Some(pb.slug), true)
            } else if let Some(ref rk) = requested_role {
                let profile = resolve_profile(&mut tx, task.workspace_id, task.project_id, rk)
                    .await?
                    .ok_or_else(|| {
                        AppError::validation(format!("Профиль `{rk}` не найден в проекте"))
                    })?;
                let plan_def = single_role_plan_definition(&profile.role_key, Some(&profile.name));
                let def_val = serde_json::to_value(&plan_def)?;
                (def_val, None, false)
            } else {
                return Err(AppError::validation(
                    "Укажите `role_key` или `playbook_slug`",
                ));
            };

        let version = save_workflow_version(
            &mut tx,
            &state.settings,
            Some(state.recipients.as_ref()),
            SaveWorkflowVersionInput {
                workspace_id: task.workspace_id,
                task_id: task.id,
                definition,
                known_roles,
                created_by_step_id: None,
                created_by_execution_id: None,
                created_by_user_id: Some(actor.user_id),
                summary: None,
                from_approved_playbook,
            },
        )
        .await?;

        let run = create_run(
            &mut tx,
            &state.settings,
            Some(state.recipients.as_ref()),
            CreateRunInput {
                workspace_id: task.workspace_id,
                task_id: task.id,
                version_id: Some(version.id),
                playbook_slug,
                initial_payload: payload.input_payload,
                source: "human".to_string(),
                from_role: None,
            },
        )
        .await?;

        let executions = list_run_executions(&mut tx, run.id).await?;
        let first_exec = executions
            .into_iter()
            .next()
            .ok_or_else(|| AppError::conflict("Не удалось создать стартовый узел прогона"))?;

        tx.commit().await?;
        Ok::<_, AppError>(node_execution_as_step(first_exec, 1))
    })
    .await?;

    Ok((StatusCode::CREATED, Json(step)))
}
