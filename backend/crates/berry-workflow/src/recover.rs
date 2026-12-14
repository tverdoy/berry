//! Единый цикл восстановления `execution.recover` (каждые 30 секунд) и обработчики
//! фоновых задач воркера (`ExecutionTickHandler`, `ExecutionRunNodeHandler`,
//! `ExecutionCancelHandler`, `ExecutionRecoverHandler`, `WorkflowNodeDeadLetterHook`).

use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{FINAL_TURN_STATUSES, TURN_WAITING_HUMAN, enqueue_resume_turn, get_turn_opt};
use berry_core::Result;
use berry_office::{
    APPROVAL_PENDING, Approval, ApprovalKind, ApprovalStatus, QUESTION_PENDING, Question,
    QuestionStatus, RecipientResolver, expire_approval, expire_question,
};
use berry_worker::{DeadLetterHook, JobContext, JobHandler, JobRecord, WorkerRegistry};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{NODE_EXEC_ACTIVE_STATUSES, NODE_EXEC_RUNNING, NodeExecStatus, RUN_RUNNING};
use crate::engine::{
    EXECUTION_CANCEL_JOB, EXECUTION_RUN_NODE_JOB, EXECUTION_TICK_JOB, LEGACY_WORKFLOW_ADVANCE_JOB,
    LEGACY_WORKFLOW_CANCEL_JOB, LEGACY_WORKFLOW_NODE_JOB, WorkflowNodeRunnerConfig,
    active_executions, cancel_execution_run, enqueue_tick, expire_node_execution,
    finish_execution_by_turn, get_execution_opt, get_run_opt, lose_node_executor,
    recompute_run_and_task_status, run_node_execution, tick_execution_run,
};
use crate::models::{EXECUTION_RUN_COLUMNS, ExecutionRun, NODE_EXECUTION_COLUMNS, NodeExecution};
use crate::plans::expire_version;

/// Каноническое имя периодической задачи восстановления.
pub const EXECUTION_RECOVER_JOB: &str = "execution.recover";
/// Обратно совместимое имя периодической задачи восстановления.
pub const LEGACY_WORKFLOW_RECOVER_JOB: &str = "workflow.recover";
/// Периодичность запуска `execution.recover` (секунды).
pub const RECOVER_INTERVAL_SECONDS: i32 = 30;

/// Итог одного прохода цикла восстановления `execution.recover`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RecoveryReport {
    pub attempts_lost: usize,
    pub attempts_expired: usize,
    pub attempts_finished: usize,
    pub runs_advanced: usize,
    pub questions_expired: usize,
    pub approvals_expired: usize,
    pub versions_expired: usize,
}

/// Восстанавливает зависшие узлы, просроченные ожидания и потерянные сигналы `execution.tick`.
pub async fn recover_executions(
    conn: &mut PgConnection,
    now: Option<DateTime<Utc>>,
) -> Result<RecoveryReport> {
    let moment = now.unwrap_or_else(Utc::now);
    let mut report = RecoveryReport::default();

    recover_running_nodes(conn, moment, &mut report).await?;
    recover_overdue_waits(conn, moment, &mut report).await?;
    recover_missed_ticks(conn, &mut report).await?;

    Ok(report)
}

async fn recover_running_nodes(
    conn: &mut PgConnection,
    now: DateTime<Utc>,
    report: &mut RecoveryReport,
) -> Result<()> {
    let sql = format!("SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE status = $1");
    let running: Vec<NodeExecution> = sqlx::query_as(&sql)
        .bind(NODE_EXEC_RUNNING)
        .fetch_all(&mut *conn)
        .await?;

    for item in running {
        let Some(run) = get_run_opt(conn, item.run_id).await? else {
            continue;
        };

        if let Some(turn_id) = item.turn_id
            && let Some(turn) = get_turn_opt(conn, turn_id).await?
            && FINAL_TURN_STATUSES.contains(&turn.status.as_str())
        {
            let finished = finish_execution_by_turn(conn, &run, item.id).await?;
            if finished.status.is_final() {
                report.attempts_finished += 1;
                enqueue_tick_if_needed(conn, &run, report).await?;
            }
            continue;
        }

        if let Some(lease_exp) = item.lease_expires_at
            && lease_exp < now
        {
            let _ = lose_node_executor(conn, item.id).await?;
            report.attempts_lost += 1;
            enqueue_tick_if_needed(conn, &run, report).await?;
            continue;
        }

        if let Some(deadline) = item.deadline_at
            && deadline < now
        {
            let _ = expire_node_execution(conn, item.id).await?;
            report.attempts_expired += 1;
            enqueue_tick_if_needed(conn, &run, report).await?;
        }
    }
    Ok(())
}

