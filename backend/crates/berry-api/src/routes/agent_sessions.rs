//! Маршруты сессий агентов: CRUD, архивирование, сообщения, использование, тулзы, песочница, отмена и SSE.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::convert::Infallible;
use std::time::{Duration, Instant};

use axum::extract::State;
use axum::response::sse::{Event as SseEvent, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_agent::{
    AgentMessage, AgentSession, AgentStreamEvent, AgentToolCall, AgentTurn, AgentUsage,
    DEFAULT_MESSAGE_PAGE_SIZE, DEFAULT_SESSION_PAGE_SIZE, MAX_MESSAGE_PAGE_SIZE,
    MAX_SESSION_PAGE_SIZE, MAX_TOOL_CALL_PAGE_SIZE, PatchSessionInput, TurnAttemptRecord,
    archive_session, create_session, find_active_turn, get_session, get_session_by_id,
    get_session_totals, get_turn, list_messages, list_session_tool_calls, list_session_usage,
    list_sessions, patch_session, read_stream_events, request_cancel, send_message,
    stream_cursor_expired, stream_cursor_expired_error,
};
use berry_core::{AppError, redact_value};
use berry_events::{FanoutMessage, SubscriberFilter, parse_ascii_int};
use berry_identity::{
    Action, AuthActor, ProjectVisibility, Role,
    policy::{authorize, role_allows, scope_allows},
};
use berry_tools::{SandboxRun, get_latest_session_sandbox};
use chrono::{DateTime, Utc};
use http::header::{CACHE_CONTROL, HeaderName};
use http::{HeaderMap, HeaderValue, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{FromRow, PgConnection};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

const STREAM_BATCH_SIZE: i64 = 200;
const STREAM_ACTIVE_POLL: Duration = Duration::from_millis(200);
const STREAM_IDLE_POLL: Duration = Duration::from_secs(1);
const STREAM_KEEPALIVE: Duration = Duration::from_secs(15);
const STREAM_AUTH_RECHECK: Duration = Duration::from_secs(30);
const DEFAULT_TOOL_CALL_LIMIT: i64 = 100;

/// Подроутер сессий агентов `/workspaces/{workspace_id}/projects/{project_id}/agent-sessions`.
pub fn router() -> Router<AppState> {
    let base = "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions";
    Router::new()
        .route(
            base,
            get(list_sessions_handler).post(create_session_handler),
        )
        .route(
            &format!("{base}/{{session_id}}"),
            get(get_session_handler).patch(patch_session_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/archive"),
            post(archive_session_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/messages"),
            get(list_messages_handler).post(send_message_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/totals"),
            get(session_totals_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/usage"),
            get(list_usage_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/tool-calls"),
            get(list_tool_calls_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/sandbox"),
            get(get_sandbox_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/turns/{{turn_id}}/cancel"),
            post(cancel_turn_handler),
        )
        .route(
            &format!("{base}/{{session_id}}/stream"),
            get(stream_session_events_handler),
        )
}

#[derive(Debug, Deserialize)]
struct ListSessionsQuery {
    #[serde(default)]
    include_archived: bool,
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct CreateSessionRequest {
    #[serde(default)]
    title: Option<String>,
    #[serde(default)]
    assistant_mode: Option<String>,
}

#[derive(Debug, Deserialize)]
struct UpdateSessionRequest {
    #[serde(default)]
    title: Option<String>,
    #[serde(default)]
    assistant_mode: Option<String>,
}

#[derive(Debug, Deserialize)]
struct ListMessagesQuery {
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    before_seq: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct SendMessageRequest {
    content: String,
    #[serde(default)]
    client_message_id: Option<String>,
}

#[derive(Debug, Deserialize)]
struct ListToolCallsQuery {
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct StreamQuery {
    #[serde(default)]
    after_seq: Option<i64>,
}

#[derive(Debug, Serialize)]
struct SessionResponse {
    id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
    title: String,
    status: String,
    assistant_mode: String,
    created_by: Option<Uuid>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<AgentSession> for SessionResponse {
    fn from(s: AgentSession) -> Self {
        Self {
            id: s.id,
            workspace_id: s.workspace_id,
            project_id: s.project_id,
            title: s.title,
            status: s.status,
            assistant_mode: s.assistant_mode,
            created_by: s.created_by,
            created_at: s.created_at,
            updated_at: s.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct TurnResponse {
    id: Uuid,
    session_id: Uuid,
    status: String,
    model_id: Option<Uuid>,
    served_model: Option<String>,
    attempts: Vec<TurnAttemptRecord>,
    error_code: Option<String>,
    cancel_requested: bool,
    current_iteration: i32,
    active_elapsed_ms: i32,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
}

impl From<AgentTurn> for TurnResponse {
    fn from(t: AgentTurn) -> Self {
        Self {
            id: t.id,
            session_id: t.session_id,
            status: t.status,
            model_id: t.model_id,
            served_model: t.served_model,
            attempts: t.attempts,
            error_code: t.error_code,
            cancel_requested: t.cancel_requested,
            current_iteration: t.current_iteration,
            active_elapsed_ms: t.active_elapsed_ms,
            started_at: t.started_at,
            finished_at: t.finished_at,
            created_at: t.created_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct SessionDetailResponse {
    #[serde(flatten)]
    session: SessionResponse,
    active_turn: Option<TurnResponse>,
}

#[derive(Debug, Serialize)]
struct MessageResponse {
    id: Uuid,
    session_id: Uuid,
    role: String,
    content: String,
    blocks: Option<Vec<Value>>,
    seq: i64,
    client_message_id: Option<String>,
    covers_through_seq: Option<i64>,
    turn_id: Option<Uuid>,
    created_at: DateTime<Utc>,
}

impl From<AgentMessage> for MessageResponse {
    fn from(m: AgentMessage) -> Self {
        Self {
            id: m.id,
            session_id: m.session_id,
            role: m.role,
            content: m.content,
            blocks: m.blocks,
            seq: m.seq,
            client_message_id: m.client_message_id,
            covers_through_seq: m.covers_through_seq,
            turn_id: m.turn_id,
            created_at: m.created_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct MessagePageResponse {
    messages: Vec<MessageResponse>,
    has_more: bool,
    next_before_seq: Option<i64>,
}

#[derive(Debug, Serialize)]
struct SendMessageResponse {
    message: MessageResponse,
    turn: TurnResponse,
    created: bool,
}

#[derive(Debug, Serialize)]
struct SessionTotalsResponse {
    input_tokens: i64,
    output_tokens: i64,
    cached_tokens: i64,
    cache_creation_tokens: i64,
    reasoning_tokens: i64,
    costs: BTreeMap<String, String>,
}

#[derive(Debug, Serialize)]
struct UsageResponse {
    id: Uuid,
    turn_id: Option<Uuid>,
    model_id: Option<Uuid>,
    provider_type: String,
    model_identifier: String,
    served_model_identifier: Option<String>,
    input_tokens: i32,
    output_tokens: i32,
    cached_tokens: i32,
    cache_creation_tokens: i32,
    reasoning_tokens: i32,
    cost: Option<String>,
    currency: Option<String>,
    purpose: String,
    created_at: DateTime<Utc>,
}

impl From<AgentUsage> for UsageResponse {
    fn from(u: AgentUsage) -> Self {
        Self {
            id: u.id,
            turn_id: u.turn_id,
            model_id: u.model_id,
            provider_type: u.provider_type,
            model_identifier: u.model_identifier,
            served_model_identifier: u.served_model_identifier,
            input_tokens: u.input_tokens,
            output_tokens: u.output_tokens,
            cached_tokens: u.cached_tokens,
            cache_creation_tokens: u.cache_creation_tokens,
            reasoning_tokens: u.reasoning_tokens,
            cost: u.cost.map(|c| c.to_string()),
            currency: u.currency,
            purpose: u.purpose,
            created_at: u.created_at,
        }
    }
}

#[derive(Debug, Serialize, FromRow)]
struct SessionApprovalRow {
    id: Uuid,
    tool_call_id: Uuid,
    status: String,
    decided_by: Option<Uuid>,
    decided_at: Option<DateTime<Utc>>,
    comment: Option<String>,
}

#[derive(Debug, Serialize)]
struct ToolApprovalSummaryResponse {
    id: Uuid,
    status: String,
    decided_by: Option<Uuid>,
    decided_at: Option<DateTime<Utc>>,
    comment: Option<String>,
}

#[derive(Debug, Serialize)]
struct ToolCallResponse {
    id: Uuid,
    turn_id: Uuid,
    seq: i64,
    iteration: i32,
    provider_call_id: Option<String>,
    name: String,
    kind: String,
    arguments: Value,
    status: String,
    result: Option<String>,
    result_length: usize,
    is_error: bool,
    error_code: Option<String>,
    approval: Option<ToolApprovalSummaryResponse>,
    sandbox_run_id: Option<Uuid>,
    subagent_session_id: Option<Uuid>,
    mcp_server_id: Option<Uuid>,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
}

#[derive(Debug, Serialize)]
struct ToolCallListResponse {
    tool_calls: Vec<ToolCallResponse>,
}

#[derive(Debug, Serialize)]
struct SandboxRunResponse {
    id: Uuid,
    turn_id: Uuid,
    status: String,
    docker_mode: String,
    network_mode: String,
    mount_mode: String,
    image: String,
    container_name: Option<String>,
    branch: Option<String>,
    base_commit: Option<String>,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
}

impl From<SandboxRun> for SandboxRunResponse {
    fn from(run: SandboxRun) -> Self {
        Self {
            id: run.id,
            turn_id: run.turn_id,
            status: run.status,
            docker_mode: run.docker_mode,
            network_mode: run.network_mode,
            mount_mode: run.mount_mode,
            image: run.image,
            container_name: run.container_name,
            branch: run.branch,
            base_commit: run.base_commit,
            started_at: run.started_at,
            finished_at: run.finished_at,
            created_at: run.created_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct StreamEventResponse {
    seq: i64,
    turn_id: Uuid,
    #[serde(rename = "type")]
    event_type: String,
    data: Value,
    created_at: DateTime<Utc>,
}

impl From<AgentStreamEvent> for StreamEventResponse {
    fn from(ev: AgentStreamEvent) -> Self {
        Self {
            seq: ev.seq,
            turn_id: ev.turn_id,
            event_type: ev.event_type,
            data: ev.data,
            created_at: ev.created_at,
        }
    }
}

fn tool_call_to_response(
    call: AgentToolCall,
    approval: Option<SessionApprovalRow>,
) -> ToolCallResponse {
    let result_length = call
        .result
        .as_deref()
        .map(str::chars)
        .map(Iterator::count)
        .unwrap_or(0);
    let safe_args = match call.arguments_redacted {
        Some(v) if v.is_object() => v,
        _ => {
            let r = redact_value(&call.arguments);
            if r.is_object() {
                r
            } else {
                serde_json::json!({})
            }
        }
    };
    ToolCallResponse {
        id: call.id,
        turn_id: call.turn_id,
        seq: call.seq,
        iteration: call.iteration,
        provider_call_id: call.provider_call_id,
        name: call.name,
        kind: call.kind,
        arguments: safe_args,
        status: call.status,
        result: call.result,
        result_length,
        is_error: call.is_error,
        error_code: call.error_code,
        approval: approval.map(|a| ToolApprovalSummaryResponse {
            id: a.id,
            status: a.status,
            decided_by: a.decided_by,
            decided_at: a.decided_at,
            comment: a.comment,
        }),
        sandbox_run_id: call.sandbox_run_id,
        subagent_session_id: call.subagent_session_id,
        mcp_server_id: call.mcp_server_id,
        started_at: call.started_at,
        finished_at: call.finished_at,
        created_at: call.created_at,
    }
}

async fn session_stream_auth_valid(
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
) -> bool {
    let now = Utc::now();
    let active: Option<bool> = sqlx::query_scalar("SELECT is_active FROM users WHERE id = $1")
        .bind(actor.user_id)
        .fetch_optional(&mut *conn)
        .await
        .ok()
        .flatten();
    if active != Some(true) {
        return false;
    }
    if let Some(session_id) = actor.session_id {
        let valid: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM sessions WHERE id = $1 AND revoked_at IS NULL AND expires_at > $2",
        )
        .bind(session_id)
        .bind(now)
        .fetch_optional(&mut *conn)
        .await
        .ok()
        .flatten();
        if valid.is_none() {
            return false;
        }
    }
    if let Some(token_id) = actor.token_id {
        let valid: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM personal_access_tokens \
             WHERE id = $1 AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > $2)",
        )
        .bind(token_id)
        .bind(now)
        .fetch_optional(&mut *conn)
        .await
        .ok()
        .flatten();
        if valid.is_none() {
            return false;
        }
    }
    // Тихая повторная проверка области PAT (`agent_sessions:read`), членства в workspace,
    // роли RBAC и явного доступа к `restricted`-проекту.
    if !scope_allows(actor.token_scopes.as_deref(), Action::AgentSessionRead) {
        return false;
    }
    let raw_role: Option<String> =
        sqlx::query_scalar("SELECT role FROM memberships WHERE workspace_id = $1 AND user_id = $2")
            .bind(workspace_id)
            .bind(actor.user_id)
            .fetch_optional(&mut *conn)
            .await
            .ok()
            .flatten();
    let Some(role) = raw_role.and_then(|r| r.parse::<Role>().ok()) else {
        return false;
    };
    if !role_allows(role, Action::AgentSessionRead) {
        return false;
    }
    let visibility: Option<String> =
        sqlx::query_scalar("SELECT visibility FROM projects WHERE id = $1 AND workspace_id = $2")
            .bind(project_id)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await
            .ok()
            .flatten();
    let Some(visibility) = visibility else {
        return false;
    };
    if visibility == ProjectVisibility::Restricted.as_str() && !role.is_manager() {
        let granted: Option<Uuid> = sqlx::query_scalar(
            "SELECT project_id FROM project_members WHERE project_id = $1 AND user_id = $2",
        )
        .bind(project_id)
        .bind(actor.user_id)
        .fetch_optional(&mut *conn)
        .await
        .ok()
        .flatten();
        if granted.is_none() {
            return false;
        }
    }
    true
}

async fn list_sessions_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiQuery(query): ApiQuery<ListSessionsQuery>,
) -> ApiResult<Json<Vec<SessionResponse>>> {
    let limit = query.limit.unwrap_or(DEFAULT_SESSION_PAGE_SIZE);
    if !(1..=MAX_SESSION_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_SESSION_PAGE_SIZE}"
        ))
        .into());
    }
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        list_sessions(
            &mut conn,
            workspace_id,
            project_id,
            query.include_archived,
            limit,
        )
        .await
    })
    .await?;
    Ok(Json(rows.into_iter().map(SessionResponse::from).collect()))
}

async fn create_session_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<CreateSessionRequest>,
) -> ApiResult<(StatusCode, Json<SessionResponse>)> {
    require_csrf(&actor, &headers)?;
    let session = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::AgentSessionWrite,
            Some(project_id),
        )
        .await?;
        let created = create_session(
            &mut tx,
            workspace_id,
            project_id,
            Some(actor.user_id),
            payload.title.as_deref(),
            payload.assistant_mode.as_deref(),
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(SessionResponse::from(session))))
}

async fn patch_session_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiJson(payload): ApiJson<UpdateSessionRequest>,
) -> ApiResult<Json<SessionResponse>> {
    require_csrf(&actor, &headers)?;
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::AgentSessionWrite,
            Some(project_id),
        )
        .await?;
        let existing = get_session(&mut tx, workspace_id, session_id, Some(project_id)).await?;
        let res = patch_session(
            &mut tx,
            &existing,
            PatchSessionInput {
                title: payload.title,
                assistant_mode: payload.assistant_mode,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(res)
    })
    .await?;
    Ok(Json(SessionResponse::from(updated)))
}

async fn get_session_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<SessionDetailResponse>> {
    let (agent_session, active_turn) = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        let turn = find_active_turn(&mut conn, s.id).await?;
        Ok::<_, AppError>((s, turn))
    })
    .await?;

    Ok(Json(SessionDetailResponse {
        session: SessionResponse::from(agent_session),
        active_turn: active_turn.map(TurnResponse::from),
    }))
}

async fn archive_session_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<SessionResponse>> {
    require_csrf(&actor, &headers)?;
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::AgentSessionWrite,
            Some(project_id),
        )
        .await?;
        let existing = get_session(&mut tx, workspace_id, session_id, Some(project_id)).await?;
        let _ = archive_session(&mut tx, &existing).await?;
        let fresh = get_session(&mut tx, workspace_id, session_id, Some(project_id)).await?;
        tx.commit().await?;
        Ok::<_, AppError>(fresh)
    })
    .await?;
    Ok(Json(SessionResponse::from(updated)))
}

async fn list_messages_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiQuery(query): ApiQuery<ListMessagesQuery>,
) -> ApiResult<Json<MessagePageResponse>> {
    let limit = query.limit.unwrap_or(DEFAULT_MESSAGE_PAGE_SIZE);
    if !(1..=MAX_MESSAGE_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_MESSAGE_PAGE_SIZE}"
        ))
        .into());
    }
    if let Some(before) = query.before_seq
        && before < 1
    {
        return Err(AppError::validation("before_seq должен быть >= 1").into());
    }
    let page = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        list_messages(&mut conn, s.id, query.before_seq, limit).await
    })
    .await?;
    Ok(Json(MessagePageResponse {
        messages: page
            .messages
            .into_iter()
            .map(MessageResponse::from)
            .collect(),
        has_more: page.has_more,
        next_before_seq: page.next_before_seq,
    }))
}

