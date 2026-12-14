//! Маршрут очередей человека workspace: ожидающие вопросы и подтверждения одним ответом.

use std::collections::BTreeMap;

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_core::{AppError, redact_value};
use berry_identity::{Action, policy::authorize, visible_project_ids};
use berry_observability::metrics;
use berry_office::{ApprovalKind, ApprovalQueueEntry, Question, get_workspace_queues};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiQuery, ApiResult, Authenticated, with_actor_context};
use crate::state::AppState;

/// Подроутер `/workspaces/{workspace_id}/queues`.
pub fn router() -> Router<AppState> {
    Router::new().route(
        "/workspaces/{workspace_id}/queues",
        get(workspace_queues_handler),
    )
}

#[derive(Debug, Deserialize)]
struct QueuesQuery {
    #[serde(default)]
    project_id: Option<Uuid>,
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Serialize)]
struct QueueQuestionItem {
    id: Uuid,
    task_id: Uuid,
    project_id: Uuid,
    step_id: Option<Uuid>,
    node_execution_id: Option<Uuid>,
    status: String,
    question: String,
    context: Option<String>,
    asked_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
}

impl From<Question> for QueueQuestionItem {
    fn from(q: Question) -> Self {
        Self {
            id: q.id,
            task_id: q.task_id,
            project_id: q.project_id,
            step_id: q.step_id,
            node_execution_id: q.node_execution_id,
            status: q.status.as_str().to_string(),
            question: q.question,
            context: q.context,
            asked_at: q.asked_at,
            expires_at: q.expires_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct QueueApprovalItem {
    id: Uuid,
    kind: String,
    status: String,
    tool_name: Option<String>,
    summary: Option<String>,
    task_id: Option<Uuid>,
    step_id: Option<Uuid>,
    node_execution_id: Option<Uuid>,
    requested_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    decided_at: Option<DateTime<Utc>>,
    decided_by: Option<Uuid>,
    comment: Option<String>,
    project_id: Uuid,
    session_id: Option<Uuid>,
    turn_id: Option<Uuid>,
    tool_call_id: Option<Uuid>,
    arguments: Option<Value>,
    run_id: Option<Uuid>,
    plan_version_id: Option<Uuid>,
}

impl From<ApprovalQueueEntry> for QueueApprovalItem {
    fn from(entry: ApprovalQueueEntry) -> Self {
        let a = entry.approval;
        let safe_args = match a.arguments_redacted {
            Some(v) if v.is_object() => Some(v),
            _ => a.arguments.map(|v| redact_value(&v)),
        };
        Self {
            id: a.id,
            kind: a.kind.as_str().to_string(),
            status: a.status.as_str().to_string(),
            tool_name: a.tool_name,
            summary: a.summary,
            task_id: a.task_id,
            step_id: a.step_id,
            node_execution_id: a.node_execution_id,
            requested_at: a.requested_at,
            expires_at: a.expires_at,
            decided_at: a.decided_at,
            decided_by: a.decided_by,
            comment: a.comment,
            project_id: entry.project_id,
            session_id: a.session_id,
            turn_id: a.turn_id,
            tool_call_id: a.tool_call_id,
            arguments: safe_args,
            run_id: a.execution_run_id.or(a.run_id),
            plan_version_id: a.plan_version_id,
        }
    }
}

#[derive(Debug, Serialize)]
struct QueueCountsItem {
    questions: usize,
    approvals: usize,
    approvals_by_kind: BTreeMap<String, usize>,
}

#[derive(Debug, Serialize)]
struct WorkspaceQueuesResponse {
    questions: Vec<QueueQuestionItem>,
    approvals: Vec<QueueApprovalItem>,
    counts: QueueCountsItem,
    head_cursor: String,
}

async fn workspace_queues_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<QueuesQuery>,
) -> ApiResult<Json<WorkspaceQueuesResponse>> {
    if let Some(limit) = query.limit
        && limit < 1
    {
        return Err(AppError::validation("limit должен быть >= 1").into());
    }
    let kind: Option<ApprovalKind> = match query.kind.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };

    let queues = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let auth = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::QuestionRead,
            query.project_id,
        )
        .await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ApprovalRead,
            query.project_id,
        )
        .await?;
        let visible_projects =
            visible_project_ids(&mut conn, actor.user_id, workspace_id, auth.role).await?;
        get_workspace_queues(
            &mut conn,
            &state.settings,
            workspace_id,
            query.project_id,
            visible_projects.as_deref(),
            kind,
            query.limit,
        )
        .await
    })
    .await?;

    if !queues.questions.is_empty() {
        metrics().add_counter(
            "surface_queue_items_total",
            &[("kind", "question"), ("result", "shown")],
            queues.questions.len() as f64,
        );
    }
    if !queues.approvals.is_empty() {
        metrics().add_counter(
            "surface_queue_items_total",
            &[("kind", "approval"), ("result", "shown")],
            queues.approvals.len() as f64,
        );
    }

    Ok(Json(WorkspaceQueuesResponse {
        questions: queues
            .questions
            .into_iter()
            .map(QueueQuestionItem::from)
            .collect(),
        approvals: queues
            .approvals
            .into_iter()
            .map(QueueApprovalItem::from)
            .collect(),
        counts: QueueCountsItem {
            questions: queues.counts.questions,
            approvals: queues.counts.approvals,
            approvals_by_kind: queues.counts.approvals_by_kind,
        },
        head_cursor: queues.head_cursor,
    }))
}
