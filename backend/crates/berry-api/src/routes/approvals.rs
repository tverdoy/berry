//! Маршруты общей очереди подтверждений: список и принятие решения с kind-specific проверкой прав.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::{AppError, redact_value};
use berry_events::global_head_cursor_conn;
use berry_identity::{
    Action, policy::authorize, resolve_project_workspace_id, visible_project_ids,
};
use berry_office::{
    APPROVAL_PENDING, APPROVAL_STATUS_ALL, APPROVAL_STATUSES, Approval, ApprovalDecision,
    ApprovalKind, ApprovalListFilter, DEFAULT_APPROVAL_LIMIT, DecideApprovalInput,
    MAX_APPROVAL_LIMIT, decide_approval, get_action_statuses, get_approval_with_scope,
    list_approvals,
};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/approvals` и `/approvals/{approval_id}/decide`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/approvals", get(list_approvals_handler))
        .route(
            "/approvals/{approval_id}/decide",
            post(decide_approval_handler),
        )
}

fn default_pending() -> String {
    APPROVAL_PENDING.to_string()
}

#[derive(Debug, Deserialize)]
struct ApprovalsQuery {
    #[serde(default = "default_pending")]
    status: String,
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    project_id: Option<Uuid>,
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct ApprovalDecisionRequest {
    decision: String,
    #[serde(default)]
    comment: Option<String>,
}

#[derive(Debug, Serialize)]
struct ApprovalQueueItemResponse {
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

fn approval_to_item(approval: Approval, project_id: Uuid) -> ApprovalQueueItemResponse {
    let safe_args = match approval.arguments_redacted {
        Some(v) if v.is_object() => Some(v),
        _ => approval.arguments.map(|v| redact_value(&v)),
    };
    ApprovalQueueItemResponse {
        id: approval.id,
        kind: approval.kind.as_str().to_string(),
        status: approval.status.as_str().to_string(),
        tool_name: approval.tool_name,
        summary: approval.summary,
        task_id: approval.task_id,
        step_id: approval.step_id,
        node_execution_id: approval.node_execution_id,
        requested_at: approval.requested_at,
        expires_at: approval.expires_at,
        decided_at: approval.decided_at,
        decided_by: approval.decided_by,
        comment: approval.comment,
        project_id,
        session_id: approval.session_id,
        turn_id: approval.turn_id,
        tool_call_id: approval.tool_call_id,
        arguments: safe_args,
        run_id: approval.execution_run_id.or(approval.run_id),
        plan_version_id: approval.plan_version_id,
    }
}

#[derive(Debug, Serialize)]
struct ApprovalListResponse {
    approvals: Vec<ApprovalQueueItemResponse>,
    head_cursor: String,
}

#[derive(Debug, Serialize)]
struct EntityStatus {
    id: Option<Uuid>,
    status: Option<String>,
}

#[derive(Debug, Serialize)]
struct ApprovalDecisionResponse {
    #[serde(flatten)]
    approval: ApprovalQueueItemResponse,
    step: EntityStatus,
    task: EntityStatus,
    run: EntityStatus,
}

async fn list_approvals_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiQuery(query): ApiQuery<ApprovalsQuery>,
) -> ApiResult<Json<ApprovalListResponse>> {
    if query.status != APPROVAL_STATUS_ALL && !APPROVAL_STATUSES.contains(&query.status.as_str()) {
        return Err(AppError::validation(format!(
            "Недопустимый статус запроса подтверждения: {}",
            query.status
        ))
        .into());
    }
    let kind: Option<ApprovalKind> = match query.kind.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };
    let limit = query.limit.unwrap_or(DEFAULT_APPROVAL_LIMIT);
    if !(1..=MAX_APPROVAL_LIMIT).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_APPROVAL_LIMIT}"
        ))
        .into());
    }

    let (entries, head) = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;

        let filter = if let Some(project_id) = query.project_id {
            let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
            let _ = authorize(
                state.db.pool(),
                &mut conn,
                &actor,
                workspace_id,
                Action::ApprovalRead,
                Some(project_id),
            )
            .await?;
            ApprovalListFilter {
                workspace_ids: vec![workspace_id],
                visible_project_ids: None,
                project_id: Some(project_id),
                status: Some(query.status.clone()),
                kind,
                limit,
            }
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

            let mut all_visible_projects: Vec<Uuid> = Vec::new();
            let mut all_unrestricted = true;
            for &ws_id in &workspace_ids {
                let decision = authorize(
                    state.db.pool(),
                    &mut conn,
                    &actor,
                    ws_id,
                    Action::ApprovalRead,
                    None,
                )
                .await?;
                match visible_project_ids(&mut conn, actor.user_id, ws_id, decision.role).await? {
                    Some(ids) => {
                        all_unrestricted = false;
                        all_visible_projects.extend(ids);
                    }
                    None => {
                        let ws_projects: Vec<Uuid> =
                            sqlx::query_scalar("SELECT id FROM projects WHERE workspace_id = $1")
                                .bind(ws_id)
                                .fetch_all(&mut *conn)
                                .await?;
                        all_visible_projects.extend(ws_projects);
                    }
                }
            }

            ApprovalListFilter {
                workspace_ids,
                visible_project_ids: if all_unrestricted {
                    None
                } else {
                    Some(all_visible_projects)
                },
                project_id: None,
                status: Some(query.status.clone()),
                kind,
                limit,
            }
        };

        let entries = list_approvals(&mut conn, &filter).await?;
        let head = global_head_cursor_conn(&mut conn).await?;
        Ok::<_, AppError>((entries, head))
    })
    .await?;

    Ok(Json(ApprovalListResponse {
        approvals: entries
            .into_iter()
            .map(|e| approval_to_item(e.approval, e.project_id))
            .collect(),
        head_cursor: head.format(),
    }))
}

async fn decide_approval_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(approval_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ApprovalDecisionRequest>,
) -> ApiResult<Json<ApprovalDecisionResponse>> {
    require_csrf(&actor, &headers)?;
    if let Some(ref comment) = payload.comment
        && comment.chars().count() > 1000
    {
        return Err(AppError::validation("Комментарий не должен превышать 1000 символов").into());
    }

    let (decided, project_id, statuses) = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let (approval, workspace_id, project_id) =
            get_approval_with_scope(&mut tx, approval_id).await?;

        let decide_action = match approval.kind {
            ApprovalKind::PlanChange => Action::ApprovalDecidePlan,
            ApprovalKind::TaskAcceptance => Action::ApprovalDecideAcceptance,
            ApprovalKind::ToolCall => Action::ApprovalDecideTool,
        };
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            decide_action,
            Some(project_id),
        )
        .await?;

        let decision: ApprovalDecision = payload.decision.parse()?;
        let decided = decide_approval(
            &mut tx,
            Some(state.db.pool()),
            Some(state.plan_change_handler.as_ref()),
            Some(state.recipients.as_ref()),
            DecideApprovalInput {
                workspace_id,
                approval,
                decision,
                decided_by: actor.user_id,
                comment: payload.comment,
                now: None,
            },
        )
        .await?;

        let statuses = get_action_statuses(&mut tx, decided.task_id, decided.step_id).await?;
        tx.commit().await?;
        Ok::<_, AppError>((decided, project_id, statuses))
    })
    .await?;

    Ok(Json(ApprovalDecisionResponse {
        approval: approval_to_item(decided, project_id),
        step: EntityStatus {
            id: statuses.step_id,
            status: statuses.step_status,
        },
        task: EntityStatus {
            id: statuses.task_id,
            status: statuses.task_status,
        },
        run: EntityStatus {
            id: statuses.run_id,
            status: statuses.run_status,
        },
    }))
}