async fn send_message_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiJson(payload): ApiJson<SendMessageRequest>,
) -> ApiResult<(StatusCode, Json<SendMessageResponse>)> {
    require_csrf(&actor, &headers)?;
    if payload.content.is_empty() || payload.content.chars().count() > 100_000 {
        return Err(
            AppError::validation("Сообщение должно содержать от 1 до 100000 символов").into(),
        );
    }
    let result = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::AgentSessionWrite,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut tx, workspace_id, session_id, Some(project_id)).await?;
        let sent = send_message(
            &mut tx,
            &s,
            &payload.content,
            payload.client_message_id.as_deref(),
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(sent)
    })
    .await?;
    Ok((
        StatusCode::CREATED,
        Json(SendMessageResponse {
            message: MessageResponse::from(result.message),
            turn: TurnResponse::from(result.turn),
            created: result.created,
        }),
    ))
}

async fn session_totals_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<SessionTotalsResponse>> {
    let totals = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        get_session_totals(&mut conn, s.id).await
    })
    .await?;

    Ok(Json(SessionTotalsResponse {
        input_tokens: totals.input_tokens,
        output_tokens: totals.output_tokens,
        cached_tokens: totals.cached_tokens,
        cache_creation_tokens: totals.cache_creation_tokens,
        reasoning_tokens: totals.reasoning_tokens,
        costs: totals
            .costs
            .into_iter()
            .map(|(k, v)| (k, v.to_string()))
            .collect(),
    }))
}

