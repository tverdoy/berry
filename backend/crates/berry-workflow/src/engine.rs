//! Единый durable DAG-движок исполнения задач (`ExecutionRun` / `NodeExecution`):
//! `start_task_execution`, `get_task_workflow_run`, `restart_task_workflow_run`,
//! `recompute_run_and_task_status`, `tick_execution_run` (`execution.tick`),
//! `run_node_execution` (`execution.run_node`), `cancel_execution_run` (`execution.cancel_run`)
//! и `WorkflowTurnHooks`.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use berry_agent::{
    AdapterFactory, DefaultAdapterFactory, ExecuteTurnRequest, FINAL_TURN_STATUSES, TURN_CANCELLED,
    TURN_FAILED, TURN_RUNNING, TURN_WAITING_HUMAN, TurnExecutionConfig, TurnRuntimeHooks,
    create_role_session, create_step_turn, execute_turn, get_session_by_id, get_turn_opt,
    request_cancel,
};
use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, CryptoKeyring, Database, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::{metrics, record_span};
use berry_office::{
    APPROVAL_APPROVED, APPROVAL_DENIED, APPROVAL_EXPIRED, APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING, ApprovalKind, Artifact, ArtifactKind, AskQuestionInput, CreateArtifactInput,
    ERROR_INVALID_ARGUMENTS, ERROR_TASK_BUSY, FanoutNotificationInput, NotificationKind,
    QUESTION_ANSWERED, QUESTION_EXPIRED, QUESTION_PENDING, RecipientResolver, RequestApprovalInput,
    StartTaskExecutionInput, StartedTaskExecution, TaskExecutionStarter, TaskStatus,
    TurnWaitingHumanHooks, ask_question, cancel_node_approvals, cancel_node_questions,
    cancel_pending_turn_approvals, cancel_pending_turn_questions, cancel_task_approvals,
    change_task_status, create_artifact, fanout_notifications, get_task, get_task_by_id,
    known_profile_keys, list_task_artifacts, request_approval, resolve_profile,
};
use berry_tools::sandbox::daemon::{RESOURCE_KIND_WORKSPACE_VOLUME, VOLUME_PREFIX};
use berry_tools::{
    DockerCli, EVENT_SANDBOX_RUN_STOPPED, HostGitService, MergeTreeOutcome,
    SANDBOX_DOCKER_MODE_REMOTE, SANDBOX_DOCKER_MODE_ROOTLESS, SANDBOX_STOPPED,
    SandboxContainerSpec, collect_project_secrets, get_repository,
    seed_container_workspace_from_bundle, task_branch, truncate_head_tail,
};
use berry_worker::{AGENT_QUEUE, EnqueueInput, JobRecord, WORKFLOW_QUEUE, enqueue};
use chrono::Utc;
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::budgets::{
    check_circuit_breaker, check_iteration_limit, check_rework_limit, check_task_budgets,
    compute_task_spend, decimal_to_f64, effective_run_limits, publish_stop_event, resolve_limits,
};
use crate::contracts::{
    ERROR_APPROVAL_TIMEOUT, ERROR_BUDGET_EXHAUSTED, ERROR_CANCELLED, ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_COMMAND_GATE_FORBIDDEN, ERROR_EXECUTOR_LOST, ERROR_ITERATION_LIMIT_REACHED,
    ERROR_MERGE_CONFLICT, ERROR_NO_HANDOFF, ERROR_NO_ROUTE, ERROR_NODE_EXECUTION_ERROR,
    ERROR_NODE_TIMEOUT, ERROR_PLAN_NOT_FOUND, ERROR_QUESTION_TIMEOUT, ERROR_REWORK_LIMIT_REACHED,
    ERROR_WORKER_INTERRUPTED, EVENT_WORKFLOW_NODE_FINISHED, EVENT_WORKFLOW_NODE_STARTED,
    EVENT_WORKFLOW_RUN_CANCELLED, EVENT_WORKFLOW_RUN_FINISHED, EVENT_WORKFLOW_RUN_STARTED,
    EdgeCondition, GateCheck, GateCheckKind, JoinMode, NODE_EXEC_ACTIVE_STATUSES, NODE_EXEC_QUEUED,
    NODE_EXEC_RUNNING, NODE_EXEC_WAITING_HUMAN, NodeExecStatus, NodeType, OUTCOME_CONFLICT,
    OUTCOME_FAILURE, OUTCOME_HUMAN_REJECT, OUTCOME_REWORK, OUTCOME_SUCCESS, PlanDefinition,
    PlanNode, RUN_ACTIVE_STATUSES, RUN_CANCELLED, RUN_COMPLETED, RUN_FAILED, RUN_RUNNING,
    RUN_WAITING_HUMAN, STOP_EVENT_CODES, VersionStatus, is_retryable_error,
};
use crate::models::{
    EXECUTION_RUN_COLUMNS, ExecutionRun, NODE_EXECUTION_COLUMNS, NodeExecution, NodeExecutionView,
    WORKFLOW_PLAN_COLUMNS, WorkflowPlan, WorkflowRunResponse, WorkflowRunView, WorkflowVersion,
};
use crate::plans::{
    SaveWorkflowVersionInput, get_active_version, get_version_opt, project_shell_exec_mode,
    save_workflow_version,
};
use crate::playbooks::{resolve_playbook, single_role_plan_definition};

/// Каноническое имя фоновой задачи тика оркестратора DAG.
pub const EXECUTION_TICK_JOB: &str = "execution.tick";
/// Каноническое имя фоновой задачи исполнения узла (`agent`, `command_gate`, `merge`).
pub const EXECUTION_RUN_NODE_JOB: &str = "execution.run_node";
/// Каноническое имя фоновой задачи отмены активного прогона.
pub const EXECUTION_CANCEL_JOB: &str = "execution.cancel_run";

/// Обратно совместимые имена фоновых задач Phase 5.
pub const LEGACY_WORKFLOW_ADVANCE_JOB: &str = "workflow.advance";
pub const LEGACY_WORKFLOW_NODE_JOB: &str = "workflow.node";
pub const LEGACY_WORKFLOW_CANCEL_JOB: &str = "workflow.cancel_run";

/// Максимальное число внутренних раундов продвижения DAG за один тик `execution.tick`.
pub const MAX_ADVANCE_ROUNDS: usize = 48;
/// Максимальный размер отредактированного вывода `command_gate` (16 KiB).
pub const COMMAND_GATE_OUTPUT_MAX_BYTES: usize = 16_384;

const REASON_CANCELLED: &str = "cancelled";
const FAIL_FAST_CANCELLED_CODE: &str = "fail_fast_cancelled";

/// Конфигурация зависимостей исполнителя узлов `execution.run_node`.
#[derive(Clone)]
pub struct WorkflowNodeRunnerConfig {
    pub db: Database,
    pub settings: Arc<Settings>,
    pub keyring: Arc<CryptoKeyring>,
    pub turn_hooks: Arc<dyn TurnRuntimeHooks>,
    pub adapter_factory: Arc<dyn AdapterFactory>,
    pub recipients: Option<Arc<dyn RecipientResolver>>,
    pub git_service: Arc<HostGitService>,
}

impl WorkflowNodeRunnerConfig {
    /// Создаёт конфигурацию исполнителя узлов со стандартной фабрикой LLM-адаптеров и `HostGitService`.
    pub fn new(
        db: Database,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        turn_hooks: Arc<dyn TurnRuntimeHooks>,
        recipients: Option<Arc<dyn RecipientResolver>>,
    ) -> Self {
        let git_service = Arc::new(HostGitService::from_settings(
            &settings,
            Some(db.pool().clone()),
        ));
        Self {
            db,
            settings,
            keyring,
            turn_hooks,
            adapter_factory: Arc::new(DefaultAdapterFactory),
            recipients,
            git_service,
        }
    }

    /// Подменяет фабрику LLM-адаптеров (удобно для fake-провайдера и тестов).
    pub fn with_adapter_factory(mut self, adapter_factory: Arc<dyn AdapterFactory>) -> Self {
        self.adapter_factory = adapter_factory;
        self
    }

    /// Подменяет хостовый git-сервис.
    pub fn with_git_service(mut self, git_service: Arc<HostGitService>) -> Self {
        self.git_service = git_service;
        self
    }
}

/// Входные параметры создания нового `ExecutionRun`.
#[derive(Debug, Clone)]
pub struct CreateRunInput {
    pub workspace_id: Uuid,
    pub task_id: Uuid,
    pub version_id: Option<Uuid>,
    pub playbook_slug: Option<String>,
    pub initial_payload: Option<Value>,
    pub source: String,
    pub from_role: Option<String>,
}

impl CreateRunInput {
    /// Создаёт параметры запуска прогона по задаче с источником `"agent"`.
    pub fn new(workspace_id: Uuid, task_id: Uuid) -> Self {
        Self {
            workspace_id,
            task_id,
            version_id: None,
            playbook_slug: None,
            initial_payload: None,
            source: "agent".to_string(),
            from_role: None,
        }
    }
}