async fn recover_overdue_waits(
    conn: &mut PgConnection,
    now: DateTime<Utc>,
    report: &mut RecoveryReport,
) -> Result<()> {
    // 1. Просроченные вопросы (безмодельных узлов `question` и durable-ходов).
    let overdue_questions: Vec<Question> = sqlx::query_as(
        "SELECT id, workspace_id, project_id, task_id, step_id, node_execution_id, \
                session_id, turn_id, question, context, status, answer, answered_by, \
                asked_at, expires_at, answered_at \
         FROM questions \
         WHERE status = $1 AND expires_at <= $2 \
         ORDER BY expires_at ASC, id ASC",
    )
    .bind(QUESTION_PENDING)
    .bind(now)
    .fetch_all(&mut *conn)
    .await?;

    for q in overdue_questions {
        let stored = expire_question(conn, q.id).await?;
        if stored.status != QuestionStatus::Expired {
            continue;
        }
        report.questions_expired += 1;
        if let Some(turn_id) = stored.turn_id
            && let Some(turn) = get_turn_opt(conn, turn_id).await?
            && turn.status == TURN_WAITING_HUMAN
        {
            let _ =
                enqueue_resume_turn(conn, turn.id, turn.session_id, stored.workspace_id).await?;
        }
        if let Some(node_exec_id) = stored.node_execution_id
            && let Some(node_exec) = get_execution_opt(conn, node_exec_id).await?
            && let Some(run) = get_run_opt(conn, node_exec.run_id).await?
        {
            enqueue_tick_if_needed(conn, &run, report).await?;
        }
    }

    // 2. Просроченные подтверждения (`task_acceptance`, `plan_change`, `tool_call`).
    let overdue_approvals: Vec<Approval> = sqlx::query_as(
        "SELECT id, session_id, turn_id, tool_call_id, tool_name, arguments, arguments_redacted, \
                kind, task_id, step_id, plan_version_id, run_id, execution_run_id, \
                node_execution_id, summary, status, requested_at, expires_at, \
                decided_at, decided_by, comment \
         FROM approvals \
         WHERE status = $1 AND expires_at <= $2 \
         ORDER BY expires_at ASC, id ASC",
    )
    .bind(APPROVAL_PENDING)
    .bind(now)
    .fetch_all(&mut *conn)
    .await?;

    for approval in overdue_approvals {
        let run = match approval.effective_run_id() {
            Some(rid) => get_run_opt(conn, rid).await?,
            None => None,
        };
        let workspace_id = match run.as_ref() {
            Some(r) => Some(r.workspace_id),
            None => resolve_approval_workspace(conn, &approval).await?,
        };
        let Some(ws_id) = workspace_id else {
            continue;
        };

        let expired = expire_approval(conn, ws_id, approval.id, Some(now)).await?;
        if expired.status != ApprovalStatus::Expired {
            continue;
        }
        report.approvals_expired += 1;

        if expired.kind == ApprovalKind::PlanChange
            && let Some(version_id) = expired.plan_version_id
        {
            let _ = expire_version(conn, ws_id, version_id, Some(now)).await?;
            report.versions_expired += 1;
        }
        if matches!(
            expired.kind,
            ApprovalKind::TaskAcceptance | ApprovalKind::ToolCall
        ) && let Some(ref r) = run
        {
            enqueue_tick_if_needed(conn, r, report).await?;
        }
    }

    Ok(())
}

async fn resolve_approval_workspace(
    conn: &mut PgConnection,
    approval: &Approval,
) -> Result<Option<Uuid>> {
    if let Some(sid) = approval.session_id {
        let ws: Option<Uuid> =
            sqlx::query_scalar("SELECT workspace_id FROM agent_sessions WHERE id = $1")
                .bind(sid)
                .fetch_optional(&mut *conn)
                .await?;
        if ws.is_some() {
            return Ok(ws);
        }
    }
    if let Some(tid) = approval.task_id {
        let ws: Option<Uuid> = sqlx::query_scalar("SELECT workspace_id FROM tasks WHERE id = $1")
            .bind(tid)
            .fetch_optional(&mut *conn)
            .await?;
        if ws.is_some() {
            return Ok(ws);
        }
    }
    Ok(None)
}

