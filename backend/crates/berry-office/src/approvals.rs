//! Единый сервис подтверждений офиса (`approvals`) для всех 3 видов (`tool_call`,
//! `task_acceptance`, `plan_change`) и реализация `OfficeApprovalBackend` для
//! `berry_tools::ApprovalBackend`.

use std::str::FromStr;
use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{
    STREAM_APPROVAL_REQUESTED, STREAM_APPROVAL_RESOLVED, TURN_WAITING_HUMAN, append_stream_event,
    approval_requested_data, approval_resolved_data, enqueue_resume_turn, get_session_by_id,
    get_turn_opt,
};
use berry_core::{AppError, Result, Settings, redact_value};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use berry_tools::{ApprovalBackend, QuestionDecision, ToolApprovalRequest};
use chrono::{DateTime, Duration, Utc};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    APPROVAL_APPROVED, APPROVAL_CANCELLED, APPROVAL_DENIED, APPROVAL_EXPIRED, APPROVAL_PENDING,
    ApprovalDecision, ApprovalKind, ApprovalStatus, EVENT_APPROVAL_APPROVED,
    EVENT_APPROVAL_CANCELLED, EVENT_APPROVAL_DENIED, EVENT_APPROVAL_EXPIRED,
    EVENT_APPROVAL_REQUESTED, EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED,
    EVENT_WORKFLOW_VERSION_APPROVED, EVENT_WORKFLOW_VERSION_EXPIRED,
    EVENT_WORKFLOW_VERSION_REJECTED, NotificationKind, PlanChangeHandler, RecipientResolver,
    TaskStatus, TurnWaitingHumanHooks,
};
use crate::models::{Approval, ApprovalQueueEntry};
use crate::notifications::{FanoutNotificationInput, fanout_notifications};
use crate::questions::{
    AskQuestionInput, QUESTION_COLUMNS, ask_question, cancel_pending_turn_questions,
    expire_question,
};
use crate::tasks::change_task_status;
use crate::workflow_signals::{active_run_id, signal_advance};

/// Специальное значение фильтра статуса для выборки всех подтверждений.
pub const APPROVAL_STATUS_ALL: &str = "all";
/// Размер страницы очереди подтверждений по умолчанию.
pub const DEFAULT_APPROVAL_LIMIT: i64 = 50;
/// Максимальный размер страницы очереди подтверждений.
pub const MAX_APPROVAL_LIMIT: i64 = 200;

pub(crate) const APPROVAL_COLUMNS: &str = "id, session_id, turn_id, tool_call_id, tool_name, \
    arguments, arguments_redacted, kind, task_id, step_id, plan_version_id, run_id, \
    execution_run_id, node_execution_id, summary, status, requested_at, expires_at, \
    decided_at, decided_by, comment";

pub(crate) const APPROVAL_COLUMNS_PREFIXED: &str = "a.id, a.session_id, a.turn_id, \
    a.tool_call_id, a.tool_name, a.arguments, a.arguments_redacted, a.kind, a.task_id, \
    a.step_id, a.plan_version_id, a.run_id, a.execution_run_id, a.node_execution_id, \
    a.summary, a.status, a.requested_at, a.expires_at, a.decided_at, a.decided_by, a.comment";

/// Входные параметры создания запроса подтверждения любого вида.
#[derive(Debug, Clone)]
pub struct RequestApprovalInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub kind: ApprovalKind,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub tool_call_id: Option<Uuid>,
    pub tool_name: Option<String>,
    pub arguments: Option<Value>,
    pub task_id: Option<Uuid>,
    pub step_id: Option<Uuid>,
    pub plan_version_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub execution_run_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub summary: Option<String>,
    pub deadline: Option<DateTime<Utc>>,
    pub timeout_seconds: Option<i64>,
    pub now: Option<DateTime<Utc>>,
}

/// Фильтр списка подтверждений для `GET /approvals`.
#[derive(Debug, Clone, Default)]
pub struct ApprovalListFilter {
    pub workspace_ids: Vec<Uuid>,
    pub visible_project_ids: Option<Vec<Uuid>>,
    pub project_id: Option<Uuid>,
    pub status: Option<String>,
    pub kind: Option<ApprovalKind>,
    pub limit: i64,
}

/// Входные параметры решения человека по подтверждению.
#[derive(Debug, Clone)]
pub struct DecideApprovalInput {
    pub workspace_id: Uuid,
    pub approval: Approval,
    pub decision: ApprovalDecision,
    pub decided_by: Uuid,
    pub comment: Option<String>,
    pub now: Option<DateTime<Utc>>,
}

/// Вычисляет срок истечения подтверждения с учётом дедлайна хода.
pub fn approval_expiry(
    now: DateTime<Utc>,
    timeout_seconds: i64,
    deadline: Option<DateTime<Utc>>,
) -> DateTime<Utc> {
    let expires = now + Duration::seconds(timeout_seconds.max(1));
    match deadline {
        Some(dl) if dl < expires => dl,
        _ => expires,
    }
}

/// Возвращает стандартный таймаут ожидания подтверждения из `Settings` для заданного `kind`.
pub fn default_approval_timeout(settings: &Settings, kind: ApprovalKind) -> i64 {
    match kind {
        ApprovalKind::TaskAcceptance => settings.office_acceptance_timeout_seconds,
        ApprovalKind::PlanChange => settings.workflow_plan_approval_timeout_seconds,
        ApprovalKind::ToolCall => settings.agent_approval_timeout_seconds,
    }
}

/// Проверяет инварианты ссылок подтверждения для каждого из 3 видов (`CHECK` constraints БД).
pub fn validate_approval_links(input: &RequestApprovalInput) -> Result<()> {
    match input.kind {
        ApprovalKind::PlanChange => {
            if input.task_id.is_none()
                || input.plan_version_id.is_none()
                || (input.run_id.is_none() && input.execution_run_id.is_none())
            {
                return Err(AppError::validation(
                    "Подтверждение версии плана требует ссылки на задачу, прогон и версию",
                ));
            }
        }
        ApprovalKind::ToolCall => {
            if input.session_id.is_none() || input.turn_id.is_none() {
                return Err(AppError::validation(
                    "Подтверждение вызова тулза требует ссылку на сессию и ход",
                ));
            }
            if input.tool_call_id.is_none() {
                return Err(AppError::validation(
                    "Подтверждение вызова тулза требует ссылку на вызов",
                ));
            }
        }
        ApprovalKind::TaskAcceptance => {
            if input.task_id.is_none()
                || (input.step_id.is_none() && input.node_execution_id.is_none())
            {
                return Err(AppError::validation(
                    "Подтверждение приёмки требует ссылку на задачу и узел/шаг",
                ));
            }
        }
    }
    Ok(())
}