#[derive(Debug)]
enum CreateNodeOutcome {
    Created(Box<NodeExecution>),
    Stopped(&'static str),
}

struct HumanDecision {
    outcome: &'static str,
    status: NodeExecStatus,
    error_code: Option<&'static str>,
    output_payload: Option<Value>,
}

// --- Чистые вспомогательные функции ---

/// Предел транзиентных ретраев внутри одного визита узла (`retry_seq < max_retries`).
pub fn max_retries_for(node: &PlanNode, settings: &Settings) -> i32 {
    if let Some(mr) = node.max_retries() {
        return mr.max(0);
    }
    if let Some(ma) = node.max_attempts() {
        return (ma - 1).max(0);
    }
    (settings.workflow_max_attempts - 1).max(0)
}

/// Определяет, должен ли узел повториться в рамках текущего визита.
pub fn should_retry(
    attempt: &NodeExecution,
    node: &PlanNode,
    error_code: Option<&str>,
    settings: &Settings,
) -> bool {
    is_retryable_error(error_code) && attempt.retry_seq < max_retries_for(node, settings)
}

/// Проверяет выполнение одной проверки узла `gate` по списку артефактов задачи.
pub fn gate_check_passed(check: &GateCheck, artifacts: &[Artifact]) -> bool {
    let count = artifacts
        .iter()
        .filter(|a| {
            check
                .artifact_kind
                .as_deref()
                .is_none_or(|kind| a.kind.as_str() == kind)
        })
        .count();
    match check.kind {
        GateCheckKind::ArtifactExists => count > 0,
        GateCheckKind::ArtifactCountMin => count >= (check.min_count.max(1) as usize),
    }
}

/// Вычисляет изолированное имя git-ветки для параллельной ветки fan-out.
pub fn fanout_branch_name(task_id: Uuid, branch_key: &str, group_id: Uuid) -> String {
    let base = task_branch(task_id, None);
    let group_hex = group_id.simple().to_string();
    let short8 = group_hex.get(..8).unwrap_or(&group_hex);
    format!("{base}/branch-{branch_key}-{short8}")
}

/// Безопасно экранирует аргумент для POSIX shell (`sh -c`).
pub(crate) fn shlex_quote(s: &str) -> String {
    if !s.is_empty()
        && s.bytes().all(|b| {
            b.is_ascii_alphanumeric()
                || matches!(
                    b,
                    b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-'
                )
        })
    {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

fn payload_size_bytes(payload: Option<&Value>) -> usize {
    let Some(val) = payload else {
        return 0;
    };
    if val.is_null() || val.as_object().is_some_and(Map::is_empty) {
        return 0;
    }
    serde_json::to_vec(val).map_or(0, |v| v.len())
}

fn uuid_field(payload: &Value, key: &str) -> Option<Uuid> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .and_then(|s| Uuid::parse_str(s).ok())
}

// --- SQL-хелперы чтения прогонов и узлов ---

/// Загружает `ExecutionRun` по `id` (или `None`).
pub async fn get_run_opt(conn: &mut PgConnection, run_id: Uuid) -> Result<Option<ExecutionRun>> {
    let sql = format!("SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs WHERE id = $1");
    let row: Option<ExecutionRun> = sqlx::query_as(&sql)
        .bind(run_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Загружает `NodeExecution` по `id` (или `None`).
pub async fn get_execution_opt(
    conn: &mut PgConnection,
    execution_id: Uuid,
) -> Result<Option<NodeExecution>> {
    let sql = format!("SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE id = $1");
    let row: Option<NodeExecution> = sqlx::query_as(&sql)
        .bind(execution_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает активный `ExecutionRun` задачи (если есть).
pub async fn find_active_run(
    conn: &mut PgConnection,
    task_id: Uuid,
) -> Result<Option<ExecutionRun>> {
    let sql = format!(
        "SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs \
         WHERE task_id = $1 AND status = ANY($2) \
         LIMIT 1"
    );
    let row: Option<ExecutionRun> = sqlx::query_as(&sql)
        .bind(task_id)
        .bind(RUN_ACTIVE_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает последний `ExecutionRun` задачи (`created_at DESC, id DESC`) или 404.
pub async fn get_latest_run(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<ExecutionRun> {
    let _ = get_task(conn, workspace_id, task_id).await?;
    let sql = format!(
        "SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs \
         WHERE task_id = $1 \
         ORDER BY created_at DESC, id DESC \
         LIMIT 1"
    );
    let row: Option<ExecutionRun> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| AppError::not_found("У задачи нет прогона"))
}

/// Возвращает все `NodeExecution` прогона в детерминированном порядке создания.
pub async fn list_run_executions(
    conn: &mut PgConnection,
    run_id: Uuid,
) -> Result<Vec<NodeExecution>> {
    let sql = format!(
        "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
         WHERE run_id = $1 \
         ORDER BY created_at ASC, node_key ASC, attempt ASC"
    );
    let rows: Vec<NodeExecution> = sqlx::query_as(&sql)
        .bind(run_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Возвращает активные (`queued`/`running`/`waiting_human`) `NodeExecution` прогона.
pub async fn active_executions(
    conn: &mut PgConnection,
    run_id: Uuid,
) -> Result<Vec<NodeExecution>> {
    let sql = format!(
        "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
         WHERE run_id = $1 AND status = ANY($2) \
         ORDER BY created_at ASC, id ASC"
    );
    let rows: Vec<NodeExecution> = sqlx::query_as(&sql)
        .bind(run_id)
        .bind(NODE_EXEC_ACTIVE_STATUSES)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Формирует `WorkflowRunView` с суммарным расходом задачи и эффективными лимитами.
pub async fn build_run_view(
    conn: &mut PgConnection,
    settings: &Settings,
    run: &ExecutionRun,
) -> Result<WorkflowRunView> {
    let spend = compute_task_spend(conn, run.task_id).await?;
    let limits = effective_run_limits(run, settings);
    Ok(WorkflowRunView {
        id: run.id,
        task_id: run.task_id,
        plan_id: run.plan_id,
        version_id: run.version_id,
        playbook_slug: run.playbook_slug.clone(),
        status: run.status,
        current_node_key: run.current_node_key.clone(),
        waiting_nodes_count: run.waiting_nodes_count,
        iterations: run.iterations,
        rework_count: run.rework_count,
        spent_cost_usd: spend.cost_usd.to_string(),
        spent_tokens: spend.tokens,
        limits: limits.to_json_value(),
        error_code: run.error_code.clone(),
        started_at: run.started_at.to_rfc3339(),
        finished_at: run.finished_at.map(|dt| dt.to_rfc3339()),
    })
}

/// Возвращает `WorkflowRunResponse` для `GET /tasks/{task_id}/workflow/run`.
pub async fn get_task_workflow_run(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<WorkflowRunResponse> {
    let run = get_latest_run(conn, workspace_id, task_id).await?;
    let attempts = list_run_executions(conn, run.id).await?;
    let run_view = build_run_view(conn, settings, &run).await?;
    Ok(WorkflowRunResponse {
        run: run_view,
        attempts: attempts.iter().map(NodeExecutionView::from).collect(),
    })
}

// --- Очередь фоновых задач движка ---

/// Ставит `execution.tick` в очередь `workflow`.
pub async fn enqueue_tick(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    run_id: Uuid,
    task_id: Uuid,
) -> Result<JobRecord> {
    let input = EnqueueInput::new(EXECUTION_TICK_JOB)
        .with_queue(WORKFLOW_QUEUE)
        .with_max_attempts(3)
        .with_workspace_id(workspace_id)
        .with_payload(json!({
            "run_id": run_id.to_string(),
            "task_id": task_id.to_string(),
        }));
    enqueue(conn, &input).await
}

/// Ставит `execution.run_node` в очередь `agent` (`max_attempts = 1`).
pub async fn enqueue_node(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    execution_id: Uuid,
) -> Result<JobRecord> {
    let input = EnqueueInput::new(EXECUTION_RUN_NODE_JOB)
        .with_queue(AGENT_QUEUE)
        .with_max_attempts(1)
        .with_workspace_id(workspace_id)
        .with_payload(json!({
            "execution_id": execution_id.to_string(),
            "attempt_id": execution_id.to_string(),
        }));
    enqueue(conn, &input).await
}

async fn has_pending_node_job(conn: &mut PgConnection, execution_id: Uuid) -> Result<bool> {
    let found: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM jobs \
         WHERE type = ANY($1) \
           AND status IN ('queued', 'running') \
           AND payload->>'execution_id' = $2 \
         LIMIT 1",
    )
    .bind([EXECUTION_RUN_NODE_JOB, LEGACY_WORKFLOW_NODE_JOB].as_slice())
    .bind(execution_id.to_string())
    .fetch_optional(&mut *conn)
    .await?;
    Ok(found.is_some())
}

// --- Операции над `NodeExecution` ---

#[allow(clippy::too_many_arguments)]
async fn create_node_execution(
    conn: &mut PgConnection,
    settings: &Settings,
    run: &mut ExecutionRun,
    node: &PlanNode,
    input_payload: Value,
    visit_seq: Option<i32>,
    retry_seq: i32,
    fanout_group_id: Option<Uuid>,
    parent_execution_id: Option<Uuid>,
    from_role: Option<String>,
    source: &str,
    git_branch: Option<String>,
    check_breaker: bool,
) -> Result<CreateNodeOutcome> {
    if !run.status.is_active() {
        return Err(AppError::conflict("Прогон не активен: узел не создаётся"));
    }

    let target_visit = match visit_seq {
        Some(v) => v,
        None => {
            let max_v: i32 = sqlx::query_scalar(
                "SELECT COALESCE(MAX(visit_seq), 0)::int4 FROM node_executions \
                 WHERE run_id = $1 AND node_key = $2",
            )
            .bind(run.id)
            .bind(node.key())
            .fetch_one(&mut *conn)
            .await?;
            max_v + 1
        }
    };

    let existing_sql = format!(
        "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
         WHERE run_id = $1 AND node_key = $2 AND visit_seq = $3 AND retry_seq = $4 \
         LIMIT 1"
    );
    let existing: Option<NodeExecution> = sqlx::query_as(&existing_sql)
        .bind(run.id)
        .bind(node.key())
        .bind(target_visit)
        .bind(retry_seq)
        .fetch_optional(&mut *conn)
        .await?;
    if let Some(found) = existing {
        return Ok(CreateNodeOutcome::Created(Box::new(found)));
    }

    // Проверка итераций, circuit breaker и бюджета на КАЖДОМ создании узла (включая ретраи).
    let limits = effective_run_limits(run, settings);
    if check_iteration_limit(run.iterations, &limits).reached {
        return Ok(CreateNodeOutcome::Stopped(ERROR_ITERATION_LIMIT_REACHED));
    }
    if check_breaker {
        let breaker =
            check_circuit_breaker(conn, run.id, settings.workflow_breaker_threshold).await?;
        if breaker.opened {
            return Ok(CreateNodeOutcome::Stopped(ERROR_CIRCUIT_BREAKER_OPEN));
        }
    }
    let budget = check_task_budgets(conn, run, settings).await?;
    if budget.exhausted {
        return Ok(CreateNodeOutcome::Stopped(ERROR_BUDGET_EXHAUSTED));
    }

    let same_node_active: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM node_executions \
         WHERE run_id = $1 AND node_key = $2 AND status = ANY($3) \
         LIMIT 1",
    )
    .bind(run.id)
    .bind(node.key())
    .bind(NODE_EXEC_ACTIVE_STATUSES)
    .fetch_optional(&mut *conn)
    .await?;
    if same_node_active.is_some() {
        return Err(AppError::conflict(format!(
            "Узел {} уже активен в прогоне",
            node.key()
        )));
    }

    let max_attempt: i32 = sqlx::query_scalar(
        "SELECT COALESCE(MAX(attempt), 0)::int4 FROM node_executions \
         WHERE run_id = $1 AND node_key = $2",
    )
    .bind(run.id)
    .bind(node.key())
    .fetch_one(&mut *conn)
    .await?;
    let attempt_num = max_attempt + 1;

    let payload_obj = if input_payload.is_object() {
        input_payload
    } else {
        json!({})
    };
    let id = Uuid::new_v4();
    let now = Utc::now();
    let role_key = node.role().map(str::to_string);

    let insert_sql = format!(
        "INSERT INTO node_executions ( \
            id, run_id, task_id, plan_version_id, node_key, node_type, role_key, from_role, \
            source, visit_seq, retry_seq, attempt, fanout_group_id, parent_execution_id, \
            git_branch, status, input_payload, created_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, $8, \
            $9, $10, $11, $12, $13, $14, \
            $15, $16, $17, $18 \
         ) \
         RETURNING {NODE_EXECUTION_COLUMNS}"
    );
    let execution: NodeExecution = sqlx::query_as(&insert_sql)
        .bind(id)
        .bind(run.id)
        .bind(run.task_id)
        .bind(Some(run.version_id))
        .bind(node.key())
        .bind(node.node_type().as_str())
        .bind(&role_key)
        .bind(&from_role)
        .bind(source)
        .bind(target_visit)
        .bind(retry_seq)
        .bind(attempt_num)
        .bind(fanout_group_id)
        .bind(parent_execution_id)
        .bind(&git_branch)
        .bind(NODE_EXEC_QUEUED)
        .bind(&payload_obj)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    run.current_node_key = Some(node.key().to_string());
    run.current_execution_id = Some(execution.id);
    run.iterations += 1;
    run.updated_at = now;
    sqlx::query(
        "UPDATE execution_runs \
         SET current_node_key = $2, current_execution_id = $3, iterations = $4, updated_at = $5 \
         WHERE id = $1",
    )
    .bind(run.id)
    .bind(&run.current_node_key)
    .bind(run.current_execution_id)
    .bind(run.iterations)
    .bind(now)
    .execute(&mut *conn)
    .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_NODE_STARTED,
        format!("node_execution:{}:started", execution.id),
        json!({
            "entity_type": "node_execution",
            "entity_id": execution.id.to_string(),
            "workspace_id": run.workspace_id.to_string(),
            "project_id": run.project_id.to_string(),
            "task_id": run.task_id.to_string(),
            "run_id": run.id.to_string(),
            "node_key": execution.node_key,
            "node_type": execution.node_type.as_str(),
            "profile_key": execution.role_key,
            "visit_seq": execution.visit_seq,
            "retry_seq": execution.retry_seq,
            "fanout_group_id": fanout_group_id.map(|u| u.to_string()),
            "status": execution.status.as_str(),
            "payload_size": payload_size_bytes(Some(&payload_obj)),
        }),
    )
    .with_workspace_id(run.workspace_id)
    .with_project_id(run.project_id)
    .with_task_id(run.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(CreateNodeOutcome::Created(Box::new(execution)))
}

/// Захватывает `NodeExecution` под lease (`FOR UPDATE SKIP LOCKED`) и переводит в `running`.
pub async fn claim_node_execution(
    conn: &mut PgConnection,
    settings: &Settings,
    execution_id: Uuid,
    owner: &str,
) -> Result<Option<NodeExecution>> {
    let lock_sql = format!(
        "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
         WHERE id = $1 \
         FOR UPDATE SKIP LOCKED"
    );
    let row: Option<NodeExecution> = sqlx::query_as(&lock_sql)
        .bind(execution_id)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(current) = row else {
        return Ok(None);
    };
    if current.status != NodeExecStatus::Queued {
        return Ok(None);
    }

    let now = Utc::now();
    let lease_until = now + chrono::Duration::seconds(settings.workflow_lease_seconds.max(1));
    let deadline = now + chrono::Duration::seconds(settings.workflow_node_timeout_seconds.max(1));
    let started_at = current.started_at.unwrap_or(now);

    let update_sql = format!(
        "UPDATE node_executions \
         SET status = $2, lease_owner = $3, lease_expires_at = $4, heartbeat_at = $5, \
             started_at = $6, deadline_at = $7 \
         WHERE id = $1 \
         RETURNING {NODE_EXECUTION_COLUMNS}"
    );
    let claimed: NodeExecution = sqlx::query_as(&update_sql)
        .bind(execution_id)
        .bind(NODE_EXEC_RUNNING)
        .bind(owner)
        .bind(lease_until)
        .bind(now)
        .bind(started_at)
        .bind(deadline)
        .fetch_one(&mut *conn)
        .await?;
    Ok(Some(claimed))
}

/// Продлевает lease работающего `NodeExecution`.
pub async fn heartbeat_node_execution(
    conn: &mut PgConnection,
    settings: &Settings,
    execution_id: Uuid,
    owner: &str,
) -> Result<bool> {
    let now = Utc::now();
    let lease_until = now + chrono::Duration::seconds(settings.workflow_lease_seconds.max(1));
    let res = sqlx::query(
        "UPDATE node_executions \
         SET lease_expires_at = $3, heartbeat_at = $4 \
         WHERE id = $1 AND status = $5 AND lease_owner = $2",
    )
    .bind(execution_id)
    .bind(owner)
    .bind(lease_until)
    .bind(now)
    .bind(NODE_EXEC_RUNNING)
    .execute(&mut *conn)
    .await?;
    Ok(res.rows_affected() > 0)
}

/// Переводит узел в `waiting_human`, освобождая lease исполнителя.
pub async fn mark_node_waiting_human(
    conn: &mut PgConnection,
    execution_id: Uuid,
) -> Result<Option<NodeExecution>> {
    let lock_sql =
        format!("SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE id = $1 FOR UPDATE");
    let current: Option<NodeExecution> = sqlx::query_as(&lock_sql)
        .bind(execution_id)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(exec) = current else {
        return Ok(None);
    };
    if exec.status.is_final() {
        return Ok(Some(exec));
    }
    let update_sql = format!(
        "UPDATE node_executions \
         SET status = $2, lease_owner = NULL, lease_expires_at = NULL \
         WHERE id = $1 \
         RETURNING {NODE_EXECUTION_COLUMNS}"
    );
    let updated: NodeExecution = sqlx::query_as(&update_sql)
        .bind(execution_id)
        .bind(NODE_EXEC_WAITING_HUMAN)
        .fetch_one(&mut *conn)
        .await?;
    Ok(Some(updated))
}

/// Атомарно завершает `NodeExecution` под `FOR UPDATE`, публикует `workflow.node_finished`
/// и обновляет метрики Prometheus.
pub async fn finish_node_execution(
    conn: &mut PgConnection,
    execution_id: Uuid,
    status: NodeExecStatus,
    outcome: Option<&str>,
    error_code: Option<&str>,
    output_payload: Option<Value>,
    head_commit_sha: Option<&str>,
) -> Result<NodeExecution> {
    if !status.is_final() {
        return Err(AppError::validation(format!(
            "Недопустимый итоговый статус узла: {status}"
        )));
    }

    let lock_sql =
        format!("SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE id = $1 FOR UPDATE");
    let current: NodeExecution = sqlx::query_as(&lock_sql)
        .bind(execution_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Исполнение узла не найдено"))?;
    if current.status.is_final() {
        return Ok(current);
    }

    let now = Utc::now();
    let started = current.started_at.unwrap_or(current.created_at);
    let duration_secs = (now - started).to_std().map_or(0.0, |d| d.as_secs_f64());
    let duration_ms = (duration_secs * 1000.0).round() as i64;

    let final_payload = output_payload.or_else(|| current.output_payload.clone());
    let final_sha = head_commit_sha
        .map(str::to_string)
        .or_else(|| current.head_commit_sha.clone());

    let update_sql = format!(
        "UPDATE node_executions \
         SET status = $2, outcome = $3, error_code = $4, output_payload = $5, \
             head_commit_sha = $6, finished_at = $7, lease_owner = NULL, lease_expires_at = NULL \
         WHERE id = $1 \
         RETURNING {NODE_EXECUTION_COLUMNS}"
    );
    let finished: NodeExecution = sqlx::query_as(&update_sql)
        .bind(execution_id)
        .bind(status.as_str())
        .bind(outcome)
        .bind(error_code)
        .bind(&final_payload)
        .bind(&final_sha)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let run = get_run_opt(conn, finished.run_id).await?;
    if let Some(ref run_row) = run {
        let ev = PublishInput::new(
            EVENT_WORKFLOW_NODE_FINISHED,
            format!("node_execution:{}:finished", finished.id),
            json!({
                "entity_type": "node_execution",
                "entity_id": finished.id.to_string(),
                "workspace_id": run_row.workspace_id.to_string(),
                "project_id": run_row.project_id.to_string(),
                "task_id": finished.task_id.to_string(),
                "run_id": finished.run_id.to_string(),
                "node_key": finished.node_key,
                "node_type": finished.node_type.as_str(),
                "profile_key": finished.role_key,
                "visit_seq": finished.visit_seq,
                "retry_seq": finished.retry_seq,
                "status": finished.status.as_str(),
                "outcome": finished.outcome,
                "error_code": finished.error_code,
                "duration_ms": duration_ms,
                "payload_size": payload_size_bytes(finished.output_payload.as_ref()),
            }),
        )
        .with_workspace_id(run_row.workspace_id)
        .with_project_id(run_row.project_id)
        .with_task_id(finished.task_id);
        let _ = publish_event(conn, &ev).await?;
    }

    let reg = metrics();
    reg.inc_counter(
        "workflow_node_attempts_total",
        &[
            ("node_type", finished.node_type.as_str()),
            ("result", finished.status.as_str()),
        ],
    );
    reg.observe_histogram(
        "workflow_node_duration_seconds",
        &[("node_type", finished.node_type.as_str())],
        duration_secs,
    );

    Ok(finished)
}

async fn cancel_turn_and_sandbox(conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
    if let Some(turn) = get_turn_opt(conn, turn_id).await?
        && !FINAL_TURN_STATUSES.contains(&turn.status.as_str())
    {
        let _ = request_cancel(conn, &turn, None).await;
    }

    let sb_row: Option<(Uuid, Uuid, Option<chrono::DateTime<Utc>>, String)> = sqlx::query_as(
        "SELECT id, session_id, started_at, status FROM sandbox_runs \
         WHERE turn_id = $1 FOR UPDATE",
    )
    .bind(turn_id)
    .fetch_optional(&mut *conn)
    .await?;

    if let Some((sb_id, session_id, started_at, status)) = sb_row
        && status != SANDBOX_STOPPED
    {
        let now = Utc::now();
        sqlx::query(
            "UPDATE sandbox_runs \
             SET status = $2, reason = $3, finished_at = $4 \
             WHERE id = $1",
        )
        .bind(sb_id)
        .bind(SANDBOX_STOPPED)
        .bind(REASON_CANCELLED)
        .bind(now)
        .execute(&mut *conn)
        .await?;

        let duration_ms = started_at
            .and_then(|st| (now - st).to_std().ok())
            .map(|d| d.as_millis() as i64);
        if let Some(sess) = get_session_by_id(conn, session_id).await? {
            let ev = PublishInput::new(
                EVENT_SANDBOX_RUN_STOPPED,
                format!("sandbox_run:{sb_id}:stopped"),
                json!({
                    "entity_type": "sandbox_run",
                    "entity_id": sb_id.to_string(),
                    "session_id": session_id.to_string(),
                    "turn_id": turn_id.to_string(),
                    "status": SANDBOX_STOPPED,
                    "duration_ms": duration_ms,
                    "reason": REASON_CANCELLED,
                }),
            )
            .with_workspace_id(sess.workspace_id)
            .with_project_id(sess.project_id);
            let _ = publish_event(conn, &ev).await?;
        }
    }
    Ok(())
}

/// Отменяет `NodeExecution`, его ход и песочницу.
pub async fn cancel_node_execution(
    conn: &mut PgConnection,
    execution_id: Uuid,
    error_code: Option<&str>,
) -> Result<NodeExecution> {
    let existing = get_execution_opt(conn, execution_id)
        .await?
        .ok_or_else(|| AppError::not_found("Исполнение узла не найдено"))?;
    if existing.status.is_final() {
        return Ok(existing);
    }
    let turn_id = existing.turn_id;
    let finished = finish_node_execution(
        conn,
        execution_id,
        NodeExecStatus::Cancelled,
        None,
        error_code,
        None,
        None,
    )
    .await?;
    if let Some(tid) = turn_id {
        cancel_turn_and_sandbox(conn, tid).await?;
    }
    Ok(finished)
}

/// Переводит узел с истёкшим lease в `failed` с кодом `executor_lost`.
pub async fn lose_node_executor(
    conn: &mut PgConnection,
    execution_id: Uuid,
) -> Result<NodeExecution> {
    let existing = get_execution_opt(conn, execution_id)
        .await?
        .ok_or_else(|| AppError::not_found("Исполнение узла не найдено"))?;
    if existing.status.is_final() {
        return Ok(existing);
    }
    let turn_id = existing.turn_id;
    let finished = finish_node_execution(
        conn,
        execution_id,
        NodeExecStatus::Failed,
        Some(OUTCOME_FAILURE),
        Some(ERROR_EXECUTOR_LOST),
        None,
        None,
    )
    .await?;
    if let Some(tid) = turn_id {
        cancel_turn_and_sandbox(conn, tid).await?;
    }
    Ok(finished)
}

/// Переводит узел с истёкшим deadline в `failed` с кодом `node_timeout`.
pub async fn expire_node_execution(
    conn: &mut PgConnection,
    execution_id: Uuid,
) -> Result<NodeExecution> {
    let existing = get_execution_opt(conn, execution_id)
        .await?
        .ok_or_else(|| AppError::not_found("Исполнение узла не найдено"))?;
    if existing.status.is_final() {
        return Ok(existing);
    }
    let turn_id = existing.turn_id;
    let finished = finish_node_execution(
        conn,
        execution_id,
        NodeExecStatus::Failed,
        Some(OUTCOME_FAILURE),
        Some(ERROR_NODE_TIMEOUT),
        None,
        None,
    )
    .await?;
    if let Some(tid) = turn_id {
        cancel_turn_and_sandbox(conn, tid).await?;
    }
    Ok(finished)
}

/// Завершает модельный `NodeExecution` по итогу связанного `AgentTurn`.
pub async fn finish_execution_by_turn(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    execution_id: Uuid,
) -> Result<NodeExecution> {
    let Some(stored) = get_execution_opt(conn, execution_id).await? else {
        return Err(AppError::not_found("Исполнение узла не найдено"));
    };
    if stored.status.is_final() {
        return Ok(stored);
    }
    let Some(turn_id) = stored.turn_id else {
        return Ok(stored);
    };
    let Some(turn) = get_turn_opt(conn, turn_id).await? else {
        return Ok(stored);
    };

    if turn.status == TURN_WAITING_HUMAN {
        let _ = mark_node_waiting_human(conn, stored.id).await?;
        return Ok(get_execution_opt(conn, stored.id).await?.unwrap_or(stored));
    }
    if !FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
        return Ok(stored);
    }

    if turn.status == TURN_CANCELLED {
        return finish_node_execution(
            conn,
            stored.id,
            NodeExecStatus::Cancelled,
            None,
            Some(ERROR_CANCELLED),
            None,
            None,
        )
        .await;
    }
    if turn.status == TURN_FAILED {
        let code = turn
            .error_code
            .as_deref()
            .unwrap_or(ERROR_WORKER_INTERRUPTED);
        return finish_node_execution(
            conn,
            stored.id,
            NodeExecStatus::Failed,
            Some(OUTCOME_FAILURE),
            Some(code),
            None,
            None,
        )
        .await;
    }

    // Ход завершился `succeeded`: проверяем наличие зафиксированного handoff или терминальность узла.
    let Some(outcome) = stored.outcome.clone() else {
        let ver_id = stored.plan_version_id.unwrap_or(run.version_id);
        let has_outgoing = match get_version_opt(conn, ver_id).await? {
            Some(ver) => {
                let def: PlanDefinition = serde_json::from_value(ver.definition)?;
                !def.outgoing_edges(&stored.node_key).is_empty()
            }
            None => false,
        };
        if !has_outgoing {
            return finish_node_execution(
                conn,
                stored.id,
                NodeExecStatus::Succeeded,
                Some(OUTCOME_SUCCESS),
                None,
                stored.output_payload.clone(),
                None,
            )
            .await;
        }
        return finish_node_execution(
            conn,
            stored.id,
            NodeExecStatus::Failed,
            Some(OUTCOME_FAILURE),
            Some(ERROR_NO_HANDOFF),
            None,
            None,
        )
        .await;
    };

    if outcome == OUTCOME_FAILURE {
        return finish_node_execution(
            conn,
            stored.id,
            NodeExecStatus::Failed,
            Some(OUTCOME_FAILURE),
            None,
            stored.output_payload.clone(),
            None,
        )
        .await;
    }

    finish_node_execution(
        conn,
        stored.id,
        NodeExecStatus::Succeeded,
        Some(&outcome),
        None,
        stored.output_payload.clone(),
        None,
    )
    .await
}

// --- Создание, старт, перезапуск, отмена и пересчёт статусов `ExecutionRun` ---

async fn lock_run(conn: &mut PgConnection, run_id: Uuid) -> Result<Option<ExecutionRun>> {
    let sql =
        format!("SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs WHERE id = $1 FOR UPDATE");
    let row: Option<ExecutionRun> = sqlx::query_as(&sql)
        .bind(run_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

async fn load_plan_for_task(conn: &mut PgConnection, task_id: Uuid) -> Result<WorkflowPlan> {
    let sql = format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE task_id = $1");
    let row: Option<WorkflowPlan> = sqlx::query_as(&sql)
        .bind(task_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| {
        AppError::new(
            http::StatusCode::NOT_FOUND,
            ERROR_PLAN_NOT_FOUND,
            "У задачи нет плана",
        )
    })
}

async fn load_version_for_run(
    conn: &mut PgConnection,
    plan_id: Uuid,
    version_id: Option<Uuid>,
) -> Result<WorkflowVersion> {
    let ver = match version_id {
        Some(vid) => get_version_opt(conn, vid).await?,
        None => get_active_version(conn, plan_id).await?,
    };
    ver.ok_or_else(|| {
        AppError::new(
            http::StatusCode::NOT_FOUND,
            ERROR_PLAN_NOT_FOUND,
            "Активная версия плана не найдена",
        )
    })
}

/// Создаёт `ExecutionRun`, публикует `workflow.run_started`, переводит задачу в `in_progress`
/// и ставит `execution.tick` в очередь.
pub async fn create_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    input: CreateRunInput,
) -> Result<ExecutionRun> {
    let task_row: Option<(Uuid, String)> = sqlx::query_as(
        "SELECT project_id, status FROM tasks WHERE id = $1 AND workspace_id = $2 FOR UPDATE",
    )
    .bind(input.task_id)
    .bind(input.workspace_id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((project_id, task_status_raw)) = task_row else {
        return Err(AppError::not_found("Задача не найдена"));
    };
    let task_status: TaskStatus = task_status_raw.parse()?;
    if task_status.is_final() {
        return Err(AppError::conflict(format!(
            "Задача в итоговом статусе {task_status}: запуск прогона запрещён"
        )));
    }

    let plan = load_plan_for_task(conn, input.task_id).await?;
    let version = load_version_for_run(conn, plan.id, input.version_id).await?;
    if find_active_run(conn, input.task_id).await?.is_some() {
        return Err(AppError::conflict("У задачи уже есть активный прогон"));
    }

    let definition: PlanDefinition = serde_json::from_value(version.definition.clone())?;
    let limits = resolve_limits(&definition.limits, settings);
    let limits_json = limits.to_json_value();
    let now = Utc::now();
    let run_id = Uuid::new_v4();

    let insert_sql = format!(
        "INSERT INTO execution_runs ( \
            id, workspace_id, project_id, task_id, plan_id, version_id, playbook_slug, \
            status, current_node_key, waiting_nodes_count, iterations, rework_count, \
            spent_cost_usd, spent_tokens, limits, started_at, created_at, updated_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, \
            $8, $9, 0, 0, 0, \
            0, 0, $10, $11, $11, $11 \
         ) \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let mut run: ExecutionRun = sqlx::query_as(&insert_sql)
        .bind(run_id)
        .bind(input.workspace_id)
        .bind(project_id)
        .bind(input.task_id)
        .bind(plan.id)
        .bind(version.id)
        .bind(&input.playbook_slug)
        .bind(RUN_RUNNING)
        .bind(&definition.start)
        .bind(&limits_json)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_RUN_STARTED,
        format!("workflow_run:{}:started", run.id),
        json!({
            "entity_type": "workflow_run",
            "entity_id": run.id.to_string(),
            "workspace_id": run.workspace_id.to_string(),
            "project_id": run.project_id.to_string(),
            "task_id": run.task_id.to_string(),
            "run_id": run.id.to_string(),
            "plan_id": run.plan_id.to_string(),
            "version_id": run.version_id.to_string(),
            "status": run.status.as_str(),
            "start_node_key": definition.start,
            "limits": limits.to_event_json(),
        }),
    )
    .with_workspace_id(run.workspace_id)
    .with_project_id(run.project_id)
    .with_task_id(run.task_id);
    let _ = publish_event(conn, &ev).await?;

    let start_node = definition.node(&definition.start);
    let start_role = start_node.and_then(PlanNode::role);
    let _ = change_task_status(
        conn,
        recipients,
        run.workspace_id,
        run.task_id,
        TaskStatus::InProgress,
        start_role,
    )
    .await?;

    let has_initial = input
        .initial_payload
        .as_ref()
        .is_some_and(|v| !v.is_null() && !v.as_object().is_some_and(Map::is_empty));
    if (has_initial || input.source == "human" || input.from_role.is_some())
        && let Some(node) = start_node
    {
        let payload = input.initial_payload.unwrap_or_else(|| json!({}));
        match create_node_execution(
            conn,
            settings,
            &mut run,
            node,
            payload,
            None,
            0,
            None,
            None,
            input.from_role,
            &input.source,
            None,
            true,
        )
        .await?
        {
            CreateNodeOutcome::Created(_) => {}
            CreateNodeOutcome::Stopped(code) => {
                return fail_run(conn, settings, recipients, run.id, code).await;
            }
        }
    }

    let _ = enqueue_tick(conn, run.workspace_id, run.id, run.task_id).await?;
    Ok(run)
}

/// Запускает прогон автоматически при активации первой версии плана (`version == 1`).
#[allow(clippy::too_many_arguments)]
pub async fn start_run_for_version(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    task_id: Uuid,
    version: &WorkflowVersion,
    playbook_slug: Option<String>,
    initial_payload: Option<Value>,
    source: &str,
) -> Result<Option<ExecutionRun>> {
    if version.version != 1 || version.status != VersionStatus::Active {
        return Ok(None);
    }
    if find_active_run(conn, task_id).await?.is_some() {
        return Ok(None);
    }
    let mut input = CreateRunInput::new(workspace_id, task_id);
    input.version_id = Some(version.id);
    input.playbook_slug = playbook_slug;
    input.initial_payload = initial_payload;
    input.source = source.to_string();
    let run = create_run(conn, settings, recipients, input).await?;
    Ok(Some(run))
}

/// Единая точка запуска `ExecutionRun` задачи: поддерживает `playbook_slug`,
/// одиночный профиль `to_role` либо уже существующий активный план задачи.
pub async fn start_task_execution(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    input: StartTaskExecutionInput,
) -> Result<StartedTaskExecution> {
    let task = get_task(conn, input.workspace_id, input.task_id).await?;
    if task.status.is_final() {
        return Err(AppError::conflict_code(
            ERROR_TASK_BUSY,
            "Завершённую или отменённую задачу нельзя запустить повторно",
        ));
    }
    if find_active_run(conn, task.id).await?.is_some() {
        return Err(AppError::conflict_code(
            ERROR_TASK_BUSY,
            "У задачи уже есть активный прогон",
        ));
    }

    let known_roles = known_profile_keys(conn, input.workspace_id, task.project_id).await?;
    let mut resolved_slug: Option<String> = None;
    let mut resolved_role: Option<String> = None;

    let version = if let Some(ref slug) = input.playbook_slug {
        let Some(pb) = resolve_playbook(conn, input.workspace_id, task.project_id, slug).await?
        else {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                format!("Плейбук `{slug}` не найден или отключён"),
            ));
        };
        if !pb.enabled {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                format!("Плейбук `{slug}` не найден или отключён"),
            ));
        }
        resolved_slug = Some(pb.slug.clone());
        save_workflow_version(
            conn,
            settings,
            recipients,
            SaveWorkflowVersionInput {
                workspace_id: input.workspace_id,
                task_id: task.id,
                definition: pb.definition,
                known_roles,
                created_by_step_id: None,
                created_by_execution_id: None,
                created_by_user_id: None,
                summary: None,
                from_approved_playbook: true,
            },
        )
        .await?
    } else if let Some(ref to_role) = input.to_role {
        let Some(profile) =
            resolve_profile(conn, input.workspace_id, task.project_id, to_role).await?
        else {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                format!("Профиль `{to_role}` не найден в проекте"),
            ));
        };
        resolved_role = Some(profile.role_key.clone());
        let def = single_role_plan_definition(&profile.role_key, Some(&profile.name));
        let def_val = serde_json::to_value(&def)?;
        save_workflow_version(
            conn,
            settings,
            recipients,
            SaveWorkflowVersionInput {
                workspace_id: input.workspace_id,
                task_id: task.id,
                definition: def_val,
                known_roles,
                created_by_step_id: None,
                created_by_execution_id: None,
                created_by_user_id: None,
                summary: None,
                from_approved_playbook: false,
            },
        )
        .await?
    } else {
        // Fallback: запуск по уже сохранённому активному плану задачи.
        let plan_sql =
            format!("SELECT {WORKFLOW_PLAN_COLUMNS} FROM workflow_plans WHERE task_id = $1");
        let plan: Option<WorkflowPlan> = sqlx::query_as(&plan_sql)
            .bind(task.id)
            .fetch_optional(&mut *conn)
            .await?;
        let Some(plan) = plan else {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                "Укажите playbook_slug или to_role",
            ));
        };
        let Some(active_ver) = get_active_version(conn, plan.id).await? else {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                "У задачи нет активной версии плана",
            ));
        };
        active_ver
    };

    let mut run_input = CreateRunInput::new(input.workspace_id, task.id);
    run_input.version_id = Some(version.id);
    run_input.playbook_slug = resolved_slug.clone();
    run_input.initial_payload = Some(input.input_payload);
    run_input.from_role = input.from_role;

    let run = create_run(conn, settings, recipients, run_input).await?;
    let start_node_key = version
        .definition
        .get("start")
        .and_then(Value::as_str)
        .map(str::to_string);

    Ok(StartedTaskExecution {
        run_id: run.id,
        version_id: version.id,
        playbook_slug: resolved_slug,
        start_node_key,
        to_role: resolved_role,
    })
}

/// Реализация `berry_office::TaskExecutionStarter` поверх единого DAG-движка.
#[derive(Clone)]
pub struct WorkflowTaskExecutionStarter {
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl WorkflowTaskExecutionStarter {
    /// Создаёт стартер DAG-прогонов для подключения к `OfficeToolProvider`.
    pub fn new(settings: Arc<Settings>, recipients: Option<Arc<dyn RecipientResolver>>) -> Self {
        Self {
            settings,
            recipients,
        }
    }
}

#[async_trait]
impl TaskExecutionStarter for WorkflowTaskExecutionStarter {
    async fn start_execution(
        &self,
        conn: &mut PgConnection,
        input: StartTaskExecutionInput,
    ) -> Result<StartedTaskExecution> {
        start_task_execution(conn, &self.settings, self.recipients.as_deref(), input).await
    }
}

/// Перезапускает остановленный прогон с `current_node_key`, сохраняя кумулятивный бюджет задачи;
/// запрещено на задачах в статусе `done` или `cancelled` (409).
pub async fn restart_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    previous_run: &ExecutionRun,
) -> Result<ExecutionRun> {
    let task_status_raw: Option<String> = sqlx::query_scalar(
        "SELECT status FROM tasks WHERE id = $1 AND workspace_id = $2 FOR UPDATE",
    )
    .bind(previous_run.task_id)
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(task_status_raw) = task_status_raw else {
        return Err(AppError::not_found("Задача не найдена"));
    };
    let task_status: TaskStatus = task_status_raw.parse()?;
    if task_status.is_final() {
        return Err(AppError::conflict(format!(
            "Задача в итоговом статусе {task_status}: перезапуск запрещён"
        )));
    }
    if previous_run.status.is_active() {
        return Err(AppError::conflict("Прогон активен: перезапуск запрещён"));
    }
    if find_active_run(conn, previous_run.task_id).await?.is_some() {
        return Err(AppError::conflict("У задачи уже есть активный прогон"));
    }

    let plan = load_plan_for_task(conn, previous_run.task_id).await?;
    let version = load_version_for_run(conn, plan.id, None).await?;
    let definition: PlanDefinition = serde_json::from_value(version.definition.clone())?;

    let stop_node_key = previous_run
        .current_node_key
        .clone()
        .unwrap_or_else(|| definition.start.clone());
    let Some(node) = definition.node(&stop_node_key) else {
        return Err(AppError::new(
            http::StatusCode::NOT_FOUND,
            ERROR_PLAN_NOT_FOUND,
            "Нода остановки отсутствует в активной версии плана",
        ));
    };

    let prev_payload: Value = sqlx::query_scalar(
        "SELECT input_payload FROM node_executions \
         WHERE run_id = $1 AND node_key = $2 \
         ORDER BY visit_seq DESC, retry_seq DESC \
         LIMIT 1",
    )
    .bind(previous_run.id)
    .bind(&stop_node_key)
    .fetch_optional(&mut *conn)
    .await?
    .unwrap_or_else(|| json!({}));

    let limits = effective_run_limits(previous_run, settings);
    let limits_json = limits.to_json_value();
    let now = Utc::now();
    let new_run_id = Uuid::new_v4();

    // Новый прогон хранит собственный дельта-расход (`0`); `check_task_budgets` суммирует
    // расход по ВСЕМ `execution_runs` задачи, исключая обход бюджета и двойной учёт.
    let insert_sql = format!(
        "INSERT INTO execution_runs ( \
            id, workspace_id, project_id, task_id, plan_id, version_id, playbook_slug, \
            status, current_node_key, waiting_nodes_count, iterations, rework_count, \
            spent_cost_usd, spent_tokens, limits, started_at, created_at, updated_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, \
            $8, $9, 0, 0, 0, \
            0, 0, $10, $11, $11, $11 \
         ) \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let mut new_run: ExecutionRun = sqlx::query_as(&insert_sql)
        .bind(new_run_id)
        .bind(workspace_id)
        .bind(previous_run.project_id)
        .bind(previous_run.task_id)
        .bind(plan.id)
        .bind(version.id)
        .bind(&previous_run.playbook_slug)
        .bind(RUN_RUNNING)
        .bind(&stop_node_key)
        .bind(&limits_json)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_RUN_STARTED,
        format!("workflow_run:{}:started", new_run.id),
        json!({
            "entity_type": "workflow_run",
            "entity_id": new_run.id.to_string(),
            "workspace_id": new_run.workspace_id.to_string(),
            "project_id": new_run.project_id.to_string(),
            "task_id": new_run.task_id.to_string(),
            "run_id": new_run.id.to_string(),
            "plan_id": new_run.plan_id.to_string(),
            "version_id": new_run.version_id.to_string(),
            "status": new_run.status.as_str(),
            "start_node_key": stop_node_key,
            "limits": limits.to_event_json(),
        }),
    )
    .with_workspace_id(new_run.workspace_id)
    .with_project_id(new_run.project_id)
    .with_task_id(new_run.task_id);
    let _ = publish_event(conn, &ev).await?;

    let _ = change_task_status(
        conn,
        recipients,
        new_run.workspace_id,
        new_run.task_id,
        TaskStatus::InProgress,
        node.role(),
    )
    .await?;

    match create_node_execution(
        conn,
        settings,
        &mut new_run,
        node,
        prev_payload,
        None,
        0,
        None,
        None,
        None,
        "agent",
        None,
        true,
    )
    .await?
    {
        CreateNodeOutcome::Created(_) => {
            let _ = enqueue_tick(conn, new_run.workspace_id, new_run.id, new_run.task_id).await?;
        }
        CreateNodeOutcome::Stopped(code) => {
            new_run = fail_run(conn, settings, recipients, new_run.id, code).await?;
        }
    }

    Ok(new_run)
}

/// Перезапускает последний остановленный прогон задачи и возвращает `WorkflowRunResponse`.
pub async fn restart_task_workflow_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<WorkflowRunResponse> {
    let run = get_latest_run(conn, workspace_id, task_id).await?;
    let new_run = restart_run(conn, settings, recipients, workspace_id, &run).await?;
    let attempts = list_run_executions(conn, new_run.id).await?;
    let run_view = build_run_view(conn, settings, &new_run).await?;
    Ok(WorkflowRunResponse {
        run: run_view,
        attempts: attempts.iter().map(NodeExecutionView::from).collect(),
    })
}

/// Детерминированно пересчитывает `ExecutionRun.status`, `waiting_nodes_count` и `Task.status`.
///
/// Правило v2: `ExecutionRun.status == waiting_human` ТОЛЬКО когда
/// `running_or_queued == 0 AND waiting > 0`; пока активна любая ветка, прогон остаётся `running`.
pub async fn recompute_run_and_task_status(
    conn: &mut PgConnection,
    recipients: Option<&dyn RecipientResolver>,
    run_id: Uuid,
) -> Result<ExecutionRun> {
    let Some(run) = get_run_opt(conn, run_id).await? else {
        return Err(AppError::not_found("Прогон не найден"));
    };
    if run.status.is_final() {
        return Ok(run);
    }

    let active = active_executions(conn, run.id).await?;
    let running_or_queued = active
        .iter()
        .filter(|n| matches!(n.status, NodeExecStatus::Queued | NodeExecStatus::Running))
        .count();
    let waiting = active
        .iter()
        .filter(|n| n.status == NodeExecStatus::WaitingHuman)
        .count() as i32;

    let desired_run_status = if running_or_queued == 0 && waiting > 0 {
        RUN_WAITING_HUMAN
    } else {
        RUN_RUNNING
    };

    let update_sql = format!(
        "UPDATE execution_runs \
         SET status = $2, waiting_nodes_count = $3, updated_at = $4 \
         WHERE id = $1 \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let updated: ExecutionRun = sqlx::query_as(&update_sql)
        .bind(run.id)
        .bind(desired_run_status)
        .bind(waiting)
        .bind(Utc::now())
        .fetch_one(&mut *conn)
        .await?;

    let task = match get_task_by_id(conn, updated.task_id).await {
        Ok(t) => t,
        Err(_) => return Ok(updated),
    };
    if task.status.is_final() {
        return Ok(updated);
    }

    let open_acceptance: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM approvals \
         WHERE task_id = $1 AND kind = $2 AND status = $3 \
         LIMIT 1",
    )
    .bind(task.id)
    .bind(APPROVAL_KIND_TASK_ACCEPTANCE)
    .bind(APPROVAL_PENDING)
    .fetch_optional(&mut *conn)
    .await?;

    let open_other_approval: Option<Uuid> =
        sqlx::query_scalar("SELECT id FROM approvals WHERE task_id = $1 AND status = $2 LIMIT 1")
            .bind(task.id)
            .bind(APPROVAL_PENDING)
            .fetch_optional(&mut *conn)
            .await?;

    let open_question: Option<Uuid> =
        sqlx::query_scalar("SELECT id FROM questions WHERE task_id = $1 AND status = $2 LIMIT 1")
            .bind(task.id)
            .bind(QUESTION_PENDING)
            .fetch_optional(&mut *conn)
            .await?;

    let desired_task_status = if open_acceptance.is_some() {
        TaskStatus::AwaitingAcceptance
    } else if waiting > 0 || open_other_approval.is_some() || open_question.is_some() {
        TaskStatus::BlockedOnHuman
    } else {
        TaskStatus::InProgress
    };

    let active_role = active.iter().find_map(|n| n.role_key.as_deref());
    let _ = change_task_status(
        conn,
        recipients,
        updated.workspace_id,
        task.id,
        desired_task_status,
        active_role,
    )
    .await?;

    Ok(updated)
}

/// Завершает прогон успехом (`completed`) и переводит задачу в `done`.
pub async fn complete_run(
    conn: &mut PgConnection,
    recipients: Option<&dyn RecipientResolver>,
    run_id: Uuid,
) -> Result<ExecutionRun> {
    let Some(locked) = lock_run(conn, run_id).await? else {
        return Err(AppError::not_found("Прогон не найден"));
    };
    if locked.status.is_final() {
        return Ok(locked);
    }

    let spend = compute_task_spend(conn, locked.task_id).await?;
    let now = Utc::now();
    let update_sql = format!(
        "UPDATE execution_runs \
         SET status = $2, error_code = NULL, waiting_nodes_count = 0, \
             finished_at = $3, current_execution_id = NULL, updated_at = $3 \
         WHERE id = $1 \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let finished: ExecutionRun = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(RUN_COMPLETED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_RUN_FINISHED,
        format!("workflow_run:{}:finished", finished.id),
        json!({
            "entity_type": "workflow_run",
            "entity_id": finished.id.to_string(),
            "workspace_id": finished.workspace_id.to_string(),
            "project_id": finished.project_id.to_string(),
            "task_id": finished.task_id.to_string(),
            "run_id": finished.id.to_string(),
            "plan_id": finished.plan_id.to_string(),
            "version_id": finished.version_id.to_string(),
            "status": RUN_COMPLETED,
            "error_code": Value::Null,
            "iterations": finished.iterations,
            "rework_count": finished.rework_count,
            "spent_cost_usd": decimal_to_f64(spend.cost_usd),
            "spent_tokens": spend.tokens,
        }),
    )
    .with_workspace_id(finished.workspace_id)
    .with_project_id(finished.project_id)
    .with_task_id(finished.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("workflow_runs_total", &[("result", RUN_COMPLETED)]);
    let _ = change_task_status(
        conn,
        recipients,
        finished.workspace_id,
        finished.task_id,
        TaskStatus::Done,
        None,
    )
    .await?;

    Ok(finished)
}

/// Останавливает прогон отказом (`failed`), отменяет оставшиеся активные узлы и переводит задачу в `blocked`.
pub async fn fail_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run_id: Uuid,
    error_code: &str,
) -> Result<ExecutionRun> {
    let Some(locked) = lock_run(conn, run_id).await? else {
        return Err(AppError::not_found("Прогон не найден"));
    };
    if locked.status.is_final() {
        return Ok(locked);
    }

    for item in active_executions(conn, locked.id).await? {
        let _ = cancel_node_execution(conn, item.id, None).await?;
        if let Some(tid) = item.turn_id {
            let _ = cancel_pending_turn_questions(conn, tid).await?;
            let _ = cancel_pending_turn_approvals(conn, locked.workspace_id, tid, None).await?;
        }
        let _ = cancel_node_questions(conn, item.id).await?;
        let _ = cancel_node_approvals(conn, locked.workspace_id, item.id, None).await?;
    }

    let spend = compute_task_spend(conn, locked.task_id).await?;
    let now = Utc::now();
    let update_sql = format!(
        "UPDATE execution_runs \
         SET status = $2, error_code = $3, waiting_nodes_count = 0, \
             finished_at = $4, current_execution_id = NULL, updated_at = $4 \
         WHERE id = $1 \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let failed: ExecutionRun = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(RUN_FAILED)
        .bind(error_code)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_RUN_FINISHED,
        format!("workflow_run:{}:finished", failed.id),
        json!({
            "entity_type": "workflow_run",
            "entity_id": failed.id.to_string(),
            "workspace_id": failed.workspace_id.to_string(),
            "project_id": failed.project_id.to_string(),
            "task_id": failed.task_id.to_string(),
            "run_id": failed.id.to_string(),
            "plan_id": failed.plan_id.to_string(),
            "version_id": failed.version_id.to_string(),
            "status": RUN_FAILED,
            "error_code": error_code,
            "iterations": failed.iterations,
            "rework_count": failed.rework_count,
            "spent_cost_usd": decimal_to_f64(spend.cost_usd),
            "spent_tokens": spend.tokens,
        }),
    )
    .with_workspace_id(failed.workspace_id)
    .with_project_id(failed.project_id)
    .with_task_id(failed.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("workflow_runs_total", &[("result", RUN_FAILED)]);
    if STOP_EVENT_CODES.contains(&error_code) {
        publish_stop_event(conn, settings, &failed, spend, error_code).await?;
    }

    let _ = change_task_status(
        conn,
        recipients,
        failed.workspace_id,
        failed.task_id,
        TaskStatus::Blocked,
        None,
    )
    .await?;

    Ok(failed)
}

/// Отменяет активный `ExecutionRun` и все его активные узлы, ходы, вопросы и подтверждения.
pub async fn cancel_execution_run(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    run_id: Uuid,
    cancelled_by: Option<Uuid>,
) -> Result<ExecutionRun> {
    let Some(locked) = lock_run(conn, run_id).await? else {
        return Err(AppError::not_found("Прогон не найден"));
    };
    if locked.status.is_final() {
        return Err(AppError::conflict(format!(
            "Прогон в итоговом статусе {}: отмена запрещена",
            locked.status
        )));
    }

    for item in active_executions(conn, locked.id).await? {
        let _ = cancel_node_execution(conn, item.id, None).await?;
        if let Some(tid) = item.turn_id {
            let _ = cancel_pending_turn_questions(conn, tid).await?;
            let _ = cancel_pending_turn_approvals(conn, workspace_id, tid, None).await?;
        }
        let _ = cancel_node_questions(conn, item.id).await?;
        let _ = cancel_node_approvals(conn, workspace_id, item.id, None).await?;
    }
    let _ = cancel_task_approvals(conn, workspace_id, locked.task_id, &[], None).await?;

    let now = Utc::now();
    let update_sql = format!(
        "UPDATE execution_runs \
         SET status = $2, waiting_nodes_count = 0, finished_at = $3, \
             current_execution_id = NULL, updated_at = $3 \
         WHERE id = $1 \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let cancelled: ExecutionRun = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(RUN_CANCELLED)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_WORKFLOW_RUN_CANCELLED,
        format!("workflow_run:{}:cancelled", cancelled.id),
        json!({
            "entity_type": "workflow_run",
            "entity_id": cancelled.id.to_string(),
            "workspace_id": cancelled.workspace_id.to_string(),
            "project_id": cancelled.project_id.to_string(),
            "task_id": cancelled.task_id.to_string(),
            "run_id": cancelled.id.to_string(),
            "plan_id": cancelled.plan_id.to_string(),
            "version_id": cancelled.version_id.to_string(),
            "status": RUN_CANCELLED,
            "cancelled_by": cancelled_by.map(|u| u.to_string()),
            "iterations": cancelled.iterations,
            "rework_count": cancelled.rework_count,
        }),
    )
    .with_workspace_id(cancelled.workspace_id)
    .with_project_id(cancelled.project_id)
    .with_task_id(cancelled.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("workflow_runs_total", &[("result", RUN_CANCELLED)]);
    Ok(cancelled)
}

// --- Главный цикл тика DAG (`execution.tick` / `workflow.advance`) ---

/// Идемпотентно продвигает `ExecutionRun` до 48 раундов под блокировкой `FOR UPDATE`.
pub async fn tick_execution_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run_id: Uuid,
    expected_task_id: Option<Uuid>,
) -> Result<()> {
    let Some(locked) = lock_run(conn, run_id).await? else {
        return Ok(());
    };
    if let Some(tid) = expected_task_id
        && tid != locked.task_id
    {
        return Ok(());
    }
    if !locked.status.is_active() {
        return Ok(());
    }

    for _ in 0..MAX_ADVANCE_ROUNDS {
        let Some(mut current) = get_run_opt(conn, run_id).await? else {
            return Ok(());
        };
        if !current.status.is_active() {
            return Ok(());
        }
        if !tick_once(conn, settings, recipients, &mut current).await? {
            let _ = recompute_run_and_task_status(conn, recipients, current.id).await?;
            return Ok(());
        }
    }

    let _ = recompute_run_and_task_status(conn, recipients, run_id).await?;
    Ok(())
}

async fn load_node_of(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    execution: &NodeExecution,
    current_def: &PlanDefinition,
) -> Result<Option<PlanNode>> {
    if let Some(vid) = execution.plan_version_id
        && vid != run.version_id
        && let Some(ver) = get_version_opt(conn, vid).await?
    {
        let exec_def: PlanDefinition = serde_json::from_value(ver.definition)?;
        if let Some(n) = exec_def.node(&execution.node_key) {
            return Ok(Some(n.clone()));
        }
    }
    Ok(current_def.node(&execution.node_key).cloned())
}

async fn tick_once(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &mut ExecutionRun,
) -> Result<bool> {
    let all_execs = list_run_executions(conn, run.id).await?;
    let Some(version) = get_version_opt(conn, run.version_id).await? else {
        return Ok(false);
    };
    let definition: PlanDefinition = serde_json::from_value(version.definition)?;

    if all_execs.is_empty() {
        let start_key = run.current_node_key.as_deref().unwrap_or(&definition.start);
        let Some(start_node) = definition.node(start_key).cloned() else {
            return Ok(false);
        };
        match create_node_execution(
            conn,
            settings,
            run,
            &start_node,
            json!({}),
            None,
            0,
            None,
            None,
            None,
            "agent",
            None,
            true,
        )
        .await?
        {
            CreateNodeOutcome::Created(exec) => {
                let _ =
                    dispatch_execution(conn, settings, recipients, run, &exec, &definition).await?;
                return Ok(true);
            }
            CreateNodeOutcome::Stopped(code) => {
                let _ = fail_run(conn, settings, recipients, run.id, code).await?;
                return Ok(false);
            }
        }
    }

    // Шаг 1: синхронизация активных узлов (`queued`, `running`, `waiting_human`).
    let mut progressed = false;
    for item in &all_execs {
        match item.status {
            NodeExecStatus::Queued => {
                if ensure_dispatched(conn, settings, recipients, run, item, &definition).await? {
                    progressed = true;
                }
            }
            NodeExecStatus::WaitingHuman => {
                if let Some(turn_id) = item.turn_id {
                    if let Some(turn) = get_turn_opt(conn, turn_id).await? {
                        if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
                            let _ = finish_execution_by_turn(conn, run, item.id).await?;
                            progressed = true;
                        } else if turn.status == TURN_RUNNING {
                            sqlx::query("UPDATE node_executions SET status = $2 WHERE id = $1")
                                .bind(item.id)
                                .bind(NODE_EXEC_RUNNING)
                                .execute(&mut *conn)
                                .await?;
                            progressed = true;
                        }
                    }
                } else if let Some(decision) =
                    check_human_decision(conn, run, item, &definition).await?
                {
                    let _ = finish_node_execution(
                        conn,
                        item.id,
                        decision.status,
                        Some(decision.outcome),
                        decision.error_code,
                        decision.output_payload,
                        None,
                    )
                    .await?;
                    if decision.outcome == OUTCOME_HUMAN_REJECT {
                        return_task_to_work(conn, recipients, run).await?;
                    }
                    progressed = true;
                }
            }
            NodeExecStatus::Running => {
                if let Some(turn_id) = item.turn_id
                    && let Some(turn) = get_turn_opt(conn, turn_id).await?
                {
                    if turn.status == TURN_WAITING_HUMAN {
                        let _ = mark_node_waiting_human(conn, item.id).await?;
                        progressed = true;
                    } else if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
                        let _ = finish_execution_by_turn(conn, run, item.id).await?;
                        progressed = true;
                    }
                }
            }
            _ => {}
        }
    }

    if progressed {
        return Ok(true);
    }

    // Шаг 2: обработка завершённых немаршрутизированных узлов (frontier).
    let consumed_parents: HashSet<Uuid> = all_execs
        .iter()
        .filter_map(|e| e.parent_execution_id)
        .collect();
    let completed_join_groups: HashSet<(&str, Uuid)> = all_execs
        .iter()
        .filter(|e| e.node_type == NodeType::Join)
        .filter_map(|e| e.fanout_group_id.map(|gid| (e.node_key.as_str(), gid)))
        .collect();

    let frontier: Vec<&NodeExecution> = all_execs
        .iter()
        .filter(|e| {
            matches!(e.status, NodeExecStatus::Succeeded | NodeExecStatus::Failed)
                && !consumed_parents.contains(&e.id)
        })
        .collect();

    for item in frontier {
        let Some(node) = load_node_of(conn, run, item, &definition).await? else {
            continue;
        };

        // 2a. Завершённый `parallel_fanout`: порождаем параллельные ветки.
        if let PlanNode::ParallelFanout { ref branches, .. } = node
            && item.outcome.as_deref() == Some(OUTCOME_SUCCESS)
        {
            let spawned =
                spawn_fanout_branches(conn, settings, recipients, run, item, branches, &definition)
                    .await?;
            return Ok(spawned);
        }

        // 2b. Транзиентный ретрай внутри текущего визита (`retry_seq < max_retries`).
        if item.status == NodeExecStatus::Failed
            && should_retry(item, &node, item.error_code.as_deref(), settings)
        {
            match create_node_execution(
                conn,
                settings,
                run,
                &node,
                item.input_payload.clone(),
                Some(item.visit_seq),
                item.retry_seq + 1,
                item.fanout_group_id,
                Some(item.id),
                item.from_role.clone(),
                &item.source,
                item.git_branch.clone(),
                true,
            )
            .await?
            {
                CreateNodeOutcome::Created(retry_exec) => {
                    let _ = dispatch_execution(
                        conn,
                        settings,
                        recipients,
                        run,
                        &retry_exec,
                        &definition,
                    )
                    .await?;
                    return Ok(true);
                }
                CreateNodeOutcome::Stopped(code) => {
                    let _ = fail_run(conn, settings, recipients, run.id, code).await?;
                    return Ok(false);
                }
            }
        }

        let outcome_str = item.outcome.as_deref().unwrap_or(OUTCOME_FAILURE);
        let outcome = outcome_str
            .parse::<EdgeCondition>()
            .unwrap_or(EdgeCondition::Failure);
        let edge = definition.edge_for(&item.node_key, outcome);

        // 2c. Ветка `fanout_group_id` -> синхронизация в узле `join` (`all_succeeded` | `fail_fast`).
        if let Some(group_id) = item.fanout_group_id
            && let Some(join_node) =
                find_join_for_branch(&definition, &item.node_key, edge.map(|e| e.to_key.as_str()))
        {
            if completed_join_groups.contains(&(join_node.key(), group_id)) {
                continue;
            }
            let handled = evaluate_join(
                conn,
                settings,
                recipients,
                run,
                join_node,
                group_id,
                item,
                &definition,
                &all_execs,
            )
            .await?;
            if handled {
                return Ok(true);
            }
            continue;
        }

        // 2d. Терминальный узел с исходом `success` без исходящего ребра `success`.
        if edge.is_none() && outcome == EdgeCondition::Success {
            if active_executions(conn, run.id).await?.is_empty() {
                let _ = complete_run(conn, recipients, run.id).await?;
                return Ok(false);
            }
            continue;
        }

        // 2e. Обычный переход по ребру графа (или `fail_run` при нарушении бюджета/лимита/маршрута).
        let next = advance_run(conn, settings, recipients, run, item, outcome, &definition).await?;
        let Some(next_exec) = next else {
            return Ok(false);
        };
        let _ =
            dispatch_execution(conn, settings, recipients, run, &next_exec, &definition).await?;
        return Ok(true);
    }

    Ok(false)
}

async fn advance_run(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &mut ExecutionRun,
    attempt: &NodeExecution,
    outcome: EdgeCondition,
    definition: &PlanDefinition,
) -> Result<Option<NodeExecution>> {
    if !run.status.is_active() {
        return Ok(None);
    }

    // Идемпотентность: если потомок этого узла уже создан, не создаём дубль.
    let already_routed: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM node_executions WHERE run_id = $1 AND parent_execution_id = $2 LIMIT 1",
    )
    .bind(run.id)
    .bind(attempt.id)
    .fetch_optional(&mut *conn)
    .await?;
    if already_routed.is_some() {
        return Ok(None);
    }