async fn recover_missed_ticks(conn: &mut PgConnection, report: &mut RecoveryReport) -> Result<()> {
    let sql = format!("SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs WHERE status = $1");
    let runs: Vec<ExecutionRun> = sqlx::query_as(&sql)
        .bind(RUN_RUNNING)
        .fetch_all(&mut *conn)
        .await?;

    for run in runs {
        if !run_needs_tick(conn, run.id).await? {
            continue;
        }
        if has_pending_tick(conn, run.id).await? {
            continue;
        }
        let _ = enqueue_tick(conn, run.workspace_id, run.id, run.task_id).await?;
        report.runs_advanced += 1;
    }
    Ok(())
}

async fn run_needs_tick(conn: &mut PgConnection, run_id: Uuid) -> Result<bool> {
    let active = active_executions(conn, run_id).await?;
    if active.is_empty() {
        return Ok(true);
    }
    Ok(active.iter().any(|item| {
        item.status == NodeExecStatus::Queued && item.turn_id.is_none() && item.started_at.is_none()
    }))
}

async fn has_pending_tick(conn: &mut PgConnection, run_id: Uuid) -> Result<bool> {
    let found: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM jobs \
         WHERE type = ANY($1) \
           AND status IN ('queued', 'running') \
           AND payload->>'run_id' = $2 \
         LIMIT 1",
    )
    .bind([EXECUTION_TICK_JOB, LEGACY_WORKFLOW_ADVANCE_JOB].as_slice())
    .bind(run_id.to_string())
    .fetch_optional(&mut *conn)
    .await?;
    Ok(found.is_some())
}

async fn enqueue_tick_if_needed(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    report: &mut RecoveryReport,
) -> Result<()> {
    if !run.status.is_active() {
        return Ok(());
    }
    if has_pending_tick(conn, run.id).await? {
        return Ok(());
    }
    let _ = enqueue_tick(conn, run.workspace_id, run.id, run.task_id).await?;
    report.runs_advanced += 1;
    Ok(())
}

fn parse_uuid(payload: &Value, key: &str) -> Option<Uuid> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .and_then(|s| Uuid::parse_str(s).ok())
}

// --- Обработчики фоновых задач `berry-worker` ---

/// Обработчик задач `execution.tick` и legacy `workflow.advance`.
#[derive(Clone, Default)]
pub struct ExecutionTickHandler {
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl ExecutionTickHandler {
    /// Создаёт обработчик тика DAG с опциональным резолвером получателей уведомлений.
    pub fn new(recipients: Option<Arc<dyn RecipientResolver>>) -> Self {
        Self { recipients }
    }
}

#[async_trait]
impl JobHandler for ExecutionTickHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let Some(run_id) = parse_uuid(&ctx.job.payload, "run_id") else {
            return Ok(());
        };
        let task_id = parse_uuid(&ctx.job.payload, "task_id");
        let mut tx = ctx.db.pool().begin().await?;
        tick_execution_run(
            &mut tx,
            &ctx.settings,
            self.recipients.as_deref(),
            run_id,
            task_id,
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }
}

/// Обработчик задач `execution.run_node` и legacy `workflow.node`.
#[derive(Clone)]
pub struct ExecutionRunNodeHandler {
    config: WorkflowNodeRunnerConfig,
}

impl ExecutionRunNodeHandler {
    /// Создаёт обработчик исполнения узлов DAG (`agent`, `command_gate`, `merge`).
    pub fn new(config: WorkflowNodeRunnerConfig) -> Self {
        Self { config }
    }
}

#[async_trait]
impl JobHandler for ExecutionRunNodeHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        run_node_execution(&self.config, &ctx.job, ctx.cancel).await
    }
}

/// Обработчик задач `execution.cancel_run` и legacy `workflow.cancel_run`.
#[derive(Debug, Default, Clone, Copy)]
pub struct ExecutionCancelHandler;

#[async_trait]
impl JobHandler for ExecutionCancelHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let Some(run_id) = parse_uuid(&ctx.job.payload, "run_id") else {
            return Ok(());
        };
        let expected_task_id = parse_uuid(&ctx.job.payload, "task_id");
        let mut tx = ctx.db.pool().begin().await?;
        let Some(run) = get_run_opt(&mut tx, run_id).await? else {
            return Ok(());
        };
        if run.status.is_final() {
            return Ok(());
        }
        if let Some(tid) = expected_task_id
            && tid != run.task_id
        {
            return Ok(());
        }
        let _ = cancel_execution_run(&mut tx, run.workspace_id, run.id, None).await?;
        tx.commit().await?;
        Ok(())
    }
}

