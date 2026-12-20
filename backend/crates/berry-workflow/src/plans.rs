//! Планы задач (`workflow_plans`) и неизменяемые версии (`workflow_versions`):
//! сохранение, согласование `plan_change` во время активного прогона, политика
//! `command_gate` при `shell_exec = approval_required` и `WorkflowPlanChangeHandler`.

use std::collections::HashSet;

use async_trait::async_trait;
use berry_core::{AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_office::{
    ApprovalDecision, ApprovalKind, FanoutNotificationInput, NotificationKind, PlanChangeHandler,
    RecipientResolver, RequestApprovalInput, fanout_notifications, request_approval,
    signal_advance,
};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    EVENT_WORKFLOW_PLAN_CREATED, EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED,
    EVENT_WORKFLOW_VERSION_APPROVED, EVENT_WORKFLOW_VERSION_CREATED,
    EVENT_WORKFLOW_VERSION_EXPIRED, EVENT_WORKFLOW_VERSION_REJECTED, NODE_EXEC_ACTIVE_STATUSES,
    PlanDefinition, RUN_ACTIVE_STATUSES, VERSION_ACTIVE, VERSION_EXPIRED, VERSION_REJECTED,
    VERSION_SUPERSEDED, VersionStatus,
};
use crate::models::{
    EXECUTION_RUN_COLUMNS, ExecutionRun, PlanSummaryView, WORKFLOW_PLAN_COLUMNS,
    WORKFLOW_VERSION_COLUMNS, WorkflowPlan, WorkflowPlanResponse, WorkflowVersion,
    WorkflowVersionView,
};
use crate::validation::{invalid_plan_error, validate_plan_change, validate_plan_raw};

/// Агрегат плана задачи с активной версией и упорядоченной историей версий.
#[derive(Debug, Clone)]
pub struct TaskPlan {
    pub plan: WorkflowPlan,
    pub active_version: Option<WorkflowVersion>,
    pub versions: Vec<WorkflowVersion>,
}

/// Входные параметры сохранения новой версии плана задачи.
#[derive(Debug, Clone)]
pub struct SaveWorkflowVersionInput {
    pub workspace_id: Uuid,
    pub task_id: Uuid,
    pub definition: Value,
    pub known_roles: HashSet<String>,
    pub created_by_step_id: Option<Uuid>,
    pub created_by_execution_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
    pub summary: Option<String>,
    pub from_approved_playbook: bool,
}