    // Бюджет, лимиты и circuit breaker проверяются ДО `no_route`.
    let budget = check_task_budgets(conn, run, settings).await?;
    if budget.exhausted {
        let _ = fail_run(conn, settings, recipients, run.id, ERROR_BUDGET_EXHAUSTED).await?;
        return Ok(None);
    }

    let limits = effective_run_limits(run, settings);
    if check_iteration_limit(run.iterations, &limits).reached {
        let _ = fail_run(
            conn,
            settings,
            recipients,
            run.id,
            ERROR_ITERATION_LIMIT_REACHED,
        )
        .await?;
        return Ok(None);
    }
    if check_rework_limit(run.rework_count, outcome, &limits).reached {
        let _ = fail_run(
            conn,
            settings,
            recipients,
            run.id,
            ERROR_REWORK_LIMIT_REACHED,
        )
        .await?;
        return Ok(None);
    }

    if outcome == EdgeCondition::Failure && attempt.error_code.is_some() {
        let breaker =
            check_circuit_breaker(conn, run.id, settings.workflow_breaker_threshold).await?;
        if breaker.opened {
            let _ = fail_run(
                conn,
                settings,
                recipients,
                run.id,
                ERROR_CIRCUIT_BREAKER_OPEN,
            )
            .await?;
            return Ok(None);
        }
    }