/// Обработчик периодических задач `execution.recover` и legacy `workflow.recover`.
#[derive(Debug, Default, Clone, Copy)]
pub struct ExecutionRecoverHandler;

#[async_trait]
impl JobHandler for ExecutionRecoverHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let mut tx = ctx.db.pool().begin().await?;
        let report = recover_executions(&mut tx, None).await?;
        tx.commit().await?;
        tracing::info!(
            attempts_lost = report.attempts_lost,
            attempts_expired = report.attempts_expired,
            attempts_finished = report.attempts_finished,
            runs_advanced = report.runs_advanced,
            questions_expired = report.questions_expired,
            approvals_expired = report.approvals_expired,
            versions_expired = report.versions_expired,
            "execution.recover_job"
        );
        Ok(())
    }
}

/// Dead-letter хук для `execution.run_node` / `workflow.node`: закрывает зависший узел
/// кодом `executor_lost` и немедленно ставит `execution.tick`.
#[derive(Clone, Default)]
pub struct WorkflowNodeDeadLetterHook {
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl WorkflowNodeDeadLetterHook {
    /// Создаёт dead-letter хук узлов workflow.
    pub fn new(recipients: Option<Arc<dyn RecipientResolver>>) -> Self {
        Self { recipients }
    }
}

#[async_trait]
impl DeadLetterHook for WorkflowNodeDeadLetterHook {
    async fn on_dead_letter(&self, conn: &mut PgConnection, job: &JobRecord) -> Result<()> {
        let exec_id = parse_uuid(&job.payload, "execution_id")
            .or_else(|| parse_uuid(&job.payload, "attempt_id"));
        let Some(exec_id) = exec_id else {
            return Ok(());
        };
        let Some(exec) = get_execution_opt(conn, exec_id).await? else {
            return Ok(());
        };
        if !NODE_EXEC_ACTIVE_STATUSES.contains(&exec.status.as_str()) {
            return Ok(());
        }
        let _ = lose_node_executor(conn, exec.id).await?;
        let updated_run =
            recompute_run_and_task_status(conn, self.recipients.as_deref(), exec.run_id).await?;
        if updated_run.status.is_active() {
            let _ = enqueue_tick(
                conn,
                updated_run.workspace_id,
                updated_run.id,
                updated_run.task_id,
            )
            .await?;
        }
        Ok(())
    }
}

/// Регистрирует все канонические и legacy обработчики и dead-letter хуки `berry-workflow`
/// в `WorkerRegistry`.
pub fn register_workflow_handlers(registry: &mut WorkerRegistry, config: WorkflowNodeRunnerConfig) {
    let tick = Arc::new(ExecutionTickHandler::new(config.recipients.clone()));
    let run_node = Arc::new(ExecutionRunNodeHandler::new(config.clone()));
    let cancel = Arc::new(ExecutionCancelHandler);
    let recover = Arc::new(ExecutionRecoverHandler);
    let dlq = Arc::new(WorkflowNodeDeadLetterHook::new(config.recipients));

    registry
        .register_handler(EXECUTION_TICK_JOB, Arc::clone(&tick) as Arc<dyn JobHandler>)
        .register_handler(LEGACY_WORKFLOW_ADVANCE_JOB, tick)
        .register_handler(
            EXECUTION_RUN_NODE_JOB,
            Arc::clone(&run_node) as Arc<dyn JobHandler>,
        )
        .register_handler(LEGACY_WORKFLOW_NODE_JOB, run_node)
        .register_handler(
            EXECUTION_CANCEL_JOB,
            Arc::clone(&cancel) as Arc<dyn JobHandler>,
        )
        .register_handler(LEGACY_WORKFLOW_CANCEL_JOB, cancel)
        .register_handler(
            EXECUTION_RECOVER_JOB,
            Arc::clone(&recover) as Arc<dyn JobHandler>,
        )
        .register_handler(LEGACY_WORKFLOW_RECOVER_JOB, recover)
        .register_dead_letter_hook(
            EXECUTION_RUN_NODE_JOB,
            Arc::clone(&dlq) as Arc<dyn DeadLetterHook>,
        )
        .register_dead_letter_hook(LEGACY_WORKFLOW_NODE_JOB, dlq);
}