async fn list_usage_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<Vec<UsageResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        list_session_usage(&mut conn, s.id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(UsageResponse::from).collect()))
}

async fn list_tool_calls_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiQuery(query): ApiQuery<ListToolCallsQuery>,
) -> ApiResult<Json<ToolCallListResponse>> {
    let limit = query.limit.unwrap_or(DEFAULT_TOOL_CALL_LIMIT);
    if !(1..=MAX_TOOL_CALL_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_TOOL_CALL_PAGE_SIZE}"
        ))
        .into());
    }
    let (calls, approvals) = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        let calls = list_session_tool_calls(&mut conn, s.id, limit).await?;
        let approvals: Vec<SessionApprovalRow> = sqlx::query_as(
            "SELECT id, tool_call_id, status, decided_by, decided_at, comment \
             FROM approvals \
             WHERE session_id = $1 AND tool_call_id IS NOT NULL \
             ORDER BY requested_at ASC",
        )
        .bind(s.id)
        .fetch_all(&mut *conn)
        .await?;
        Ok::<_, AppError>((calls, approvals))
    })
    .await?;

    let mut by_call: HashMap<Uuid, SessionApprovalRow> = HashMap::with_capacity(approvals.len());
    for app in approvals {
        by_call.insert(app.tool_call_id, app);
    }

    Ok(Json(ToolCallListResponse {
        tool_calls: calls
            .into_iter()
            .map(|c| {
                let app = by_call.remove(&c.id);
                tool_call_to_response(c, app)
            })
            .collect(),
    }))
}