    let Some(edge) = definition.edge_for(&attempt.node_key, outcome) else {
        let _ = fail_run(conn, settings, recipients, run.id, ERROR_NO_ROUTE).await?;
        return Ok(None);
    };
    let Some(next_node) = definition.node(&edge.to_key) else {
        let _ = fail_run(conn, settings, recipients, run.id, ERROR_NO_ROUTE).await?;
        return Ok(None);
    };

    if outcome.is_rework() {
        run.rework_count += 1;
        sqlx::query("UPDATE execution_runs SET rework_count = $2, updated_at = $3 WHERE id = $1")
            .bind(run.id)
            .bind(run.rework_count)
            .bind(Utc::now())
            .execute(&mut *conn)
            .await?;
        metrics().inc_counter("workflow_rework_total", &[("node_key", &attempt.node_key)]);
    }

    let payload = attempt
        .output_payload
        .clone()
        .unwrap_or_else(|| attempt.input_payload.clone());
    let next_fanout_group = if outcome.is_rework() {
        None
    } else {
        attempt.fanout_group_id
    };
    let next_branch = if next_fanout_group.is_some() {
        attempt.git_branch.clone()
    } else {
        None
    };

    match create_node_execution(
        conn,
        settings,
        run,
        next_node,
        payload,
        None,
        0,
        next_fanout_group,
        Some(attempt.id),
        attempt.role_key.clone(),
        "agent",
        next_branch,
        false,
    )
    .await?
    {
        CreateNodeOutcome::Created(exec) => Ok(Some(*exec)),
        CreateNodeOutcome::Stopped(code) => {
            let _ = fail_run(conn, settings, recipients, run.id, code).await?;
            Ok(None)
        }
    }
}