/// Возвращает внутренний агрегат плана задачи и все его версии.
pub async fn get_plan(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<TaskPlan> {
    let exists: Option<Uuid> =
        sqlx::query_scalar("SELECT id FROM tasks WHERE id = $1 AND workspace_id = $2")
            .bind(task_id)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?;
    if exists.is_none() {
        return Err(AppError::not_found("Задача не найдена"));
    }

    let plan_sql = format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE task_id = $1");
    let plan: WorkflowPlan = sqlx::query_as(&plan_sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("У задачи нет плана"))?;

    let versions_sql = format!(
        "SELECT {WORKFLOW_VERSION_COLUMNS} FROM workflow_versions \
         WHERE plan_id = $1 \
         ORDER BY version ASC"
    );
    let versions: Vec<WorkflowVersion> = sqlx::query_as(&versions_sql)
        .bind(plan.id)
        .fetch_all(&mut *conn)
        .await?;

    let active_version = versions
        .iter()
        .find(|v| v.status == VersionStatus::Active)
        .cloned();

    Ok(TaskPlan {
        plan,
        active_version,
        versions,
    })
}

/// Возвращает ответный DTO `WorkflowPlanResponse` для `GET /tasks/{task_id}/workflow`.
pub async fn get_task_workflow_plan(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<WorkflowPlanResponse> {
    let task_plan = get_plan(conn, workspace_id, task_id).await?;
    Ok(WorkflowPlanResponse {
        plan: PlanSummaryView {
            id: task_plan.plan.id,
            task_id: task_plan.plan.task_id,
            created_at: task_plan.plan.created_at,
        },
        active_version: task_plan
            .active_version
            .as_ref()
            .map(WorkflowVersionView::from),
        versions: task_plan
            .versions
            .iter()
            .map(WorkflowVersionView::from)
            .collect(),
    })
}

/// Возвращает активную версию плана (если есть).
pub async fn get_active_version(
    conn: &mut PgConnection,
    plan_id: Uuid,
) -> Result<Option<WorkflowVersion>> {
    let sql = format!(
        "SELECT {WORKFLOW_VERSION_COLUMNS} FROM workflow_versions \
         WHERE plan_id = $1 AND status = $2 \
         LIMIT 1"
    );
    let row: Option<WorkflowVersion> = sqlx::query_as(&sql)
        .bind(plan_id)
        .bind(VERSION_ACTIVE)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает версию плана по идентификатору (или `None`).
pub async fn get_version_opt(
    conn: &mut PgConnection,
    version_id: Uuid,
) -> Result<Option<WorkflowVersion>> {
    let sql = format!("SELECT {WORKFLOW_VERSION_COLUMNS} FROM workflow_versions WHERE id = $1");
    let row: Option<WorkflowVersion> = sqlx::query_as(&sql)
        .bind(version_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

pub(crate) async fn project_shell_exec_mode(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Option<String>> {
    let mode: Option<String> = sqlx::query_scalar(
        "SELECT mode FROM project_tool_policies \
         WHERE project_id = $1 AND tool_name = 'shell_exec' \
         LIMIT 1",
    )
    .bind(project_id)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(mode)
}

async fn active_run_for_task_locked(
    conn: &mut PgConnection,
    task_id: Uuid,
) -> Result<Option<ExecutionRun>> {
    let sql = format!(
        "SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs \
         WHERE task_id = $1 AND status = ANY($2) \
         LIMIT 1 \
         FOR UPDATE"
    );
    let row: Option<ExecutionRun> = sqlx::query_as(&sql)
        .bind(task_id)
        .bind(RUN_ACTIVE_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

async fn active_node_keys_for_run(conn: &mut PgConnection, run_id: Uuid) -> Result<Vec<String>> {
    let rows: Vec<String> = sqlx::query_scalar(
        "SELECT node_key FROM node_executions \
         WHERE run_id = $1 AND status = ANY($2)",
    )
    .bind(run_id)
    .bind(NODE_EXEC_ACTIVE_STATUSES)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

async fn check_plan_change_compatibility(
    conn: &mut PgConnection,
    active_run: &ExecutionRun,
    new_plan: &PlanDefinition,
) -> Result<()> {
    let Some(current_version) = get_version_opt(conn, active_run.version_id).await? else {
        return Ok(());
    };
    let active_keys = active_node_keys_for_run(conn, active_run.id).await?;
    if active_keys.is_empty() {
        return Ok(());
    }
    let current_plan: PlanDefinition = serde_json::from_value(current_version.definition)?;
    validate_plan_change(&current_plan, new_plan, &active_keys)
}

async fn supersede_active_versions(conn: &mut PgConnection, plan_id: Uuid) -> Result<Option<Uuid>> {
    let active_ids: Vec<Uuid> = sqlx::query_scalar(
        "SELECT id FROM workflow_versions \
         WHERE plan_id = $1 AND status = $2 \
         FOR UPDATE",
    )
    .bind(plan_id)
    .bind(VERSION_ACTIVE)
    .fetch_all(&mut *conn)
    .await?;

    let previous = active_ids.first().copied();
    if !active_ids.is_empty() {
        sqlx::query("UPDATE workflow_versions SET status = $2 WHERE id = ANY($1)")
            .bind(&active_ids)
            .bind(VERSION_SUPERSEDED)
            .execute(&mut *conn)
            .await?;
    }
    Ok(previous)
}

/// Сохраняет валидную версию DAG-плана задачи:
/// - проверяет все правила DAG + политику `shell_exec` для `command_gate`;
/// - при активном прогоне проверяет `validate_plan_change` (409 при конфликте),
///   создаёт версию в `pending_approval` и запрос `Approval(kind=plan_change)`;
/// - если агент предложил `command_gate` при `shell_exec = approval_required` вне
///   утверждённого плейбука, версия также остаётся в `pending_approval`;
/// - если активного прогона нет и доп. подтверждение не требуется — сразу активирует версию.
pub async fn save_workflow_version(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    input: SaveWorkflowVersionInput,
) -> Result<WorkflowVersion> {
    let task_project: Option<Uuid> = sqlx::query_scalar(
        "SELECT project_id FROM tasks WHERE id = $1 AND workspace_id = $2 FOR UPDATE",
    )
    .bind(input.task_id)
    .bind(input.workspace_id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(project_id) = task_project else {
        return Err(AppError::not_found("Задача не найдена"));
    };

    let shell_mode = project_shell_exec_mode(conn, project_id).await?;
    let shell_disabled = shell_mode.as_deref() == Some("disabled");

    let validation = validate_plan_raw(
        &input.definition,
        &input.known_roles,
        shell_disabled,
        settings,
    );
    let Some(parsed_plan) = validation.plan else {
        return Err(invalid_plan_error(&validation.problems));
    };
    if !validation.problems.is_empty() {
        return Err(invalid_plan_error(&validation.problems));
    }

    let active_run = active_run_for_task_locked(conn, input.task_id).await?;
    if let Some(ref run) = active_run {
        check_plan_change_compatibility(conn, run, &parsed_plan).await?;
    }

    let plan_sql = format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE task_id = $1");
    let existing_plan: Option<WorkflowPlan> = sqlx::query_as(&plan_sql)
        .bind(input.task_id)
        .fetch_optional(&mut *conn)
        .await?;

    let now = Utc::now();
    let plan = match existing_plan {
        Some(p) => p,
        None => {
            let plan_id = Uuid::new_v4();
            let insert_plan_sql = format!(
                "INSERT INTO workflow_plans (id, workspace_id, project_id, task_id, created_at, updated_at) \
                 VALUES ($1, $2, $3, $4, $5, $5) \
                 RETURNING {WORKFLOW_PLAN_COLUMNS}"
            );
            let created: WorkflowPlan = sqlx::query_as(&insert_plan_sql)
                .bind(plan_id)
                .bind(input.workspace_id)
                .bind(project_id)
                .bind(input.task_id)
                .bind(now)
                .fetch_one(&mut *conn)
                .await
                .map_err(|err| match &err {
                    sqlx::Error::Database(db) if db.code().as_deref() == Some("23505") => {
                        AppError::conflict("План задачи уже создан")
                    }
                    _ => AppError::from(err),
                })?;

            let ev = PublishInput::new(
                EVENT_WORKFLOW_PLAN_CREATED,
                format!("workflow_plan:{}:created", created.id),
                json!({
                    "entity_type": "workflow_plan",
                    "entity_id": created.id.to_string(),
                    "workspace_id": input.workspace_id.to_string(),
                    "project_id": project_id.to_string(),
                    "task_id": input.task_id.to_string(),
                }),
            )
            .with_workspace_id(input.workspace_id)
            .with_project_id(project_id)
            .with_task_id(input.task_id);
            let _ = publish_event(conn, &ev).await?;
            created
        }
    };

    let last_version: Option<i32> =
        sqlx::query_scalar("SELECT MAX(version) FROM workflow_versions WHERE plan_id = $1")
            .bind(plan.id)
            .fetch_one(&mut *conn)
            .await?;
    let next_version = last_version.unwrap_or(0) + 1;

    // Политика `command_gate`: если `shell_exec = approval_required` и план предложил агент
    // вне утверждённого плейбука, версия не становится активной без одобрения человека.
    let command_gate_needs_approval = parsed_plan.has_command_gate()
        && shell_mode.as_deref() == Some("approval_required")
        && input.created_by_user_id.is_none()
        && !input.from_approved_playbook;
    let needs_approval = active_run.is_some() || command_gate_needs_approval;
    let status = if needs_approval {
        VersionStatus::PendingApproval
    } else {
        VersionStatus::Active
    };

    if status == VersionStatus::Active {
        let _ = supersede_active_versions(conn, plan.id).await?;
    }

    let version_id = Uuid::new_v4();
    let def_json = serde_json::to_value(&parsed_plan)?;
    let insert_ver_sql = format!(
        "INSERT INTO workflow_versions ( \
            id, plan_id, version, status, definition, \
            created_by_step_id, created_by_execution_id, created_by_user_id, created_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) \
         RETURNING {WORKFLOW_VERSION_COLUMNS}"
    );
    let mut version: WorkflowVersion = sqlx::query_as(&insert_ver_sql)
        .bind(version_id)
        .bind(plan.id)
        .bind(next_version)
        .bind(status.as_str())
        .bind(&def_json)
        .bind(input.created_by_step_id)
        .bind(input.created_by_execution_id)
        .bind(input.created_by_user_id)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_VERSION_CREATED,
        format!("workflow_version:{}:created", version.id),
        json!({
            "entity_type": "workflow_version",
            "entity_id": version.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "task_id": input.task_id.to_string(),
            "plan_id": plan.id.to_string(),
            "version": version.version,
            "status": version.status.as_str(),
            "node_count": parsed_plan.nodes.len(),
            "edge_count": parsed_plan.edges.len(),
            "created_by_step_id": input.created_by_step_id.map(|u| u.to_string()),
            "created_by_user_id": input.created_by_user_id.map(|u| u.to_string()),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(project_id)
    .with_task_id(input.task_id);
    let _ = publish_event(conn, &ev).await?;

    if status == VersionStatus::PendingApproval
        && let Some(run) = active_run
    {
        let approval = request_approval(
            conn,
            settings,
            RequestApprovalInput {
                workspace_id: input.workspace_id,
                project_id: Some(project_id),
                kind: ApprovalKind::PlanChange,
                session_id: None,
                turn_id: None,
                tool_call_id: None,
                tool_name: None,
                arguments: None,
                task_id: Some(input.task_id),
                step_id: None,
                plan_version_id: Some(version.id),
                run_id: None,
                execution_run_id: Some(run.id),
                node_execution_id: None,
                summary: input.summary,
                deadline: None,
                timeout_seconds: Some(settings.workflow_plan_approval_timeout_seconds),
                now: Some(now),
            },
        )
        .await?;

        sqlx::query("UPDATE workflow_versions SET approval_id = $2 WHERE id = $1")
            .bind(version.id)
            .bind(approval.id)
            .execute(&mut *conn)
            .await?;
        version.approval_id = Some(approval.id);

        if let Some(res) = recipients {
            let _ = fanout_notifications(
                conn,
                res,
                FanoutNotificationInput {
                    workspace_id: input.workspace_id,
                    project_id: Some(project_id),
                    kind: NotificationKind::AcceptanceRequested,
                    task_id: Some(input.task_id),
                    question_id: None,
                    approval_id: Some(approval.id),
                    imp_id: None,
                    actor: None,
                },
            )
            .await?;
        } else {
            tracing::warn!(
                kind = NotificationKind::AcceptanceRequested.as_str(),
                task_id = %input.task_id,
                approval_id = %approval.id,
                workspace_id = %input.workspace_id,
                "workflow.notification_resolver_missing"
            );
        }
    }

    Ok(version)
}

/// Применяет решение человека (`approve`/`deny`) по версии плана `plan_version_id`:
/// при одобрении атомарно переключает `ExecutionRun.version_id` и публикует
/// `workflow.version_approved` + `workflow.plan_version_activated`.
pub async fn decide_version(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    plan_version_id: Uuid,
    decision: ApprovalDecision,
    decided_by: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<WorkflowVersion> {
    let moment = now.unwrap_or_else(Utc::now);

    let lock_ver_sql = format!(
        "SELECT {WORKFLOW_VERSION_COLUMNS} FROM workflow_versions WHERE id = $1 FOR UPDATE"
    );
    let locked_version: WorkflowVersion = sqlx::query_as(&lock_ver_sql)
        .bind(plan_version_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Версия плана не найдена"))?;

    let plan_sql = format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE id = $1");
    let plan: WorkflowPlan = sqlx::query_as(&plan_sql)
        .bind(locked_version.plan_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("План не найден"))?;

    let active_run = active_run_for_task_locked(conn, plan.task_id).await?;
    let mut previous_version_id: Option<Uuid> = None;

    let (target_status, event_type) = match decision {
        ApprovalDecision::Approve => {
            let new_plan: PlanDefinition =
                serde_json::from_value(locked_version.definition.clone())?;
            if let Some(ref run) = active_run {
                check_plan_change_compatibility(conn, run, &new_plan).await?;
            }
            previous_version_id = supersede_active_versions(conn, plan.id).await?;
            (VERSION_ACTIVE, EVENT_WORKFLOW_VERSION_APPROVED)
        }
        ApprovalDecision::Deny => (VERSION_REJECTED, EVENT_WORKFLOW_VERSION_REJECTED),
    };

    let update_ver_sql = format!(
        "UPDATE workflow_versions \
         SET status = $2, decided_by = $3, decided_at = $4 \
         WHERE id = $1 \
         RETURNING {WORKFLOW_VERSION_COLUMNS}"
    );
    let updated: WorkflowVersion = sqlx::query_as(&update_ver_sql)
        .bind(locked_version.id)
        .bind(target_status)
        .bind(decided_by)
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    let ev_ver = PublishInput::new(
        event_type,
        format!(
            "workflow_version:{}:{}",
            updated.id,
            updated.status.as_str()
        ),
        json!({
            "entity_type": "workflow_version",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": plan.project_id.to_string(),
            "task_id": plan.task_id.to_string(),
            "plan_id": plan.id.to_string(),
            "version": updated.version,
            "status": updated.status.as_str(),
            "approval_id": updated.approval_id.map(|u| u.to_string()),
            "decided_by": decided_by.map(|u| u.to_string()),
            "previous_version_id": previous_version_id.map(|u| u.to_string()),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(plan.project_id)
    .with_task_id(plan.task_id);
    let _ = publish_event(conn, &ev_ver).await?;

    if decision == ApprovalDecision::Approve
        && let Some(run) = active_run
    {
        let prev_run_version = run.version_id;
        sqlx::query("UPDATE execution_runs SET version_id = $2, updated_at = $3 WHERE id = $1")
            .bind(run.id)
            .bind(updated.id)
            .bind(moment)
            .execute(&mut *conn)
            .await?;

        let ev_act = PublishInput::new(
            EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED,
            format!("execution_run:{}:version:{}", run.id, updated.id),
            json!({
                "entity_type": "execution_run",
                "entity_id": run.id.to_string(),
                "workspace_id": workspace_id.to_string(),
                "project_id": plan.project_id.to_string(),
                "task_id": plan.task_id.to_string(),
                "run_id": run.id.to_string(),
                "plan_id": plan.id.to_string(),
                "previous_version_id": prev_run_version.to_string(),
                "version_id": updated.id.to_string(),
                "version": updated.version,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(plan.project_id)
        .with_task_id(plan.task_id);
        let _ = publish_event(conn, &ev_act).await?;
    }

    let _ = signal_advance(conn, workspace_id, plan.task_id).await?;
    Ok(updated)
}

/// Переводит просроченную версию плана `pending_approval` -> `expired` и публикует
/// `workflow.version_expired`.
pub async fn expire_version(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    plan_version_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<WorkflowVersion> {
    let moment = now.unwrap_or_else(Utc::now);
    let lock_sql = format!(
        "SELECT {WORKFLOW_VERSION_COLUMNS} FROM workflow_versions WHERE id = $1 FOR UPDATE"
    );
    let locked: WorkflowVersion = sqlx::query_as(&lock_sql)
        .bind(plan_version_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Версия плана не найдена"))?;

    if locked.status != VersionStatus::PendingApproval {
        return Ok(locked);
    }

    let plan_sql = format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE id = $1");
    let plan: WorkflowPlan = sqlx::query_as(&plan_sql)
        .bind(locked.plan_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("План не найден"))?;

    let update_sql = format!(
        "UPDATE workflow_versions \
         SET status = $2, decided_by = NULL, decided_at = $3 \
         WHERE id = $1 \
         RETURNING {WORKFLOW_VERSION_COLUMNS}"
    );
    let updated: WorkflowVersion = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(VERSION_EXPIRED)
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_VERSION_EXPIRED,
        format!("workflow_version:{}:{VERSION_EXPIRED}", updated.id),
        json!({
            "entity_type": "workflow_version",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": plan.project_id.to_string(),
            "task_id": plan.task_id.to_string(),
            "plan_id": plan.id.to_string(),
            "version": updated.version,
            "status": VERSION_EXPIRED,
            "approval_id": updated.approval_id.map(|u| u.to_string()),
            "decided_by": Value::Null,
            "previous_version_id": Value::Null,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(plan.project_id)
    .with_task_id(plan.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Обработчик решений по подтверждениям вида `plan_change` для `berry-office`.
#[derive(Debug, Default, Clone, Copy)]
pub struct WorkflowPlanChangeHandler;

#[async_trait]
impl PlanChangeHandler for WorkflowPlanChangeHandler {
    async fn on_plan_change_decided(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        plan_version_id: Uuid,
        decision: ApprovalDecision,
        decided_by: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()> {
        let _ = decide_version(
            conn,
            workspace_id,
            plan_version_id,
            decision,
            Some(decided_by),
            Some(now),
        )
        .await?;
        Ok(())
    }

    async fn on_plan_change_expired(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        plan_version_id: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()> {
        let _ = expire_version(conn, workspace_id, plan_version_id, Some(now)).await?;
        Ok(())
    }
}