async fn get_sandbox_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<Option<SandboxRunResponse>>> {
    let run = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        get_latest_session_sandbox(&mut conn, s.id).await
    })
    .await?;
    Ok(Json(run.map(SandboxRunResponse::from)))
}

async fn cancel_turn_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, session_id, turn_id)): ApiPath<(Uuid, Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<TurnResponse>> {
    require_csrf(&actor, &headers)?;
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::AgentSessionWrite,
            Some(project_id),
        )
        .await?;
        let s = get_session(&mut tx, workspace_id, session_id, Some(project_id)).await?;
        let turn = get_turn(&mut tx, turn_id).await?;
        if turn.session_id != s.id {
            return Err(AppError::not_found("Ход не найден"));
        }
        let _ = request_cancel(&mut tx, &turn, None).await?;
        let refreshed = get_turn(&mut tx, turn_id).await?;
        tx.commit().await?;
        Ok::<_, AppError>(refreshed)
    })
    .await?;
    Ok(Json(TurnResponse::from(updated)))
}

fn resolve_stream_cursor(headers: &HeaderMap, after_seq: Option<i64>) -> berry_core::Result<i64> {
    if let Some(header) = headers
        .get("last-event-id")
        .and_then(|v| v.to_str().ok())
        .filter(|s| !s.is_empty())
        && let Some(parsed) = parse_ascii_int(header)
    {
        return Ok(parsed);
    }
    if let Some(seq) = after_seq {
        if seq < 0 {
            return Err(AppError::validation(
                "after_seq должен быть неотрицательным",
            ));
        }
        return Ok(seq);
    }
    Ok(0)
}