fn find_join_for_branch<'a>(
    definition: &'a PlanDefinition,
    branch_node_key: &str,
    edge_target: Option<&str>,
) -> Option<&'a PlanNode> {
    if let Some(target_key) = edge_target
        && let Some(target) = definition.node(target_key)
        && target.node_type() == NodeType::Join
    {
        return Some(target);
    }
    for edge in &definition.edges {
        if edge.from_key == branch_node_key
            && let Some(target) = definition.node(&edge.to_key)
            && target.node_type() == NodeType::Join
        {
            return Some(target);
        }
    }
    None
}

async fn spawn_fanout_branches(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &mut ExecutionRun,
    fanout_exec: &NodeExecution,
    branches: &[String],
    definition: &PlanDefinition,
) -> Result<bool> {
    let group_id = Uuid::new_v4();
    let mut created_any = false;

    for branch_key in branches {
        let Some(branch_node) = definition.node(branch_key) else {
            continue;
        };
        let isolated_branch = fanout_branch_name(run.task_id, branch_key, group_id);
        match create_node_execution(
            conn,
            settings,
            run,
            branch_node,
            fanout_exec.input_payload.clone(),
            None,
            0,
            Some(group_id),
            Some(fanout_exec.id),
            fanout_exec.from_role.clone(),
            "agent",
            Some(isolated_branch),
            true,
        )
        .await?
        {
            CreateNodeOutcome::Created(branch_exec) => {
                let _ =
                    dispatch_execution(conn, settings, recipients, run, &branch_exec, definition)
                        .await?;
                created_any = true;
            }
            CreateNodeOutcome::Stopped(code) => {
                let _ = fail_run(conn, settings, recipients, run.id, code).await?;
                return Ok(false);
            }
        }
    }

    Ok(created_any)
}