/// Создаёт запрос подтверждения (`tool_call`, `task_acceptance` или `plan_change`),
/// сохраняет отредактированные аргументы, публикует `approval.requested` и событие потока.
pub async fn request_approval(
    conn: &mut PgConnection,
    settings: &Settings,
    input: RequestApprovalInput,
) -> Result<Approval> {
    validate_approval_links(&input)?;

    let timeout = input
        .timeout_seconds
        .unwrap_or_else(|| default_approval_timeout(settings, input.kind));
    let moment = input.now.unwrap_or_else(Utc::now);
    let expires_at = approval_expiry(moment, timeout, input.deadline);
    let redacted_args = input.arguments.as_ref().and_then(|v| {
        let masked = redact_value(v);
        if masked.is_object() {
            Some(masked)
        } else {
            None
        }
    });

    let id = Uuid::new_v4();
    let sql = format!(
        "INSERT INTO approvals ( \
            id, session_id, turn_id, tool_call_id, tool_name, arguments, arguments_redacted, \
            kind, task_id, step_id, plan_version_id, run_id, execution_run_id, \
            node_execution_id, summary, status, requested_at, expires_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18 \
         ) \
         RETURNING {APPROVAL_COLUMNS}"
    );
    let approval: Approval = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.session_id)
        .bind(input.turn_id)
        .bind(input.tool_call_id)
        .bind(&input.tool_name)
        .bind(&input.arguments)
        .bind(&redacted_args)
        .bind(input.kind.as_str())
        .bind(input.task_id)
        .bind(input.step_id)
        .bind(input.plan_version_id)
        .bind(input.run_id)
        .bind(input.execution_run_id)
        .bind(input.node_execution_id)
        .bind(&input.summary)
        .bind(APPROVAL_PENDING)
        .bind(moment)
        .bind(expires_at)
        .fetch_one(&mut *conn)
        .await?;

    let resolved_project_id = resolve_approval_project_id(
        conn,
        input.project_id,
        approval.session_id,
        approval.task_id,
    )
    .await?;
    let effective_run_id = approval.effective_run_id();

    let ev = PublishInput::new(
        EVENT_APPROVAL_REQUESTED,
        format!("approval:{}:requested", approval.id),
        json!({
            "entity_type": "approval",
            "entity_id": approval.id.to_string(),
            "kind": approval.kind.as_str(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": resolved_project_id.map(|p| p.to_string()),
            "session_id": approval.session_id.map(|s| s.to_string()),
            "turn_id": approval.turn_id.map(|t| t.to_string()),
            "tool_call_id": approval.tool_call_id.map(|c| c.to_string()),
            "tool_name": approval.tool_name,
            "task_id": approval.task_id.map(|t| t.to_string()),
            "step_id": approval.step_id.map(|s| s.to_string()),
            "node_execution_id": approval.node_execution_id.map(|n| n.to_string()),
            "run_id": effective_run_id.map(|r| r.to_string()),
            "plan_version_id": approval.plan_version_id.map(|v| v.to_string()),
            "status": APPROVAL_PENDING,
            "expires_at": approval.expires_at.to_rfc3339(),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id_opt(resolved_project_id)
    .with_task_id_opt(approval.task_id);
    let _ = publish_event(conn, &ev).await?;

    if let (Some(session_id), Some(turn_id)) = (approval.session_id, approval.turn_id) {
        let _ = append_stream_event(
            conn,
            session_id,
            turn_id,
            STREAM_APPROVAL_REQUESTED,
            approval_requested_data(
                approval.id,
                approval.kind.as_str(),
                turn_id,
                APPROVAL_PENDING,
                &approval.expires_at.to_rfc3339(),
                approval.tool_call_id,
                approval.tool_name.as_deref(),
            ),
        )
        .await?;
    }

    Ok(approval)
}

/// Загружает подтверждение по `id` или возвращает `None`.
pub async fn get_approval_opt(
    conn: &mut PgConnection,
    approval_id: Uuid,
) -> Result<Option<Approval>> {
    let sql = format!("SELECT {APPROVAL_COLUMNS} FROM approvals WHERE id = $1");
    let row: Option<Approval> = sqlx::query_as(&sql)
        .bind(approval_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Загружает подтверждение вместе с его `(workspace_id, project_id)` из сессии или задачи (404 если не найдено).
pub async fn get_approval_with_scope(
    conn: &mut PgConnection,
    approval_id: Uuid,
) -> Result<(Approval, Uuid, Uuid)> {
    let Some(approval) = get_approval_opt(conn, approval_id).await? else {
        return Err(AppError::not_found("Запрос подтверждения не найден"));
    };
    if let Some(session_id) = approval.session_id {
        let row: Option<(Uuid, Uuid)> =
            sqlx::query_as("SELECT workspace_id, project_id FROM agent_sessions WHERE id = $1")
                .bind(session_id)
                .fetch_optional(&mut *conn)
                .await?;
        let Some((ws, proj)) = row else {
            return Err(AppError::not_found("Запрос подтверждения не найден"));
        };
        return Ok((approval, ws, proj));
    }
    if let Some(task_id) = approval.task_id {
        let row: Option<(Uuid, Uuid)> =
            sqlx::query_as("SELECT workspace_id, project_id FROM tasks WHERE id = $1")
                .bind(task_id)
                .fetch_optional(&mut *conn)
                .await?;
        if let Some((ws, proj)) = row {
            return Ok((approval, ws, proj));
        }
    }
    Err(AppError::not_found("Запрос подтверждения не найден"))
}

#[derive(sqlx::FromRow)]
struct ApprovalWithProjectRow {
    #[sqlx(flatten)]
    approval: Approval,
    resolved_project_id: Uuid,
}

/// Возвращает список подтверждений с фильтрацией по `visible_project_ids`, `project_id`,
/// `status` (`"all"` или конкретный статус), `kind` и `limit`.
pub async fn list_approvals(
    conn: &mut PgConnection,
    filter: &ApprovalListFilter,
) -> Result<Vec<ApprovalQueueEntry>> {
    if filter.workspace_ids.is_empty() {
        return Ok(Vec::new());
    }
    if let Some(ref visible) = filter.visible_project_ids {
        if visible.is_empty() {
            return Ok(Vec::new());
        }
        if let Some(pid) = filter.project_id
            && !visible.contains(&pid)
        {
            return Ok(Vec::new());
        }
    }

    let status_filter: Option<ApprovalStatus> = match filter.status.as_deref() {
        None => Some(ApprovalStatus::Pending),
        Some(APPROVAL_STATUS_ALL) => None,
        Some(raw) => Some(ApprovalStatus::from_str(raw)?),
    };

    let clamped_limit = if filter.limit <= 0 {
        DEFAULT_APPROVAL_LIMIT
    } else {
        filter.limit.clamp(1, MAX_APPROVAL_LIMIT)
    };

    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(APPROVAL_COLUMNS_PREFIXED);
    qb.push(
        ", COALESCE(s.project_id, t.project_id) AS resolved_project_id \
         FROM approvals AS a \
         LEFT OUTER JOIN agent_sessions AS s ON s.id = a.session_id \
         LEFT OUTER JOIN tasks AS t ON t.id = a.task_id \
         WHERE COALESCE(s.project_id, t.project_id) IS NOT NULL ",
    );

    if let Some(project_id) = filter.project_id {
        qb.push(" AND ((s.workspace_id = ANY(");
        qb.push_bind(filter.workspace_ids.clone());
        qb.push(") AND s.project_id = ");
        qb.push_bind(project_id);
        qb.push(") OR (t.workspace_id = ANY(");
        qb.push_bind(filter.workspace_ids.clone());
        qb.push(") AND t.project_id = ");
        qb.push_bind(project_id);
        qb.push("))");
    } else if let Some(ref visible_projects) = filter.visible_project_ids {
        qb.push(" AND ((s.workspace_id = ANY(");
        qb.push_bind(filter.workspace_ids.clone());
        qb.push(") AND s.project_id = ANY(");
        qb.push_bind(visible_projects.clone());
        qb.push(")) OR (t.workspace_id = ANY(");
        qb.push_bind(filter.workspace_ids.clone());
        qb.push(") AND t.project_id = ANY(");
        qb.push_bind(visible_projects.clone());
        qb.push(")))");
    } else {
        qb.push(" AND COALESCE(s.workspace_id, t.workspace_id) = ANY(");
        qb.push_bind(filter.workspace_ids.clone());
        qb.push(")");
    }

    if let Some(st) = status_filter {
        qb.push(" AND a.status = ");
        qb.push_bind(st.as_str().to_string());
    }
    if let Some(kind) = filter.kind {
        qb.push(" AND a.kind = ");
        qb.push_bind(kind.as_str().to_string());
    }

    qb.push(" ORDER BY a.requested_at ASC, a.id ASC LIMIT ");
    qb.push_bind(clamped_limit);

    let rows: Vec<ApprovalWithProjectRow> = qb.build_query_as().fetch_all(&mut *conn).await?;
    Ok(rows
        .into_iter()
        .map(|row| ApprovalQueueEntry {
            approval: row.approval,
            project_id: row.resolved_project_id,
        })
        .collect())
}

/// Атомарно принимает решение человека (`approve` / `deny`) по подтверждению любого вида:
/// - при просрочке фиксирует `expired` (и `workflow_versions.expired` для `plan_change`)
///   в изолированной транзакции `isolated_pool` ДО возврата `409 Conflict`;
/// - атомарно обновляет строку (`WHERE id = $1 AND status = 'pending'`);
/// - публикует `approval.approved` / `approval.denied` и `STREAM_APPROVAL_RESOLVED`;
/// - возобновляет ход `waiting_human` (`agent.resume_turn`) и сигнализирует `execution.tick`;
/// - обрабатывает доменные переходы для `task_acceptance` и `plan_change`.
pub async fn decide_approval(
    conn: &mut PgConnection,
    isolated_pool: Option<&PgPool>,
    plan_handler: Option<&dyn PlanChangeHandler>,
    resolver: Option<&dyn RecipientResolver>,
    input: DecideApprovalInput,
) -> Result<Approval> {
    let moment = input.now.unwrap_or_else(Utc::now);

    if moment >= input.approval.expires_at {
        let expired = expire_approval_isolated(
            conn,
            isolated_pool,
            plan_handler,
            input.workspace_id,
            &input.approval,
            moment,
        )
        .await?;
        if expired {
            return Err(AppError::conflict("Срок ожидания подтверждения истёк"));
        }
        return Err(approval_conflict_error(input.approval.status));
    }

    let target_status = input.decision.target_status();
    let update_sql = format!(
        "UPDATE approvals \
         SET status = $2, decided_at = $3, decided_by = $4, comment = $5 \
         WHERE id = $1 AND status = $6 \
         RETURNING {APPROVAL_COLUMNS}"
    );
    let updated: Option<Approval> = sqlx::query_as(&update_sql)
        .bind(input.approval.id)
        .bind(target_status.as_str())
        .bind(moment)
        .bind(input.decided_by)
        .bind(&input.comment)
        .bind(APPROVAL_PENDING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(decided) = updated else {
        let current_status = get_approval_opt(conn, input.approval.id)
            .await?
            .map_or(input.approval.status, |a| a.status);
        return Err(approval_conflict_error(current_status));
    };

    let wait_seconds = (moment - decided.requested_at)
        .to_std()
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    metrics().inc_counter(
        "office_approvals_total",
        &[
            ("kind", decided.kind.as_str()),
            ("result", decided.status.as_str()),
        ],
    );
    metrics().observe_histogram(
        "office_approval_wait_seconds",
        &[("kind", decided.kind.as_str())],
        wait_seconds,
    );

    publish_approval_resolved(conn, input.workspace_id, &decided, None).await?;

    if let Some(turn_id) = decided.turn_id
        && let Some(turn) = get_turn_opt(conn, turn_id).await?
        && turn.status == TURN_WAITING_HUMAN
    {
        let _ = enqueue_resume_turn(conn, turn.id, turn.session_id, input.workspace_id).await?;
    }

    // Обработка доменных переходов по виду подтверждения.
    match decided.kind {
        ApprovalKind::PlanChange => {
            if let Some(version_id) = decided.plan_version_id {
                if let Some(handler) = plan_handler {
                    handler
                        .on_plan_change_decided(
                            conn,
                            input.workspace_id,
                            version_id,
                            input.decision,
                            input.decided_by,
                            moment,
                        )
                        .await?;
                } else {
                    apply_plan_change_decision_sql(
                        conn,
                        input.workspace_id,
                        version_id,
                        input.decision,
                        input.decided_by,
                        moment,
                    )
                    .await?;
                }
            }
        }
        ApprovalKind::TaskAcceptance => {
            if let Some(task_id) = decided.task_id {
                let has_active_run = active_run_id(conn, task_id).await?.is_some();
                if !has_active_run {
                    apply_standalone_acceptance_transition(
                        conn,
                        resolver,
                        input.workspace_id,
                        task_id,
                        input.decision,
                        decided.turn_id.is_some(),
                    )
                    .await?;
                }
            }
        }
        ApprovalKind::ToolCall => {}
    }

    if let Some(task_id) = decided.task_id {
        let _ = signal_advance(conn, input.workspace_id, task_id).await?;
    }

    Ok(decided)
}

/// Переводит подтверждение в `expired`, публикует событие и будит приостановленный ход.
pub async fn expire_approval(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    approval_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<Approval> {
    let moment = now.unwrap_or_else(Utc::now);
    let (stored, transitioned) =
        expire_approval_inner(conn, workspace_id, approval_id, moment).await?;
    if transitioned {
        if let Some(turn_id) = stored.turn_id
            && let Some(turn) = get_turn_opt(conn, turn_id).await?
            && turn.status == TURN_WAITING_HUMAN
        {
            let _ = enqueue_resume_turn(conn, turn.id, turn.session_id, workspace_id).await?;
        }
        if let Some(task_id) = stored.task_id {
            let _ = signal_advance(conn, workspace_id, task_id).await?;
        }
    }
    Ok(stored)
}

/// Переводит ожидающее подтверждение в `cancelled` и публикует `approval.cancelled`.
pub async fn cancel_approval(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    approval_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<Approval> {
    let moment = now.unwrap_or_else(Utc::now);
    let update_sql = format!(
        "UPDATE approvals \
         SET status = $2, decided_at = $3 \
         WHERE id = $1 AND status = $4 \
         RETURNING {APPROVAL_COLUMNS}"
    );
    let updated: Option<Approval> = sqlx::query_as(&update_sql)
        .bind(approval_id)
        .bind(APPROVAL_CANCELLED)
        .bind(moment)
        .bind(APPROVAL_PENDING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(stored) = updated else {
        return get_approval_opt(conn, approval_id)
            .await?
            .ok_or_else(|| AppError::not_found("Запрос подтверждения не найден"));
    };
    publish_approval_resolved(conn, workspace_id, &stored, None).await?;
    Ok(stored)
}

/// Отменяет все ожидающие подтверждения конкретного хода (`turn_id`).
pub async fn cancel_pending_turn_approvals(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    turn_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<u64> {
    let ids: Vec<Uuid> =
        sqlx::query_scalar("SELECT id FROM approvals WHERE turn_id = $1 AND status = $2")
            .bind(turn_id)
            .bind(APPROVAL_PENDING)
            .fetch_all(&mut *conn)
            .await?;

    let moment = now.unwrap_or_else(Utc::now);
    let mut cancelled = 0u64;
    for id in ids {
        let stored = cancel_approval(conn, workspace_id, id, Some(moment)).await?;
        if stored.status == ApprovalStatus::Cancelled {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Отменяет все ожидающие подтверждения конкретного узла (`node_execution_id`).
pub async fn cancel_node_approvals(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    node_execution_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<u64> {
    let ids: Vec<Uuid> =
        sqlx::query_scalar("SELECT id FROM approvals WHERE node_execution_id = $1 AND status = $2")
            .bind(node_execution_id)
            .bind(APPROVAL_PENDING)
            .fetch_all(&mut *conn)
            .await?;

    let moment = now.unwrap_or_else(Utc::now);
    let mut cancelled = 0u64;
    for id in ids {
        let stored = cancel_approval(conn, workspace_id, id, Some(moment)).await?;
        if stored.status == ApprovalStatus::Cancelled {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Возвращает все подтверждения задачи (по `task_id` и связанным `step_id`).
pub async fn list_task_approvals(
    conn: &mut PgConnection,
    task_id: Uuid,
    step_ids: &[Uuid],
) -> Result<Vec<Approval>> {
    let rows: Vec<Approval> = if step_ids.is_empty() {
        let sql = format!(
            "SELECT {APPROVAL_COLUMNS} FROM approvals \
             WHERE task_id = $1 \
             ORDER BY requested_at ASC, id ASC"
        );
        sqlx::query_as(&sql)
            .bind(task_id)
            .fetch_all(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {APPROVAL_COLUMNS} FROM approvals \
             WHERE task_id = $1 OR step_id = ANY($2) \
             ORDER BY requested_at ASC, id ASC"
        );
        sqlx::query_as(&sql)
            .bind(task_id)
            .bind(step_ids)
            .fetch_all(&mut *conn)
            .await?
    };
    Ok(rows)
}

/// Отменяет все ожидающие подтверждения задачи (и её шагов).
pub async fn cancel_task_approvals(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
    step_ids: &[Uuid],
    now: Option<DateTime<Utc>>,
) -> Result<u64> {
    let moment = now.unwrap_or_else(Utc::now);
    let approvals = list_task_approvals(conn, task_id, step_ids).await?;
    let mut cancelled = 0u64;
    for item in approvals {
        if item.status != ApprovalStatus::Pending {
            continue;
        }
        let stored = cancel_approval(conn, workspace_id, item.id, Some(moment)).await?;
        if stored.status == ApprovalStatus::Cancelled {
            cancelled += 1;
        }
    }
    Ok(cancelled)
}

/// Протухает все просроченные `pending`-подтверждения (`expires_at <= now`).
pub async fn expire_overdue_approvals(
    conn: &mut PgConnection,
    plan_handler: Option<&dyn PlanChangeHandler>,
    now: Option<DateTime<Utc>>,
) -> Result<Vec<Approval>> {
    let moment = now.unwrap_or_else(Utc::now);
    let rows: Vec<(Uuid, Option<Uuid>)> = sqlx::query_as(
        "SELECT a.id, COALESCE(s.workspace_id, t.workspace_id) \
         FROM approvals AS a \
         LEFT OUTER JOIN agent_sessions AS s ON s.id = a.session_id \
         LEFT OUTER JOIN tasks AS t ON t.id = a.task_id \
         WHERE a.status = $1 AND a.expires_at <= $2 \
         ORDER BY a.expires_at ASC, a.id ASC",
    )
    .bind(APPROVAL_PENDING)
    .bind(moment)
    .fetch_all(&mut *conn)
    .await?;

    let mut expired = Vec::with_capacity(rows.len());
    for (approval_id, ws_opt) in rows {
        let Some(workspace_id) = ws_opt else {
            continue;
        };
        let (stored, changed) =
            expire_approval_inner(conn, workspace_id, approval_id, moment).await?;
        if !changed {
            continue;
        }
        if stored.kind == ApprovalKind::PlanChange
            && let Some(version_id) = stored.plan_version_id
        {
            if let Some(handler) = plan_handler {
                handler
                    .on_plan_change_expired(conn, workspace_id, version_id, moment)
                    .await?;
            } else {
                expire_plan_version_sql(conn, workspace_id, version_id, moment).await?;
            }
        }
        if let Some(turn_id) = stored.turn_id
            && let Some(turn) = get_turn_opt(conn, turn_id).await?
            && turn.status == TURN_WAITING_HUMAN
        {
            let _ = enqueue_resume_turn(conn, turn.id, turn.session_id, workspace_id).await?;
        }
        if let Some(task_id) = stored.task_id {
            let _ = signal_advance(conn, workspace_id, task_id).await?;
        }
        expired.push(stored);
    }
    Ok(expired)
}

// --- Реализация `OfficeApprovalBackend` для `berry_tools::ApprovalBackend` ---

/// Реализация `berry_tools::ApprovalBackend` поверх таблицы `approvals` и durable suspend/resume.
#[derive(Clone)]
pub struct OfficeApprovalBackend {
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
    turn_hooks: Option<Arc<dyn TurnWaitingHumanHooks>>,
}

impl std::fmt::Debug for OfficeApprovalBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("OfficeApprovalBackend")
            .field("has_recipients", &self.recipients.is_some())
            .field("has_turn_hooks", &self.turn_hooks.is_some())
            .finish()
    }
}

impl OfficeApprovalBackend {
    /// Создаёт бэкенд подтверждений с конфигурацией и опциональными хуками.
    pub fn new(
        settings: Arc<Settings>,
        recipients: Option<Arc<dyn RecipientResolver>>,
        turn_hooks: Option<Arc<dyn TurnWaitingHumanHooks>>,
    ) -> Self {
        Self {
            settings,
            recipients,
            turn_hooks,
        }
    }

    /// Создаёт подтверждение приёмки задачи (`request_acceptance`) в фазе 2 durable suspend.
    pub async fn create_acceptance_approval(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        session_id: Uuid,
        turn_id: Uuid,
        summary: &str,
        deadline: Option<DateTime<Utc>>,
    ) -> Result<Uuid> {
        let agent_session = get_session_by_id(conn, session_id)
            .await?
            .ok_or_else(|| AppError::validation("Приёмка требует существующую сессию"))?;
        let task_id = agent_session
            .task_id
            .ok_or_else(|| AppError::validation("Приёмка требует задачу в контексте сессии"))?;
        let execution_run_id =
            lookup_execution_run_id(conn, agent_session.node_execution_id).await?;

        let approval = request_approval(
            conn,
            &self.settings,
            RequestApprovalInput {
                workspace_id,
                project_id: Some(agent_session.project_id),
                kind: ApprovalKind::TaskAcceptance,
                session_id: Some(session_id),
                turn_id: Some(turn_id),
                tool_call_id: None,
                tool_name: None,
                arguments: None,
                task_id: Some(task_id),
                step_id: agent_session.step_id,
                plan_version_id: None,
                run_id: None,
                execution_run_id,
                node_execution_id: agent_session.node_execution_id,
                summary: Some(summary.to_string()),
                deadline,
                timeout_seconds: None,
                now: None,
            },
        )
        .await?;

        let status_raw: Option<String> =
            sqlx::query_scalar("SELECT status FROM tasks WHERE id = $1")
                .bind(task_id)
                .fetch_optional(&mut *conn)
                .await?;
        if let Some(raw) = status_raw
            && let Ok(st) = raw.parse::<TaskStatus>()
            && !st.is_final()
        {
            let _ = change_task_status(
                conn,
                self.recipients.as_deref(),
                workspace_id,
                task_id,
                TaskStatus::AwaitingAcceptance,
                None,
            )
            .await?;
        }

        if let Some(ref resolver) = self.recipients {
            let _ = fanout_notifications(
                conn,
                resolver.as_ref(),
                FanoutNotificationInput {
                    workspace_id,
                    project_id: Some(agent_session.project_id),
                    kind: NotificationKind::AcceptanceRequested,
                    task_id: Some(task_id),
                    question_id: None,
                    approval_id: Some(approval.id),
                    imp_id: None,
                    actor: None,
                },
            )
            .await?;
        }

        if let Some(ref hooks) = self.turn_hooks {
            hooks
                .on_waiting_human(conn, turn_id, "task_acceptance")
                .await?;
        }

        Ok(approval.id)
    }

    /// Создаёт вопрос человеку (`ask_human`) в фазе 2 durable suspend.
    #[allow(clippy::too_many_arguments)]
    pub async fn create_question_for_turn(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        session_id: Uuid,
        turn_id: Uuid,
        question: &str,
        context: Option<String>,
        deadline: Option<DateTime<Utc>>,
    ) -> Result<Uuid> {
        let agent_session = get_session_by_id(conn, session_id)
            .await?
            .ok_or_else(|| AppError::validation("Вопрос человеку требует существующую сессию"))?;
        let task_id = agent_session.task_id.ok_or_else(|| {
            AppError::validation("Вопрос человеку требует задачу в контексте сессии")
        })?;

        let record = ask_question(
            conn,
            &self.settings,
            self.recipients.as_deref(),
            AskQuestionInput {
                workspace_id,
                project_id: agent_session.project_id,
                task_id,
                step_id: agent_session.step_id,
                node_execution_id: agent_session.node_execution_id,
                session_id: Some(session_id),
                turn_id: Some(turn_id),
                question: question.to_string(),
                context,
                deadline,
                timeout_seconds: None,
                now: None,
            },
        )
        .await?;

        if let Some(ref hooks) = self.turn_hooks {
            hooks.on_waiting_human(conn, turn_id, "question").await?;
        }

        Ok(record.id)
    }

    /// Уведомляет подключённые хуки о возобновлении хода из `waiting_human`.
    pub async fn notify_turn_resumed(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
        if let Some(ref hooks) = self.turn_hooks {
            hooks.on_resumed(conn, turn_id).await?;
        }
        Ok(())
    }
}

#[async_trait]
impl ApprovalBackend for OfficeApprovalBackend {
    async fn request_tool_approval(
        &self,
        conn: &mut PgConnection,
        req: ToolApprovalRequest,
    ) -> Result<Uuid> {
        let agent_session = get_session_by_id(conn, req.session_id).await?;
        let task_id = agent_session.as_ref().and_then(|s| s.task_id);
        let step_id = agent_session.as_ref().and_then(|s| s.step_id);
        let node_execution_id = agent_session.as_ref().and_then(|s| s.node_execution_id);
        let project_id = agent_session.as_ref().map(|s| s.project_id);
        let execution_run_id = lookup_execution_run_id(conn, node_execution_id).await?;
        let stored_redacted: Option<Value> =
            sqlx::query_scalar("SELECT arguments_redacted FROM agent_tool_calls WHERE id = $1")
                .bind(req.tool_call_id)
                .fetch_optional(&mut *conn)
                .await?
                .flatten();
        let safe_arguments = stored_redacted.unwrap_or_else(|| redact_value(&req.arguments));

        let approval = request_approval(
            conn,
            &self.settings,
            RequestApprovalInput {
                workspace_id: req.workspace_id,
                project_id,
                kind: ApprovalKind::ToolCall,
                session_id: Some(req.session_id),
                turn_id: Some(req.turn_id),
                tool_call_id: Some(req.tool_call_id),
                tool_name: Some(req.tool_name),
                arguments: Some(safe_arguments),
                task_id,
                step_id,
                plan_version_id: None,
                run_id: None,
                execution_run_id,
                node_execution_id,
                summary: None,
                deadline: req.deadline,
                timeout_seconds: None,
                now: None,
            },
        )
        .await?;

        if let (Some(proj_id), Some(resolver)) = (project_id, self.recipients.as_deref()) {
            let _ = fanout_notifications(
                conn,
                resolver,
                FanoutNotificationInput {
                    workspace_id: req.workspace_id,
                    project_id: Some(proj_id),
                    kind: NotificationKind::ApprovalRequested,
                    task_id,
                    question_id: None,
                    approval_id: Some(approval.id),
                    imp_id: None,
                    actor: None,
                },
            )
            .await?;
        }

        if let Some(ref hooks) = self.turn_hooks {
            hooks
                .on_waiting_human(conn, req.turn_id, "tool_call")
                .await?;
        }

        Ok(approval.id)
    }

    async fn check_tool_approval(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        approval_id: Uuid,
    ) -> Result<Option<berry_tools::ApprovalDecision>> {
        let Some(mut approval) = get_approval_opt(conn, approval_id).await? else {
            return Ok(None);
        };
        if approval.status == ApprovalStatus::Pending && Utc::now() >= approval.expires_at {
            let (expired, _) =
                expire_approval_inner(conn, workspace_id, approval_id, Utc::now()).await?;
            approval = expired;
        }
        Ok(Some(berry_tools::ApprovalDecision {
            id: approval.id,
            status: approval.status.as_str().to_string(),
            comment: approval.comment,
            expires_at: Some(approval.expires_at),
        }))
    }

    async fn cancel_tool_approvals(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        turn_id: Uuid,
    ) -> Result<u64> {
        let approvals = cancel_pending_turn_approvals(conn, workspace_id, turn_id, None).await?;
        let questions = cancel_pending_turn_questions(conn, turn_id).await?;
        Ok(approvals + questions)
    }

    async fn check_question(
        &self,
        conn: &mut PgConnection,
        _workspace_id: Uuid,
        turn_id: Uuid,
    ) -> Result<Option<QuestionDecision>> {
        let sql = format!(
            "SELECT {QUESTION_COLUMNS} FROM questions \
             WHERE turn_id = $1 \
             ORDER BY asked_at DESC, id DESC \
             LIMIT 1"
        );
        let Some(mut q): Option<crate::models::Question> = sqlx::query_as(&sql)
            .bind(turn_id)
            .fetch_optional(&mut *conn)
            .await?
        else {
            return Ok(None);
        };

        if q.status == crate::contracts::QuestionStatus::Pending && Utc::now() >= q.expires_at {
            q = expire_question(conn, q.id).await?;
        }

        Ok(Some(QuestionDecision {
            id: q.id,
            status: q.status.as_str().to_string(),
            answer: q.answer,
            answered_by: q.answered_by,
            expires_at: Some(q.expires_at),
        }))
    }

    async fn finalize_acceptance_decision(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        approval_id: Uuid,
    ) -> Result<Value> {
        let Some(approval) = get_approval_opt(conn, approval_id).await? else {
            return Ok(json!({
                "approval_id": approval_id.to_string(),
                "status": APPROVAL_DENIED,
                "task_status": TaskStatus::InProgress.as_str(),
                "comment": "",
            }));
        };

        let mut task_status = TaskStatus::InProgress;
        if let Some(task_id) = approval.task_id {
            let current_raw: Option<String> =
                sqlx::query_scalar("SELECT status FROM tasks WHERE id = $1")
                    .bind(task_id)
                    .fetch_optional(&mut *conn)
                    .await?;
            if let Some(raw) = current_raw
                && let Ok(current) = raw.parse::<TaskStatus>()
            {
                task_status = current;
                if approval.status == ApprovalStatus::Approved && !current.is_final() {
                    let updated = change_task_status(
                        conn,
                        self.recipients.as_deref(),
                        workspace_id,
                        task_id,
                        TaskStatus::Done,
                        None,
                    )
                    .await?;
                    task_status = updated.status;
                } else if approval.status == ApprovalStatus::Denied
                    && current == TaskStatus::AwaitingAcceptance
                {
                    let updated = change_task_status(
                        conn,
                        self.recipients.as_deref(),
                        workspace_id,
                        task_id,
                        TaskStatus::InProgress,
                        None,
                    )
                    .await?;
                    task_status = updated.status;
                }
            }
        }

        Ok(json!({
            "approval_id": approval.id.to_string(),
            "status": approval.status.as_str(),
            "task_status": task_status.as_str(),
            "comment": approval.comment.unwrap_or_default(),
        }))
    }
}

// --- Внутренние вспомогательные функции ---

fn approval_conflict_error(status: ApprovalStatus) -> AppError {
    if status == ApprovalStatus::Expired {
        AppError::conflict("Срок ожидания подтверждения истёк")
    } else {
        AppError::conflict("По запросу подтверждения уже принято решение")
    }
}

async fn resolve_approval_project_id(
    conn: &mut PgConnection,
    explicit: Option<Uuid>,
    session_id: Option<Uuid>,
    task_id: Option<Uuid>,
) -> Result<Option<Uuid>> {
    if explicit.is_some() {
        return Ok(explicit);
    }
    if let Some(sid) = session_id {
        let proj: Option<Uuid> =
            sqlx::query_scalar("SELECT project_id FROM agent_sessions WHERE id = $1")
                .bind(sid)
                .fetch_optional(&mut *conn)
                .await?;
        if proj.is_some() {
            return Ok(proj);
        }
    }
    if let Some(tid) = task_id {
        let proj: Option<Uuid> = sqlx::query_scalar("SELECT project_id FROM tasks WHERE id = $1")
            .bind(tid)
            .fetch_optional(&mut *conn)
            .await?;
        return Ok(proj);
    }
    Ok(None)
}

async fn lookup_execution_run_id(
    conn: &mut PgConnection,
    node_execution_id: Option<Uuid>,
) -> Result<Option<Uuid>> {
    let Some(exec_id) = node_execution_id else {
        return Ok(None);
    };
    let run_id: Option<Uuid> =
        sqlx::query_scalar("SELECT run_id FROM node_executions WHERE id = $1")
            .bind(exec_id)
            .fetch_optional(&mut *conn)
            .await?;
    Ok(run_id)
}

async fn expire_approval_inner(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    approval_id: Uuid,
    moment: DateTime<Utc>,
) -> Result<(Approval, bool)> {
    let update_sql = format!(
        "UPDATE approvals \
         SET status = $2, decided_at = $3 \
         WHERE id = $1 AND status = $4 \
         RETURNING {APPROVAL_COLUMNS}"
    );
    let updated: Option<Approval> = sqlx::query_as(&update_sql)
        .bind(approval_id)
        .bind(APPROVAL_EXPIRED)
        .bind(moment)
        .bind(APPROVAL_PENDING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(stored) = updated else {
        let existing = get_approval_opt(conn, approval_id)
            .await?
            .ok_or_else(|| AppError::not_found("Запрос подтверждения не найден"))?;
        return Ok((existing, false));
    };

    let wait_seconds = (moment - stored.requested_at)
        .to_std()
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    metrics().inc_counter(
        "office_approvals_total",
        &[("kind", stored.kind.as_str()), ("result", APPROVAL_EXPIRED)],
    );
    metrics().observe_histogram(
        "office_approval_wait_seconds",
        &[("kind", stored.kind.as_str())],
        wait_seconds,
    );

    publish_approval_resolved(conn, workspace_id, &stored, None).await?;
    Ok((stored, true))
}

async fn expire_approval_isolated(
    conn: &mut PgConnection,
    isolated_pool: Option<&PgPool>,
    plan_handler: Option<&dyn PlanChangeHandler>,
    workspace_id: Uuid,
    approval: &Approval,
    moment: DateTime<Utc>,
) -> Result<bool> {
    if let Some(pool) = isolated_pool {
        let mut tx = pool.begin().await?;
        let exists: Option<Uuid> = sqlx::query_scalar("SELECT id FROM approvals WHERE id = $1")
            .bind(approval.id)
            .fetch_optional(&mut *tx)
            .await?;
        if exists.is_some() {
            let (stored, changed) =
                expire_approval_inner(&mut tx, workspace_id, approval.id, moment).await?;
            if changed {
                if stored.kind == ApprovalKind::PlanChange
                    && let Some(version_id) = stored.plan_version_id
                {
                    if let Some(handler) = plan_handler {
                        handler
                            .on_plan_change_expired(&mut tx, workspace_id, version_id, moment)
                            .await?;
                    } else {
                        expire_plan_version_sql(&mut tx, workspace_id, version_id, moment).await?;
                    }
                }
                if let Some(turn_id) = stored.turn_id
                    && let Some(turn) = get_turn_opt(&mut tx, turn_id).await?
                    && turn.status == TURN_WAITING_HUMAN
                {
                    let _ = enqueue_resume_turn(&mut tx, turn.id, turn.session_id, workspace_id)
                        .await?;
                }
                if let Some(task_id) = stored.task_id {
                    let _ = signal_advance(&mut tx, workspace_id, task_id).await?;
                }
            }
            tx.commit().await?;
            return Ok(stored.status == ApprovalStatus::Expired);
        }
        tx.rollback().await?;
    }

    // Fallback для юнит/интеграционных тестов в незакоммиченной транзакции.
    let (stored, changed) = expire_approval_inner(conn, workspace_id, approval.id, moment).await?;
    if changed
        && stored.kind == ApprovalKind::PlanChange
        && let Some(version_id) = stored.plan_version_id
    {
        if let Some(handler) = plan_handler {
            handler
                .on_plan_change_expired(conn, workspace_id, version_id, moment)
                .await?;
        } else {
            expire_plan_version_sql(conn, workspace_id, version_id, moment).await?;
        }
    }
    Ok(stored.status == ApprovalStatus::Expired)
}

async fn apply_standalone_acceptance_transition(
    conn: &mut PgConnection,
    resolver: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    task_id: Uuid,
    decision: ApprovalDecision,
    has_resuming_turn: bool,
) -> Result<()> {
    let status_raw: Option<String> = sqlx::query_scalar("SELECT status FROM tasks WHERE id = $1")
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(raw) = status_raw else {
        return Ok(());
    };
    let Ok(current) = raw.parse::<TaskStatus>() else {
        return Ok(());
    };
    if current.is_final() {
        return Ok(());
    }
    let next_status = match decision {
        ApprovalDecision::Approve => TaskStatus::Done,
        ApprovalDecision::Deny => {
            if current != TaskStatus::AwaitingAcceptance {
                return Ok(());
            }
            if has_resuming_turn {
                TaskStatus::InProgress
            } else {
                TaskStatus::Blocked
            }
        }
    };
    let _ = change_task_status(conn, resolver, workspace_id, task_id, next_status, None).await?;
    Ok(())
}

async fn apply_plan_change_decision_sql(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    version_id: Uuid,
    decision: ApprovalDecision,
    decided_by: Uuid,
    moment: DateTime<Utc>,
) -> Result<()> {
    let row: Option<(Uuid, i32, String, Option<Uuid>)> = sqlx::query_as(
        "SELECT plan_id, version, status, approval_id \
         FROM workflow_versions WHERE id = $1 FOR UPDATE",
    )
    .bind(version_id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((plan_id, version_num, current_status, approval_id)) = row else {
        return Ok(());
    };
    if current_status != "pending_approval" {
        return Ok(());
    }

    let plan_row: Option<(Uuid, Uuid)> =
        sqlx::query_as("SELECT project_id, task_id FROM workflow_plans WHERE id = $1")
            .bind(plan_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some((project_id, task_id)) = plan_row else {
        return Ok(());
    };

    let (next_status, event_type, previous_version_id) = match decision {
        ApprovalDecision::Approve => {
            let prev_id: Option<Uuid> = sqlx::query_scalar(
                "UPDATE workflow_versions SET status = 'superseded' \
                 WHERE plan_id = $1 AND status = 'active' \
                 RETURNING id",
            )
            .bind(plan_id)
            .fetch_optional(&mut *conn)
            .await?;
            ("active", EVENT_WORKFLOW_VERSION_APPROVED, prev_id)
        }
        ApprovalDecision::Deny => ("rejected", EVENT_WORKFLOW_VERSION_REJECTED, None),
    };

    sqlx::query(
        "UPDATE workflow_versions \
         SET status = $2, decided_by = $3, decided_at = $4 \
         WHERE id = $1",
    )
    .bind(version_id)
    .bind(next_status)
    .bind(decided_by)
    .bind(moment)
    .execute(&mut *conn)
    .await?;

    let ev = PublishInput::new(
        event_type,
        format!("workflow_version:{version_id}:{next_status}"),
        json!({
            "entity_type": "workflow_version",
            "entity_id": version_id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "task_id": task_id.to_string(),
            "plan_id": plan_id.to_string(),
            "version": version_num,
            "status": next_status,
            "approval_id": approval_id.map(|a| a.to_string()),
            "decided_by": decided_by.to_string(),
            "previous_version_id": previous_version_id.map(|p| p.to_string()),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
    .with_task_id(task_id);
    let _ = publish_event(conn, &ev).await?;

    if decision == ApprovalDecision::Approve {
        let active_run: Option<(Uuid, Uuid)> = sqlx::query_as(
            "SELECT id, version_id FROM execution_runs \
             WHERE task_id = $1 AND finished_at IS NULL \
             LIMIT 1 FOR UPDATE",
        )
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some((run_id, prev_run_version)) = active_run {
            sqlx::query("UPDATE execution_runs SET version_id = $2, updated_at = $3 WHERE id = $1")
                .bind(run_id)
                .bind(version_id)
                .bind(moment)
                .execute(&mut *conn)
                .await?;

            let act_ev = PublishInput::new(
                EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED,
                format!("execution_run:{run_id}:version:{version_id}"),
                json!({
                    "entity_type": "execution_run",
                    "entity_id": run_id.to_string(),
                    "workspace_id": workspace_id.to_string(),
                    "project_id": project_id.to_string(),
                    "task_id": task_id.to_string(),
                    "run_id": run_id.to_string(),
                    "plan_id": plan_id.to_string(),
                    "previous_version_id": prev_run_version.to_string(),
                    "version_id": version_id.to_string(),
                    "version": version_num,
                }),
            )
            .with_workspace_id(workspace_id)
            .with_project_id(project_id)
            .with_task_id(task_id);
            let _ = publish_event(conn, &act_ev).await?;
        }
    }

    Ok(())
}

async fn expire_plan_version_sql(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    version_id: Uuid,
    moment: DateTime<Utc>,
) -> Result<()> {
    let row: Option<(Uuid, i32, String, Option<Uuid>)> = sqlx::query_as(
        "SELECT plan_id, version, status, approval_id \
         FROM workflow_versions WHERE id = $1 FOR UPDATE",
    )
    .bind(version_id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((plan_id, version_num, current_status, approval_id)) = row else {
        return Ok(());
    };
    if current_status != "pending_approval" {
        return Ok(());
    }

    sqlx::query(
        "UPDATE workflow_versions \
         SET status = 'expired', decided_by = NULL, decided_at = $2 \
         WHERE id = $1",
    )
    .bind(version_id)
    .bind(moment)
    .execute(&mut *conn)
    .await?;

    let plan_row: Option<(Uuid, Uuid)> =
        sqlx::query_as("SELECT project_id, task_id FROM workflow_plans WHERE id = $1")
            .bind(plan_id)
            .fetch_optional(&mut *conn)
            .await?;
    if let Some((project_id, task_id)) = plan_row {
        let ev = PublishInput::new(
            EVENT_WORKFLOW_VERSION_EXPIRED,
            format!("workflow_version:{version_id}:expired"),
            json!({
                "entity_type": "workflow_version",
                "entity_id": version_id.to_string(),
                "workspace_id": workspace_id.to_string(),
                "project_id": project_id.to_string(),
                "task_id": task_id.to_string(),
                "plan_id": plan_id.to_string(),
                "version": version_num,
                "status": "expired",
                "approval_id": approval_id.map(|a| a.to_string()),
                "decided_by": Option::<String>::None,
                "previous_version_id": Option::<String>::None,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id)
        .with_task_id(task_id);
        let _ = publish_event(conn, &ev).await?;
    }

    Ok(())
}

async fn publish_approval_resolved(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    approval: &Approval,
    explicit_project_id: Option<Uuid>,
) -> Result<()> {
    let (event_type, suffix) = match approval.status {
        ApprovalStatus::Approved => (EVENT_APPROVAL_APPROVED, APPROVAL_APPROVED),
        ApprovalStatus::Denied => (EVENT_APPROVAL_DENIED, APPROVAL_DENIED),
        ApprovalStatus::Expired => (EVENT_APPROVAL_EXPIRED, APPROVAL_EXPIRED),
        ApprovalStatus::Cancelled => (EVENT_APPROVAL_CANCELLED, APPROVAL_CANCELLED),
        ApprovalStatus::Pending => return Ok(()),
    };

    let resolved_project_id = resolve_approval_project_id(
        conn,
        explicit_project_id,
        approval.session_id,
        approval.task_id,
    )
    .await?;
    let effective_run_id = approval.effective_run_id();
    let comment_len = approval.comment.as_deref().map_or(0, |s| s.chars().count());

    let ev = PublishInput::new(
        event_type,
        format!("approval:{}:{suffix}", approval.id),
        json!({
            "entity_type": "approval",
            "entity_id": approval.id.to_string(),
            "kind": approval.kind.as_str(),
            "workspace_id": workspace_id.to_string(),
            "project_id": resolved_project_id.map(|p| p.to_string()),
            "session_id": approval.session_id.map(|s| s.to_string()),
            "turn_id": approval.turn_id.map(|t| t.to_string()),
            "tool_call_id": approval.tool_call_id.map(|c| c.to_string()),
            "tool_name": approval.tool_name,
            "task_id": approval.task_id.map(|t| t.to_string()),
            "step_id": approval.step_id.map(|s| s.to_string()),
            "node_execution_id": approval.node_execution_id.map(|n| n.to_string()),
            "run_id": effective_run_id.map(|r| r.to_string()),
            "plan_version_id": approval.plan_version_id.map(|v| v.to_string()),
            "status": approval.status.as_str(),
            "decided_by": approval.decided_by.map(|u| u.to_string()),
            "comment_length": comment_len,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(resolved_project_id)
    .with_task_id_opt(approval.task_id);
    let _ = publish_event(conn, &ev).await?;

    if let (Some(session_id), Some(turn_id)) = (approval.session_id, approval.turn_id) {
        let decided_at_str = approval.decided_at.map(|ts| ts.to_rfc3339());
        let decided_by_str = approval.decided_by.map(|u| u.to_string());
        let _ = append_stream_event(
            conn,
            session_id,
            turn_id,
            STREAM_APPROVAL_RESOLVED,
            approval_resolved_data(
                approval.id,
                approval.kind.as_str(),
                turn_id,
                approval.status.as_str(),
                approval.tool_call_id,
                approval.tool_name.as_deref(),
                decided_at_str.as_deref(),
                decided_by_str.as_deref(),
                approval.comment.as_deref(),
            ),
        )
        .await?;
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn empty_req(kind: ApprovalKind) -> RequestApprovalInput {
        RequestApprovalInput {
            workspace_id: Uuid::new_v4(),
            project_id: None,
            kind,
            session_id: None,
            turn_id: None,
            tool_call_id: None,
            tool_name: None,
            arguments: None,
            task_id: None,
            step_id: None,
            plan_version_id: None,
            run_id: None,
            execution_run_id: None,
            node_execution_id: None,
            summary: None,
            deadline: None,
            timeout_seconds: None,
            now: None,
        }
    }

    #[test]
    fn validates_all_three_approval_kinds_and_timeouts() {
        let mut tc = empty_req(ApprovalKind::ToolCall);
        assert!(validate_approval_links(&tc).is_err());
        tc.session_id = Some(Uuid::new_v4());
        tc.turn_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&tc).is_err());
        tc.tool_call_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&tc).is_ok());

        let mut acc = empty_req(ApprovalKind::TaskAcceptance);
        assert!(validate_approval_links(&acc).is_err());
        acc.task_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&acc).is_err());
        acc.node_execution_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&acc).is_ok());

        let mut plan = empty_req(ApprovalKind::PlanChange);
        assert!(validate_approval_links(&plan).is_err());
        plan.task_id = Some(Uuid::new_v4());
        plan.plan_version_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&plan).is_err());
        plan.execution_run_id = Some(Uuid::new_v4());
        assert!(validate_approval_links(&plan).is_ok());

        let settings = Settings::default();
        assert_eq!(
            default_approval_timeout(&settings, ApprovalKind::ToolCall),
            settings.agent_approval_timeout_seconds
        );
        assert_eq!(
            default_approval_timeout(&settings, ApprovalKind::TaskAcceptance),
            settings.office_acceptance_timeout_seconds
        );
        assert_eq!(
            default_approval_timeout(&settings, ApprovalKind::PlanChange),
            settings.workflow_plan_approval_timeout_seconds
        );
    }

    #[test]
    fn approval_expiry_and_safe_arguments_redact_secrets() {
        let now = Utc::now();
        let soon = now + Duration::seconds(30);
        assert_eq!(approval_expiry(now, 600, Some(soon)), soon);
        assert_eq!(
            approval_expiry(now, 600, None),
            now + Duration::seconds(600)
        );

        let approval = Approval {
            id: Uuid::new_v4(),
            session_id: Some(Uuid::new_v4()),
            turn_id: Some(Uuid::new_v4()),
            tool_call_id: Some(Uuid::new_v4()),
            tool_name: Some("shell_exec".to_string()),
            arguments: Some(
                json!({"command": "echo ok", "api_key": "sk-proj-1234567890abcdefghij"}),
            ),
            arguments_redacted: None,
            kind: ApprovalKind::ToolCall,
            task_id: None,
            step_id: None,
            plan_version_id: None,
            run_id: None,
            execution_run_id: None,
            node_execution_id: None,
            summary: None,
            status: ApprovalStatus::Pending,
            requested_at: now,
            expires_at: soon,
            decided_at: None,
            decided_by: None,
            comment: None,
        };
        let safe = approval.safe_arguments().unwrap();
        assert_eq!(safe["command"], "echo ok");
        assert_eq!(safe["api_key"], berry_core::MASK);
    }
}