async fn stream_session_events_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, session_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiQuery(query): ApiQuery<StreamQuery>,
) -> ApiResult<Response> {
    let cursor = resolve_stream_cursor(&headers, query.after_seq)?;

    state.fanout.ensure_started().await?;
    // Подписываемся на управляющие сигналы отзыва прав ДО проверки доступа, чтобы не пропустить
    // отзыв членства / видимости проекта на стыке открытия SSE. Пустой фильтр `workspace_ids`
    // отсекает обычные доменные события, но `EventFanout` доставляет `FanoutMessage::Revocation` всем.
    let mut revocation_sub = state.fanout.subscribe(SubscriberFilter {
        workspace_ids: Some(HashSet::new()),
        include_global: false,
        types: None,
    });

    // Проверка прав и актуальности курсора в короткой DB-сессии ДО открытия SSE.
    with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::AgentSessionRead,
            Some(project_id),
        )
        .await?;
        let agent_session =
            get_session(&mut conn, workspace_id, session_id, Some(project_id)).await?;
        if stream_cursor_expired(&mut conn, &agent_session, cursor).await? {
            return Err(stream_cursor_expired_error(
                "События потока до курсора уже удалены: перечитайте историю сессии",
            ));
        }
        Ok::<(), AppError>(())
    })
    .await?;

    let (tx, rx) = mpsc::channel::<std::result::Result<SseEvent, Infallible>>(64);
    let pool = state.db.pool().clone();

    tokio::spawn(async move {
        let mut position = cursor;
        let mut last_sent = Instant::now();
        let mut last_auth_check = Instant::now();
        let mut force_auth_check = false;

        loop {
            if tx.is_closed() {
                return;
            }
            loop {
                match revocation_sub.try_recv() {
                    Ok(FanoutMessage::Revocation(_) | FanoutMessage::Gap { .. }) => {
                        force_auth_check = true;
                    }
                    Ok(FanoutMessage::Event(_)) => {}
                    Err(mpsc::error::TryRecvError::Empty) => break,
                    Err(mpsc::error::TryRecvError::Disconnected) => return,
                }
            }
            let check_auth = force_auth_check || last_auth_check.elapsed() >= STREAM_AUTH_RECHECK;
            force_auth_check = false;
            let step = async {
                let mut conn = pool.acquire().await.ok()?;
                if check_auth {
                    last_auth_check = Instant::now();
                    if !session_stream_auth_valid(&mut conn, &actor, workspace_id, project_id).await
                    {
                        return None;
                    }
                }
                let current = get_session_by_id(&mut conn, session_id).await.ok()??;
                if current.workspace_id != workspace_id || current.project_id != project_id {
                    return None;
                }
                let events = read_stream_events(&mut conn, session_id, position, STREAM_BATCH_SIZE)
                    .await
                    .ok()?;
                let expired = stream_cursor_expired(&mut conn, &current, position)
                    .await
                    .ok()?;
                let active = find_active_turn(&mut conn, session_id)
                    .await
                    .ok()?
                    .is_some();
                Some((events, expired, active))
            }
            .await;

            let Some((events, expired, active)) = step else {
                return;
            };

            if expired {
                tracing::info!(
                    session_id = %session_id,
                    cursor = position,
                    "agent.stream_cursor_expired"
                );
                return;
            }

            let had_events = !events.is_empty();
            for event in events {
                position = event.seq;
                let ev_type = event.event_type.clone();
                if let Ok(data) = serde_json::to_string(&StreamEventResponse::from(event)) {
                    let frame = SseEvent::default()
                        .id(position.to_string())
                        .event(ev_type)
                        .data(data);
                    if tx.send(Ok(frame)).await.is_err() {
                        return;
                    }
                }
            }

            if had_events {
                last_sent = Instant::now();
                continue;
            }

            if last_sent.elapsed() >= STREAM_KEEPALIVE {
                last_sent = Instant::now();
                if tx
                    .send(Ok(SseEvent::default().comment("keep-alive")))
                    .await
                    .is_err()
                {
                    return;
                }
            }

            let delay = if active {
                STREAM_ACTIVE_POLL
            } else {
                STREAM_IDLE_POLL
            };
            tokio::select! {
                _ = tx.closed() => return,
                maybe_msg = revocation_sub.recv() => {
                    match maybe_msg {
                        Some(FanoutMessage::Revocation(_) | FanoutMessage::Gap { .. }) => {
                            force_auth_check = true;
                        }
                        Some(FanoutMessage::Event(_)) => {}
                        None => return,
                    }
                }
                _ = tokio::time::sleep(delay) => {}
            }
        }
    });

    let stream = ReceiverStream::new(rx);
    let mut response = Sse::new(stream).into_response();
    let headers_mut = response.headers_mut();
    headers_mut.insert(CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    headers_mut.insert(
        HeaderName::from_static("x-accel-buffering"),
        HeaderValue::from_static("no"),
    );

    Ok(response)
}