#[allow(clippy::too_many_arguments)]
async fn evaluate_join(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &mut ExecutionRun,
    join_node: &PlanNode,
    fanout_group_id: Uuid,
    trigger_exec: &NodeExecution,
    definition: &PlanDefinition,
    all_execs: &[NodeExecution],
) -> Result<bool> {
    let PlanNode::Join {
        mode, fanout_key, ..
    } = join_node
    else {
        return Ok(false);
    };

    let group_execs: Vec<&NodeExecution> = all_execs
        .iter()
        .filter(|e| e.fanout_group_id == Some(fanout_group_id))
        .collect();

    let mut latest_by_node: HashMap<&str, &NodeExecution> = HashMap::new();
    for item in &group_execs {
        let replace = match latest_by_node.get(item.node_key.as_str()) {
            None => true,
            Some(prev) => (item.visit_seq, item.retry_seq) >= (prev.visit_seq, prev.retry_seq),
        };
        if replace {
            latest_by_node.insert(item.node_key.as_str(), item);
        }
    }

    let mut expected_keys: Vec<String> = Vec::new();
    if let Some(fk) = fanout_key.as_deref()
        && let Some(PlanNode::ParallelFanout { branches, .. }) = definition.node(fk)
    {
        expected_keys.extend(branches.iter().cloned());
    }
    if expected_keys.is_empty() {
        for edge in &definition.edges {
            if edge.to_key == join_node.key() && !expected_keys.contains(&edge.from_key) {
                expected_keys.push(edge.from_key.clone());
            }
        }
    }
    if expected_keys.is_empty() {
        expected_keys.extend(latest_by_node.keys().map(|k| (*k).to_string()));
    }
    expected_keys.sort();
    expected_keys.dedup();

    let branch_states: Vec<Option<&NodeExecution>> = expected_keys
        .iter()
        .map(|k| latest_by_node.get(k.as_str()).copied())
        .collect();

    let has_final_failure = branch_states.iter().any(|opt| {
        opt.is_some_and(|item| {
            item.status == NodeExecStatus::Failed
                || item.outcome.as_deref() == Some(OUTCOME_FAILURE)
        })
    });

    // Режим `fail_fast`: немедленно отменяем активные соседние ветки группы при отказе любой ветки.
    if *mode == JoinMode::FailFast && has_final_failure {
        for sibling in &group_execs {
            if sibling.status.is_active() {
                let _ =
                    cancel_node_execution(conn, sibling.id, Some(FAIL_FAST_CANCELLED_CODE)).await?;
                if let Some(tid) = sibling.turn_id {
                    let _ = cancel_pending_turn_questions(conn, tid).await?;
                    let _ =
                        cancel_pending_turn_approvals(conn, run.workspace_id, tid, None).await?;
                }
                let _ = cancel_node_questions(conn, sibling.id).await?;
                let _ = cancel_node_approvals(conn, run.workspace_id, sibling.id, None).await?;
            }
        }
        let present: Vec<&NodeExecution> = branch_states.into_iter().flatten().collect();
        return finish_join_node(
            conn,
            settings,
            recipients,
            run,
            join_node,
            fanout_group_id,
            trigger_exec,
            &present,
            OUTCOME_FAILURE,
            NodeExecStatus::Failed,
        )
        .await;
    }

    // Ждём завершения всех ожидаемых веток этой `fanout_group_id`.
    if branch_states
        .iter()
        .any(|opt| opt.is_none_or(|item| !item.status.is_final()))
    {
        return Ok(false);
    }

    let completed: Vec<&NodeExecution> = branch_states.into_iter().flatten().collect();
    // Приоритет агрегации: `failure > rework (| human_reject) > success`.
    let has_rework = completed.iter().any(|item| {
        matches!(
            item.outcome.as_deref(),
            Some(OUTCOME_REWORK) | Some(OUTCOME_HUMAN_REJECT)
        )
    });
    let (agg_outcome, agg_status) = if has_final_failure {
        (OUTCOME_FAILURE, NodeExecStatus::Failed)
    } else if has_rework {
        (OUTCOME_REWORK, NodeExecStatus::Succeeded)
    } else {
        (OUTCOME_SUCCESS, NodeExecStatus::Succeeded)
    };

    finish_join_node(
        conn,
        settings,
        recipients,
        run,
        join_node,
        fanout_group_id,
        trigger_exec,
        &completed,
        agg_outcome,
        agg_status,
    )
    .await
}

#[allow(clippy::too_many_arguments)]
async fn finish_join_node(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &mut ExecutionRun,
    join_node: &PlanNode,
    fanout_group_id: Uuid,
    trigger_exec: &NodeExecution,
    branch_execs: &[&NodeExecution],
    aggregate_outcome: &str,
    aggregate_status: NodeExecStatus,
) -> Result<bool> {
    let mut branches_map = Map::new();
    let mut branch_refs = Vec::new();

    for item in branch_execs {
        branches_map.insert(
            item.node_key.clone(),
            json!({
                "status": item.status.as_str(),
                "outcome": item.outcome,
                "output": item.output_payload,
                "git_branch": item.git_branch,
                "head_commit_sha": item.head_commit_sha,
            }),
        );
        if let Some(git_ref) = item
            .head_commit_sha
            .as_deref()
            .or(item.git_branch.as_deref())
        {
            branch_refs.push(json!({
                "node_key": item.node_key,
                "ref": git_ref,
            }));
        }
    }

    let payload = json!({
        "branches": Value::Object(branches_map),
        "branch_refs": branch_refs,
    });

    let join_exec = match create_node_execution(
        conn,
        settings,
        run,
        join_node,
        payload.clone(),
        None,
        0,
        Some(fanout_group_id),
        Some(trigger_exec.id),
        None,
        "agent",
        None,
        false,
    )
    .await?
    {
        CreateNodeOutcome::Created(exec) => *exec,
        CreateNodeOutcome::Stopped(code) => {
            let _ = fail_run(conn, settings, recipients, run.id, code).await?;
            return Ok(true);
        }
    };

    let _ = finish_node_execution(
        conn,
        join_exec.id,
        aggregate_status,
        Some(aggregate_outcome),
        None,
        Some(payload),
        None,
    )
    .await?;
    Ok(true)
}

async fn ensure_dispatched(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &ExecutionRun,
    execution: &NodeExecution,
    definition: &PlanDefinition,
) -> Result<bool> {
    let Some(node) = load_node_of(conn, run, execution, definition).await? else {
        return Ok(false);
    };
    match node {
        PlanNode::Agent { .. } if execution.turn_id.is_some() => {
            if !has_pending_node_job(conn, execution.id).await? {
                let _ = enqueue_node(conn, run.workspace_id, execution.id).await?;
                return Ok(true);
            }
            Ok(false)
        }
        PlanNode::CommandGate { .. } | PlanNode::Merge { .. } => {
            if !has_pending_node_job(conn, execution.id).await? {
                let _ = enqueue_node(conn, run.workspace_id, execution.id).await?;
                return Ok(true);
            }
            Ok(false)
        }
        _ => dispatch_execution(conn, settings, recipients, run, execution, definition).await,
    }
}

async fn dispatch_execution(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    run: &ExecutionRun,
    execution: &NodeExecution,
    definition: &PlanDefinition,
) -> Result<bool> {
    if execution.status.is_final() {
        return Ok(false);
    }
    let Some(node) = load_node_of(conn, run, execution, definition).await? else {
        return Ok(false);
    };

    match node {
        PlanNode::Agent { ref role, .. } => {
            prepare_agent_execution(conn, run, execution, role).await?;
            let _ = enqueue_node(conn, run.workspace_id, execution.id).await?;
            Ok(false)
        }
        PlanNode::Gate { ref checks, .. } => {
            let artifacts = list_task_artifacts(conn, run.workspace_id, run.task_id).await?;
            let all_ok = checks.iter().all(|c| gate_check_passed(c, &artifacts));
            let (st, out) = if all_ok {
                (NodeExecStatus::Succeeded, OUTCOME_SUCCESS)
            } else {
                (NodeExecStatus::Failed, OUTCOME_FAILURE)
            };
            let _ =
                finish_node_execution(conn, execution.id, st, Some(out), None, None, None).await?;
            Ok(true)
        }
        PlanNode::CommandGate { .. } | PlanNode::Merge { .. } => {
            let _ = enqueue_node(conn, run.workspace_id, execution.id).await?;
            Ok(false)
        }
        PlanNode::ParallelFanout { .. } => {
            let _ = finish_node_execution(
                conn,
                execution.id,
                NodeExecStatus::Succeeded,
                Some(OUTCOME_SUCCESS),
                None,
                Some(execution.input_payload.clone()),
                None,
            )
            .await?;
            Ok(true)
        }
        PlanNode::Question {
            ref question,
            ref context,
            ..
        } => {
            let _ = ask_question(
                conn,
                settings,
                recipients,
                AskQuestionInput {
                    workspace_id: run.workspace_id,
                    project_id: run.project_id,
                    task_id: run.task_id,
                    step_id: None,
                    node_execution_id: Some(execution.id),
                    session_id: None,
                    turn_id: None,
                    question: question.clone(),
                    context: context.clone(),
                    deadline: None,
                    timeout_seconds: None,
                    now: None,
                },
            )
            .await?;
            let _ = mark_node_waiting_human(conn, execution.id).await?;
            let _ = recompute_run_and_task_status(conn, recipients, run.id).await?;
            Ok(false)
        }
        PlanNode::HumanApproval { ref summary, .. } => {
            let resolved_summary = match summary.as_deref().map(str::trim).filter(|s| !s.is_empty())
            {
                Some(s) => s.to_string(),
                None => build_acceptance_summary(conn, run, execution).await?,
            };
            let approval = request_approval(
                conn,
                settings,
                RequestApprovalInput {
                    workspace_id: run.workspace_id,
                    project_id: Some(run.project_id),
                    kind: ApprovalKind::TaskAcceptance,
                    session_id: None,
                    turn_id: None,
                    tool_call_id: None,
                    tool_name: None,
                    arguments: None,
                    task_id: Some(run.task_id),
                    step_id: None,
                    plan_version_id: None,
                    run_id: None,
                    execution_run_id: Some(run.id),
                    node_execution_id: Some(execution.id),
                    summary: Some(resolved_summary),
                    deadline: None,
                    timeout_seconds: None,
                    now: None,
                },
            )
            .await?;
            let _ = mark_node_waiting_human(conn, execution.id).await?;
            let _ = recompute_run_and_task_status(conn, recipients, run.id).await?;

            if let Some(res) = recipients {
                let _ = fanout_notifications(
                    conn,
                    res,
                    FanoutNotificationInput {
                        workspace_id: run.workspace_id,
                        project_id: Some(run.project_id),
                        kind: NotificationKind::AcceptanceRequested,
                        task_id: Some(run.task_id),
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
                    task_id = %run.task_id,
                    approval_id = %approval.id,
                    workspace_id = %run.workspace_id,
                    "workflow.notification_resolver_missing"
                );
            }
            Ok(false)
        }
        PlanNode::Join { .. } => Ok(false),
    }
}

async fn prepare_agent_execution(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    execution: &NodeExecution,
    role_key: &str,
) -> Result<()> {
    if execution.turn_id.is_some() {
        return Ok(());
    }
    let profile = resolve_profile(conn, run.workspace_id, run.project_id, role_key).await?;
    let role_name = profile.as_ref().map_or(role_key, |p| p.name.as_str());
    let title = format!("{role_name}: узел {}", execution.node_key);

    let agent_session = create_role_session(
        conn,
        run.workspace_id,
        run.project_id,
        role_key,
        run.task_id,
        None,
        Some(execution.id),
        Some(&title),
    )
    .await?;

    let content = format!(
        "Узел плана `{}` (визит {}, ретрай {}).\n\
         Профиль узла: {role_key}.\n\
         Заверши работу вызовом `handoff` с допустимым исходом из контекста графа.",
        execution.node_key, execution.visit_seq, execution.retry_seq
    );
    let turn = create_step_turn(conn, &agent_session, &content).await?;

    sqlx::query("UPDATE node_executions SET session_id = $2, turn_id = $3 WHERE id = $1")
        .bind(execution.id)
        .bind(agent_session.id)
        .bind(turn.id)
        .execute(&mut *conn)
        .await?;
    Ok(())
}

async fn build_acceptance_summary(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    execution: &NodeExecution,
) -> Result<String> {
    let mut parts = Vec::new();
    if let Some(obj) = execution.input_payload.as_object()
        && !obj.is_empty()
        && let Ok(serialized) = serde_json::to_string(&execution.input_payload)
    {
        parts.push(format!("Вход узла: {serialized}"));
    }
    let artifacts = list_task_artifacts(conn, run.workspace_id, run.task_id).await?;
    if !artifacts.is_empty() {
        let joined: Vec<String> = artifacts
            .iter()
            .map(|a| format!("{}: {}", a.kind.as_str(), a.title))
            .collect();
        parts.push(format!("Артефакты задачи: {}", joined.join(", ")));
    }
    if parts.is_empty() {
        Ok("Результат без описания: вход узла пуст, артефактов задачи нет.".to_string())
    } else {
        Ok(parts.join("\n"))
    }
}

async fn check_human_decision(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    execution: &NodeExecution,
    definition: &PlanDefinition,
) -> Result<Option<HumanDecision>> {
    let node = load_node_of(conn, run, execution, definition).await?;
    if matches!(node, Some(PlanNode::Question { .. })) {
        let row: Option<(String, Option<String>)> = sqlx::query_as(
            "SELECT status, answer FROM questions \
             WHERE node_execution_id = $1 \
             ORDER BY asked_at DESC \
             LIMIT 1",
        )
        .bind(execution.id)
        .fetch_optional(&mut *conn)
        .await?;
        let Some((status, answer)) = row else {
            return Ok(None);
        };
        if status == QUESTION_ANSWERED {
            return Ok(Some(HumanDecision {
                outcome: OUTCOME_SUCCESS,
                status: NodeExecStatus::Succeeded,
                error_code: None,
                output_payload: Some(json!({ "answer": answer.unwrap_or_default() })),
            }));
        }
        if status == QUESTION_EXPIRED {
            return Ok(Some(HumanDecision {
                outcome: OUTCOME_FAILURE,
                status: NodeExecStatus::Failed,
                error_code: Some(ERROR_QUESTION_TIMEOUT),
                output_payload: None,
            }));
        }
        return Ok(None);
    }

    let row: Option<(String, Option<String>)> = sqlx::query_as(
        "SELECT status, comment FROM approvals \
         WHERE node_execution_id = $1 AND kind = $2 \
         ORDER BY requested_at DESC \
         LIMIT 1",
    )
    .bind(execution.id)
    .bind(APPROVAL_KIND_TASK_ACCEPTANCE)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((status, comment)) = row else {
        return Ok(None);
    };
    if status == APPROVAL_APPROVED {
        return Ok(Some(HumanDecision {
            outcome: OUTCOME_SUCCESS,
            status: NodeExecStatus::Succeeded,
            error_code: None,
            output_payload: Some(json!({
                "decision": "approved",
                "comment": comment.unwrap_or_default(),
            })),
        }));
    }
    if status == APPROVAL_DENIED {
        return Ok(Some(HumanDecision {
            outcome: OUTCOME_HUMAN_REJECT,
            status: NodeExecStatus::Failed,
            error_code: None,
            output_payload: Some(json!({
                "decision": "denied",
                "comment": comment.unwrap_or_default(),
            })),
        }));
    }
    if status == APPROVAL_EXPIRED {
        return Ok(Some(HumanDecision {
            outcome: OUTCOME_FAILURE,
            status: NodeExecStatus::Failed,
            error_code: Some(ERROR_APPROVAL_TIMEOUT),
            output_payload: None,
        }));
    }
    Ok(None)
}

async fn return_task_to_work(
    conn: &mut PgConnection,
    recipients: Option<&dyn RecipientResolver>,
    run: &ExecutionRun,
) -> Result<()> {
    let task = match get_task_by_id(conn, run.task_id).await {
        Ok(t) => t,
        Err(_) => return Ok(()),
    };
    if task.status.is_final() {
        return Ok(());
    }
    let _ = change_task_status(
        conn,
        recipients,
        run.workspace_id,
        task.id,
        TaskStatus::InProgress,
        None,
    )
    .await?;
    Ok(())
}

// --- Исполнение узлов `execution.run_node` (`agent`, `command_gate`, `merge`) ---

/// Исполняет узел DAG (`agent`, `command_gate`, `merge`) в 3 фазы:
/// захват под lease -> исполнение без открытой транзакции БД -> финализация + `execution.tick`.
pub async fn run_node_execution(
    cfg: &WorkflowNodeRunnerConfig,
    job: &JobRecord,
    cancel: CancellationToken,
) -> Result<()> {
    let execution_id =
        uuid_field(&job.payload, "execution_id").or_else(|| uuid_field(&job.payload, "attempt_id"));
    let Some(execution_id) = execution_id else {
        return Ok(());
    };

    let owner = format!("execution-node:{}", job.id);
    // Фаза 1: захват узла под lease.
    let (claimed, run) = {
        let mut tx = cfg.db.pool().begin().await?;
        let Some(existing) = get_execution_opt(&mut tx, execution_id).await? else {
            tracing::warn!(execution_id = %execution_id, "workflow.execution_missing");
            return Ok(());
        };
        if existing.status != NodeExecStatus::Queued {
            return Ok(());
        }
        let Some(run) = get_run_opt(&mut tx, existing.run_id).await? else {
            return Ok(());
        };
        if !run.status.is_active() {
            return Ok(());
        }
        let Some(claimed) =
            claim_node_execution(&mut tx, &cfg.settings, execution_id, &owner).await?
        else {
            return Ok(());
        };
        tx.commit().await?;
        (claimed, run)
    };

    // Фоновый heartbeat lease узла.
    let hb_stop = CancellationToken::new();
    let hb_handle = {
        let pool = cfg.db.pool().clone();
        let settings = Arc::clone(&cfg.settings);
        let owner_owned = owner.clone();
        let stop = hb_stop.clone();
        let interval_secs = (settings.workflow_lease_seconds / 3).max(1) as u64;
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = stop.cancelled() => break,
                    _ = tokio::time::sleep(Duration::from_secs(interval_secs)) => {
                        if let Ok(mut conn) = pool.acquire().await {
                            match heartbeat_node_execution(&mut conn, &settings, execution_id, &owner_owned).await {
                                Ok(true) => {}
                                _ => break,
                            }
                        }
                    }
                }
            }
        })
    };

    let span_start = Utc::now();
    // Фаза 2: исполнение узла без удержания транзакции БД.
    let exec_result: Result<()> = match claimed.node_type {
        NodeType::CommandGate => execute_command_gate(cfg, claimed.id).await,
        NodeType::Merge => execute_merge_node(cfg, claimed.id).await,
        _ => execute_agent_node(cfg, &claimed, job, cancel.clone()).await,
    };

    hb_stop.cancel();
    let _ = hb_handle.await;

    let unexpected_error_code = match exec_result {
        Ok(()) => {
            record_span(
                "workflow.node",
                span_start,
                "ok",
                json!({
                    "node_type": claimed.node_type.as_str(),
                    "node_key": claimed.node_key,
                    "attempt": claimed.attempt,
                }),
            );
            None
        }
        Err(err) => {
            tracing::error!(
                execution_id = %claimed.id,
                node_key = %claimed.node_key,
                node_type = %claimed.node_type.as_str(),
                error_code = %err.code,
                "workflow.node_handler_error"
            );
            record_span(
                "workflow.node",
                span_start,
                "error",
                json!({
                    "node_type": claimed.node_type.as_str(),
                    "node_key": claimed.node_key,
                    "attempt": claimed.attempt,
                    "error_code": err.code,
                }),
            );
            Some(if err.code.is_empty() {
                ERROR_NODE_EXECUTION_ERROR.to_string()
            } else {
                err.code
            })
        }
    };

    // Если воркер прерван drain-отменой и нет доменной ошибки — не закрываем узел ложным failed.
    if cancel.is_cancelled() && unexpected_error_code.is_none() {
        return Ok(());
    }

    // Фаза 3: финализация в свежей транзакции + постановка `execution.tick`.
    let mut tx = cfg.db.pool().begin().await?;
    let Some(current) = get_execution_opt(&mut tx, claimed.id).await? else {
        return Ok(());
    };
    let Some(current_run) = get_run_opt(&mut tx, run.id).await? else {
        return Ok(());
    };

    if let Some(ref err_code) = unexpected_error_code {
        if !current.status.is_final() {
            let _ = finish_node_execution(
                &mut tx,
                current.id,
                NodeExecStatus::Failed,
                Some(OUTCOME_FAILURE),
                Some(err_code),
                None,
                None,
            )
            .await?;
        }
    } else if !matches!(current.node_type, NodeType::CommandGate | NodeType::Merge) {
        let _ = finish_execution_by_turn(&mut tx, &current_run, current.id).await?;
    }

    let updated_run =
        recompute_run_and_task_status(&mut tx, cfg.recipients.as_deref(), current_run.id).await?;
    if updated_run.status.is_active() {
        let _ = enqueue_tick(
            &mut tx,
            updated_run.workspace_id,
            updated_run.id,
            updated_run.task_id,
        )
        .await?;
    }
    tx.commit().await?;
    Ok(())
}

async fn execute_agent_node(
    cfg: &WorkflowNodeRunnerConfig,
    execution: &NodeExecution,
    job: &JobRecord,
    cancel: CancellationToken,
) -> Result<()> {
    let Some(turn_id) = execution.turn_id else {
        return Err(AppError::conflict_code(
            ERROR_NODE_EXECUTION_ERROR,
            "У модельного узла отсутствует turn_id",
        ));
    };
    let turn_cfg = TurnExecutionConfig {
        db: cfg.db.clone(),
        settings: Arc::clone(&cfg.settings),
        keyring: Arc::clone(&cfg.keyring),
        hooks: Arc::clone(&cfg.turn_hooks),
        adapter_factory: Arc::clone(&cfg.adapter_factory),
    };
    let req = ExecuteTurnRequest {
        turn_id,
        job_id: Some(job.id),
        attempt: job.attempts.max(1),
        worker_id: job.lease_owner.clone(),
        system_prompt_override: None,
        external_cancel: cancel,
    };
    let _ = execute_turn(&turn_cfg, req).await?;
    Ok(())
}

async fn execute_command_gate(cfg: &WorkflowNodeRunnerConfig, execution_id: Uuid) -> Result<()> {
    // Фаза 1: чтение параметров узла, политики `shell_exec` и секретов проекта.
    let (
        workspace_id,
        project_id,
        task_id,
        node_key,
        branch,
        commands,
        timeout_seconds,
        cwd,
        fail_outcome,
        secrets,
    ) = {
        let mut conn = cfg.db.pool().acquire().await?;
        let Some(execution) = get_execution_opt(&mut conn, execution_id).await? else {
            return Ok(());
        };
        let Some(run) = get_run_opt(&mut conn, execution.run_id).await? else {
            return Ok(());
        };
        let ver_id = execution.plan_version_id.unwrap_or(run.version_id);
        let Some(version) = get_version_opt(&mut conn, ver_id).await? else {
            return Ok(());
        };
        let definition: PlanDefinition = serde_json::from_value(version.definition)?;
        let Some(PlanNode::CommandGate {
            commands,
            timeout_seconds,
            cwd,
            fail_outcome,
            ..
        }) = definition.node(&execution.node_key).cloned()
        else {
            return Err(AppError::conflict_code(
                ERROR_NODE_EXECUTION_ERROR,
                "Узел не является command_gate",
            ));
        };

        let shell_mode = project_shell_exec_mode(&mut conn, run.project_id).await?;
        if shell_mode.as_deref() == Some("disabled") {
            let mut tx = cfg.db.pool().begin().await?;
            let _ = finish_node_execution(
                &mut tx,
                execution.id,
                NodeExecStatus::Failed,
                Some(OUTCOME_FAILURE),
                Some(ERROR_COMMAND_GATE_FORBIDDEN),
                None,
                None,
            )
            .await?;
            tx.commit().await?;
            return Ok(());
        }

        let task = get_task_by_id(&mut conn, run.task_id).await.ok();
        let branch = execution
            .git_branch
            .clone()
            .or_else(|| task.and_then(|t| t.git_branch))
            .unwrap_or_else(|| task_branch(run.task_id, None));
        let secrets = collect_project_secrets(&mut conn, run.project_id, &cfg.keyring).await?;
        (
            run.workspace_id,
            run.project_id,
            run.task_id,
            execution.node_key,
            branch,
            commands,
            timeout_seconds.max(1) as u64,
            cwd,
            fail_outcome,
            secrets,
        )
    };

    // Фаза 2 (вне транзакции БД): запуск команд в изолированном Docker-контейнере (`network="none"`).
    let (exit_code, combined_output) = run_commands_in_sandbox(
        &cfg.settings,
        &cfg.git_service,
        project_id,
        execution_id,
        &branch,
        &commands,
        timeout_seconds,
        cwd.as_deref(),
    )
    .await?;

    let redacted_output = redact_str_with_secrets(&combined_output, &secrets);
    let (truncated_output, _was_truncated, _omitted) =
        truncate_head_tail(redacted_output.as_bytes(), COMMAND_GATE_OUTPUT_MAX_BYTES);

    // Фаза 3: фиксация итога узла и сохранение отредактированного `report`-артефакта (<= 16 KiB) при сбое.
    let mut tx = cfg.db.pool().begin().await?;
    let Some(execution) = get_execution_opt(&mut tx, execution_id).await? else {
        return Ok(());
    };
    if exit_code == 0 {
        let _ = finish_node_execution(
            &mut tx,
            execution.id,
            NodeExecStatus::Succeeded,
            Some(OUTCOME_SUCCESS),
            None,
            Some(json!({
                "commands": commands,
                "exit_code": 0,
                "output": truncated_output,
            })),
            None,
        )
        .await?;
    } else {
        let mut artifact_id: Option<String> = None;
        if get_task_by_id(&mut tx, task_id).await.is_ok() {
            let content = if truncated_output.trim().is_empty() {
                format!("Команда завершилась с кодом {exit_code}")
            } else {
                truncated_output.clone()
            };
            let artifact = create_artifact(
                &mut tx,
                CreateArtifactInput {
                    workspace_id,
                    project_id,
                    task_id,
                    step_id: None,
                    node_execution_id: Some(execution.id),
                    kind: ArtifactKind::Report,
                    title: format!("Command gate `{node_key}` failed (exit {exit_code})"),
                    content: Some(content),
                    url: None,
                    metadata: Some(json!({
                        "node_key": node_key,
                        "exit_code": exit_code,
                        "commands": commands,
                    })),
                    now: None,
                },
            )
            .await?;
            artifact_id = Some(artifact.id.to_string());
        }
        let err_code = format!("command_gate_exit_{exit_code}");
        let _ = finish_node_execution(
            &mut tx,
            execution.id,
            NodeExecStatus::Failed,
            Some(fail_outcome.as_str()),
            Some(&err_code),
            Some(json!({
                "commands": commands,
                "exit_code": exit_code,
                "artifact_id": artifact_id,
                "output": truncated_output,
            })),
            None,
        )
        .await?;
    }
    tx.commit().await?;
    Ok(())
}

#[allow(clippy::too_many_arguments)]
async fn run_commands_in_sandbox(
    settings: &Settings,
    git_service: &HostGitService,
    project_id: Uuid,
    execution_id: Uuid,
    branch: &str,
    commands: &[String],
    timeout_seconds: u64,
    cwd: Option<&str>,
) -> Result<(i32, String)> {
    let docker = DockerCli::from_settings(settings)?;
    let use_volume = matches!(
        docker.mode(),
        SANDBOX_DOCKER_MODE_ROOTLESS | SANDBOX_DOCKER_MODE_REMOTE
    );
    let user_spec = match (settings.sandbox_uid, settings.sandbox_gid) {
        (Some(uid), Some(gid)) => format!("{uid}:{gid}"),
        _ => "1000:1000".to_string(),
    };

    // Экспортируем снимок ветки строго под пер-проектной блокировкой HostGitService (без мутации зеркала).
    let bundle_tmpdir = tempfile::Builder::new()
        .prefix("berry-gate-bundle-")
        .tempdir()
        .map_err(|err| {
            AppError::internal(format!(
                "Не удалось создать временный каталог для git bundle command_gate: {err}"
            ))
        })?;
    let bundle_file = bundle_tmpdir.path().join("gate.bundle");
    let exported = git_service
        .export_branch_bundle_with_fallback(
            project_id,
            branch,
            &bundle_file,
            Some(settings.git_max_bundle_bytes),
        )
        .await?;

    let mut workspace_volume: Option<String> = None;
    let mut host_workspace_dir: Option<PathBuf> = None;

    let workspace_path_str = if use_volume {
        let run_hex = execution_id.simple().to_string();
        let vol_name = format!("{VOLUME_PREFIX}-{run_hex}");
        let created = docker
            .create_volume(
                &vol_name,
                Some(&run_hex),
                RESOURCE_KIND_WORKSPACE_VOLUME,
                Some(settings.sandbox_disk_quota_mb),
            )
            .await?;
        workspace_volume = Some(created);
        "/workspace".to_string()
    } else {
        let root = PathBuf::from(&settings.sandbox_root);
        let workspace_dir = root.join("command_gates").join(execution_id.to_string());
        let ws_clone = workspace_dir.clone();
        tokio::task::spawn_blocking(move || fs::create_dir_all(&ws_clone))
            .await
            .map_err(|err| AppError::internal(format!("Ошибка подготовки command_gate: {err}")))?
            .map_err(|err| {
                AppError::internal(format!("Не удалось создать каталог command_gate: {err}"))
            })?;
        if let Some((ref path, ref bundle_ref, ref checkout_branch)) = exported
            && let Err(err) = git_service
                .unpack_bundle_into_dir(path, &workspace_dir, checkout_branch, bundle_ref)
                .await
        {
            let ws_err = workspace_dir;
            let _ = tokio::task::spawn_blocking(move || {
                let _ = fs::remove_dir_all(&ws_err);
            })
            .await;
            return Err(err);
        }
        let path_str = workspace_dir.to_string_lossy().into_owned();
        host_workspace_dir = Some(workspace_dir);
        path_str
    };

    let spec = SandboxContainerSpec {
        image: settings.sandbox_image.clone(),
        workspace_path: workspace_path_str,
        memory: settings.sandbox_memory.clone(),
        cpus: settings.sandbox_cpus.clone(),
        pids_limit: settings.sandbox_pids_limit,
        user: user_spec.clone(),
        timeout_seconds,
        network: "none".to_string(),
        run_id: Some(execution_id),
        nofile_limit: settings.sandbox_nofile_limit,
        tmpfs_size_mb: settings.sandbox_tmpfs_size_mb,
        read_only_rootfs: true,
        workspace_volume: workspace_volume.clone(),
        ..SandboxContainerSpec::default()
    };

    let container_name = match docker.start_container(&spec).await {
        Ok(name) => name,
        Err(err) => {
            if let Some(vol) = workspace_volume.as_deref() {
                let _ = docker.remove_volume(vol).await;
            }
            if let Some(dir) = host_workspace_dir {
                let _ = tokio::task::spawn_blocking(move || {
                    let _ = fs::remove_dir_all(&dir);
                })
                .await;
            }
            return Err(err);
        }
    };

    let mut outputs = Vec::with_capacity(commands.len());
    let mut final_exit = 0i32;

    let run_res: Result<()> = async {
        if use_volume && let Some((ref path, ref bundle_ref, ref checkout_branch)) = exported {
            let bundle_bytes = fs::read(path).map_err(|err| {
                AppError::internal(format!(
                    "Не удалось прочитать git bundle command_gate: {err}"
                ))
            })?;
            seed_container_workspace_from_bundle(
                &docker,
                &container_name,
                &user_spec,
                &bundle_bytes,
                checkout_branch,
                bundle_ref,
            )
            .await?;
        }
        for cmd in commands {
            let wrapped = match cwd.map(str::trim).filter(|s| !s.is_empty()) {
                Some(dir) => format!("cd {} && {cmd}", shlex_quote(dir)),
                None => cmd.clone(),
            };
            let res = docker
                .exec_in_container(
                    &container_name,
                    &wrapped,
                    timeout_seconds,
                    Some(user_spec.as_str()),
                    None,
                )
                .await?;
            let chunk = if res.stderr.is_empty() {
                res.stdout
            } else if res.stdout.is_empty() {
                res.stderr
            } else {
                format!("{}\n{}", res.stdout, res.stderr)
            };
            outputs.push(format!("$ {cmd}\n{}", chunk.trim()));
            if res.exit_code != 0 {
                final_exit = res.exit_code;
                break;
            }
        }
        Ok(())
    }
    .await;

    let _ = docker.stop_container(&container_name).await;
    if let Some(vol) = workspace_volume.as_deref() {
        let _ = docker.remove_volume(vol).await;
    }
    if let Some(ws_cleanup) = host_workspace_dir {
        let _ = tokio::task::spawn_blocking(move || {
            let _ = fs::remove_dir_all(&ws_cleanup);
        })
        .await;
    }

    run_res?;
    Ok((final_exit, outputs.join("\n\n")))
}

async fn execute_merge_node(cfg: &WorkflowNodeRunnerConfig, execution_id: Uuid) -> Result<()> {
    let (project_id, task_id, target_branch, branch_refs, has_repo) = {
        let mut conn = cfg.db.pool().acquire().await?;
        let Some(execution) = get_execution_opt(&mut conn, execution_id).await? else {
            return Ok(());
        };
        let Some(run) = get_run_opt(&mut conn, execution.run_id).await? else {
            return Ok(());
        };
        let task = get_task_by_id(&mut conn, run.task_id).await.ok();
        let has_repo = get_repository(&mut conn, run.project_id).await?.is_some();

        let ver_id = execution.plan_version_id.unwrap_or(run.version_id);
        let node_target_branch = match get_version_opt(&mut conn, ver_id).await? {
            Some(ver) => {
                let def: PlanDefinition = serde_json::from_value(ver.definition)?;
                match def.node(&execution.node_key) {
                    Some(PlanNode::Merge { target_branch, .. }) => target_branch.clone(),
                    _ => None,
                }
            }
            None => None,
        };

        let target_branch = node_target_branch
            .filter(|s| !s.trim().is_empty())
            .or_else(|| task.and_then(|t| t.git_branch))
            .unwrap_or_else(|| task_branch(run.task_id, None));

        let branch_refs: Vec<Value> = execution
            .input_payload
            .get("branch_refs")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter(|item| {
                        item.as_object()
                            .and_then(|o| o.get("ref"))
                            .and_then(Value::as_str)
                            .is_some_and(|s| !s.trim().is_empty())
                    })
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();

        (
            run.project_id,
            run.task_id,
            target_branch,
            branch_refs,
            has_repo,
        )
    };

    let refs: Vec<String> = branch_refs
        .iter()
        .filter_map(|item| item.get("ref").and_then(Value::as_str).map(str::to_string))
        .collect();
    let mirror_exists = cfg.git_service.mirror_path(project_id).is_dir();

    let mut merged_sha: Option<String> = None;
    let mut conflicting_files: Vec<String> = Vec::new();

    if has_repo && mirror_exists && refs.len() >= 2 {
        match cfg
            .git_service
            .git_merge_tree(project_id, &target_branch, &refs)
            .await?
        {
            MergeTreeOutcome::Merged { merged_sha: sha } => {
                merged_sha = Some(sha);
            }
            MergeTreeOutcome::Conflict {
                conflicting_files: files,
            } => {
                conflicting_files = files;
            }
        }
    }

    let mut tx = cfg.db.pool().begin().await?;
    let Some(execution) = get_execution_opt(&mut tx, execution_id).await? else {
        return Ok(());
    };
    if !conflicting_files.is_empty() {
        let _ = finish_node_execution(
            &mut tx,
            execution.id,
            NodeExecStatus::Failed,
            Some(OUTCOME_CONFLICT),
            Some(ERROR_MERGE_CONFLICT),
            Some(json!({
                "conflicting_files": conflicting_files,
                "branches": branch_refs,
            })),
            None,
        )
        .await?;
    } else {
        if let Some(ref sha) = merged_sha {
            sqlx::query(
                "UPDATE tasks SET git_branch = $2, head_commit_sha = $3, updated_at = $4 WHERE id = $1",
            )
            .bind(task_id)
            .bind(&target_branch)
            .bind(sha)
            .bind(Utc::now())
            .execute(&mut *tx)
            .await?;
        }
        let _ = finish_node_execution(
            &mut tx,
            execution.id,
            NodeExecStatus::Succeeded,
            Some(OUTCOME_SUCCESS),
            None,
            Some(json!({
                "merged_commit": merged_sha,
                "target_branch": target_branch,
                "branches": branch_refs,
            })),
            merged_sha.as_deref(),
        )
        .await?;
    }
    tx.commit().await?;
    Ok(())
}

// --- Хуки ожидания человека `WorkflowTurnHooks` (`berry_office::TurnWaitingHumanHooks`) ---

/// Хуки синхронизации `NodeExecution` / `ExecutionRun` / `Task` при переходе хода агента
/// в `waiting_human` и возврате в `running`.
#[derive(Clone, Default)]
pub struct WorkflowTurnHooks {
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl WorkflowTurnHooks {
    /// Создаёт хуки ожидания человека с опциональным резолвером получателей уведомлений.
    pub fn new(recipients: Option<Arc<dyn RecipientResolver>>) -> Self {
        Self { recipients }
    }

    /// Переводит активный `NodeExecution` хода в `waiting_human` и пересчитывает статусы прогона/задачи.
    pub async fn mark_waiting_human(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
        let row: Option<(Uuid, Uuid)> = sqlx::query_as(
            "SELECT id, run_id FROM node_executions \
             WHERE turn_id = $1 AND status = ANY($2) \
             LIMIT 1",
        )
        .bind(turn_id)
        .bind(NODE_EXEC_ACTIVE_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
        let Some((exec_id, run_id)) = row else {
            return Ok(());
        };
        let _ = mark_node_waiting_human(conn, exec_id).await?;
        let _ = recompute_run_and_task_status(conn, self.recipients.as_deref(), run_id).await?;
        Ok(())
    }

    /// Возвращает активный `NodeExecution` хода в `running` и пересчитывает статусы прогона/задачи.
    pub async fn mark_resumed(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
        let row: Option<(Uuid, Uuid, String)> = sqlx::query_as(
            "SELECT id, run_id, status FROM node_executions \
             WHERE turn_id = $1 AND status = ANY($2) \
             LIMIT 1",
        )
        .bind(turn_id)
        .bind(NODE_EXEC_ACTIVE_STATUSES)
        .fetch_optional(&mut *conn)
        .await?;
        let Some((exec_id, run_id, status)) = row else {
            return Ok(());
        };
        if status != NODE_EXEC_RUNNING {
            sqlx::query("UPDATE node_executions SET status = $2 WHERE id = $1")
                .bind(exec_id)
                .bind(NODE_EXEC_RUNNING)
                .execute(&mut *conn)
                .await?;
        }
        let _ = recompute_run_and_task_status(conn, self.recipients.as_deref(), run_id).await?;
        Ok(())
    }

    /// Пересчитывает статусы `ExecutionRun` и `Task`.
    pub async fn recompute_run_and_task_status(
        &self,
        conn: &mut PgConnection,
        run_id: Uuid,
    ) -> Result<ExecutionRun> {
        recompute_run_and_task_status(conn, self.recipients.as_deref(), run_id).await
    }
}

#[async_trait]
impl TurnWaitingHumanHooks for WorkflowTurnHooks {
    async fn on_waiting_human(
        &self,
        conn: &mut PgConnection,
        turn_id: Uuid,
        _wait_kind: &str,
    ) -> Result<()> {
        self.mark_waiting_human(conn, turn_id).await
    }

    async fn on_resumed(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
        self.mark_resumed(conn, turn_id).await
    }
}

/// Удобный хелпер для `WorkflowBudgetResponse` (используется маршрутом `PUT /workflow/budget`).
pub async fn build_budget_response(
    conn: &mut PgConnection,
    settings: &Settings,
    run: &ExecutionRun,
) -> Result<crate::models::WorkflowBudgetResponse> {
    let view = build_run_view(conn, settings, run).await?;
    Ok(crate::models::WorkflowBudgetResponse { run: view })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::PlanNode;

    #[test]
    fn shlex_quote_escapes_special_characters_safely() {
        assert_eq!(shlex_quote("backend/src"), "backend/src");
        assert_eq!(shlex_quote("my dir"), "'my dir'");
        assert_eq!(shlex_quote("a'b;rm -rf /"), "'a'\"'\"'b;rm -rf /'");
        assert_eq!(shlex_quote(""), "''");
    }

    #[test]
    fn fanout_branch_name_and_retry_helpers_work_deterministically() {
        let task_id = Uuid::parse_str("12345678-1111-2222-3333-444444444444").unwrap();
        let group_id = Uuid::parse_str("abcdef01-5555-6666-7777-888888888888").unwrap();
        assert_eq!(
            fanout_branch_name(task_id, "backend_work", group_id),
            "berry/task-12345678/branch-backend_work-abcdef01"
        );

        let settings = Settings::default();
        let node = PlanNode::Agent {
            key: "dev".to_string(),
            title: "Dev".to_string(),
            role: "engineer".to_string(),
            instructions: None,
            output_schema: None,
            max_attempts: None,
            max_retries: Some(2),
        };
        assert_eq!(max_retries_for(&node, &settings), 2);

        let mut exec = NodeExecution {
            id: Uuid::new_v4(),
            run_id: Uuid::new_v4(),
            task_id,
            plan_version_id: None,
            node_key: "dev".to_string(),
            node_type: NodeType::Agent,
            role_key: Some("engineer".to_string()),
            from_role: None,
            source: "agent".to_string(),
            visit_seq: 1,
            retry_seq: 0,
            attempt: 1,
            fanout_group_id: None,
            parent_execution_id: None,
            git_branch: None,
            head_commit_sha: None,
            status: NodeExecStatus::Failed,
            outcome: Some("failure".to_string()),
            input_payload: json!({}),
            output_payload: None,
            error_code: Some("provider_timeout".to_string()),
            session_id: None,
            turn_id: None,
            lease_owner: None,
            lease_expires_at: None,
            heartbeat_at: None,
            deadline_at: None,
            started_at: None,
            finished_at: None,
            created_at: Utc::now(),
        };
        assert!(should_retry(
            &exec,
            &node,
            Some("provider_timeout"),
            &settings
        ));
        assert!(!should_retry(&exec, &node, Some("no_handoff"), &settings));
        exec.retry_seq = 2;
        assert!(!should_retry(
            &exec,
            &node,
            Some("provider_timeout"),
            &settings
        ));
    }

    #[test]
    fn gate_check_evaluates_artifact_exists_and_min_count() {
        let now = Utc::now();
        let make_art = |kind: ArtifactKind| Artifact {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            task_id: Uuid::new_v4(),
            step_id: None,
            node_execution_id: None,
            kind,
            title: "t".to_string(),
            content: Some("c".to_string()),
            url: None,
            version: 1,
            metadata: json!({}),
            created_at: now,
            updated_at: now,
        };
        let arts = vec![
            make_art(ArtifactKind::Spec),
            make_art(ArtifactKind::Report),
            make_art(ArtifactKind::Report),
        ];

        assert!(gate_check_passed(
            &GateCheck {
                kind: GateCheckKind::ArtifactExists,
                artifact_kind: Some("spec".to_string()),
                min_count: 1,
            },
            &arts
        ));
        assert!(!gate_check_passed(
            &GateCheck {
                kind: GateCheckKind::ArtifactExists,
                artifact_kind: Some("diff".to_string()),
                min_count: 1,
            },
            &arts
        ));
        assert!(gate_check_passed(
            &GateCheck {
                kind: GateCheckKind::ArtifactCountMin,
                artifact_kind: Some("report".to_string()),
                min_count: 2,
            },
            &arts
        ));
        assert!(!gate_check_passed(
            &GateCheck {
                kind: GateCheckKind::ArtifactCountMin,
                artifact_kind: Some("report".to_string()),
                min_count: 3,
            },
            &arts
        ));
    }

    #[tokio::test]
    async fn command_gate_locked_bundle_export_and_unpack_never_mutates_bare_mirror() {
        let tmp = tempfile::tempdir().unwrap();
        let pid = Uuid::new_v4();
        let src = tmp.path().join("src");
        fs::create_dir_all(&src).unwrap();
        fs::write(src.join("check.txt"), "gate-ok\n").unwrap();

        let run_cmd = |args: &[&str], dir: &std::path::Path| {
            let status = std::process::Command::new("git")
                .args(args)
                .current_dir(dir)
                .status()
                .unwrap();
            assert!(status.success(), "git {:?} failed", args);
        };
        run_cmd(&["init", "-q", "-b", "main"], &src);
        run_cmd(
            &[
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "add",
                "check.txt",
            ],
            &src,
        );
        run_cmd(
            &[
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ],
            &src,
        );

        let sb_root = tmp.path().join("sb");
        let bare = sb_root.join("repos").join(format!("{pid}.git"));
        fs::create_dir_all(bare.parent().unwrap()).unwrap();
        run_cmd(
            &[
                "clone",
                "-q",
                "--bare",
                src.to_str().unwrap(),
                bare.to_str().unwrap(),
            ],
            tmp.path(),
        );

        let git_svc = HostGitService::new(sb_root, false, None);
        let bundle_path = tmp.path().join("gate.bundle");
        let (exported_path, bundle_ref, checkout_branch) = git_svc
            .export_branch_bundle_with_fallback(pid, "berry/nonexistent", &bundle_path, None)
            .await
            .unwrap()
            .expect("bundle must be exported via HEAD fallback");
        assert_eq!(bundle_ref, "HEAD");
        assert_eq!(checkout_branch, "main");

        let unpack_dir = tmp.path().join("unpacked");
        git_svc
            .unpack_bundle_into_dir(&exported_path, &unpack_dir, &checkout_branch, &bundle_ref)
            .await
            .unwrap();
        assert_eq!(
            fs::read_to_string(unpack_dir.join("check.txt")).unwrap(),
            "gate-ok\n"
        );
        // Bare-зеркало не получило мутирующий файл index.
        assert!(!bare.join("index").exists());
    }
}
