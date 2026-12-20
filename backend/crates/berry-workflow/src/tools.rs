//! Тулзы DAG-движка (`workflow_plan`, динамический графовый `handoff`), резолвер
//! контекста активного узла (`resolve_active_node_context`) и `WorkflowToolProvider`
//! (`berry_tools::ToolProvider`).

use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{AgentSession, ToolKind, ToolMode, ToolSpec, get_session_by_id};
use berry_core::{Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_office::{
    ERROR_HANDOFF_ALREADY_DONE, ERROR_HANDOFF_NOT_ALLOWED, ERROR_INVALID_ARGUMENTS,
    ERROR_INVALID_HANDOFF_PAYLOAD, EVENT_HANDOFF_CREATED, GraphNodeContext, OFFICE_TOOL_HANDOFF,
    OFFICE_TOOL_REQUEST_ACCEPTANCE, RecipientResolver, TOOL_WORKFLOW_PLAN, canonical_role_key,
    get_task, known_profile_keys,
};
use berry_tools::{
    ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolHandler, ToolProvider,
    ToolRegistryBuilder,
};
use serde_json::{Map, Value, json};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::contracts::{
    ERROR_INVALID_PLAN, ERROR_OUTCOME_REQUIRED, NODE_EXEC_ACTIVE_STATUSES, OUTCOME_FAILURE,
    OUTCOME_REWORK, OUTCOME_SUCCESS, PlanDefinition, PlanNode, plan_json_schema,
};
use crate::engine::{get_run_opt, start_run_for_version};
use crate::models::{ExecutionRun, NODE_EXECUTION_COLUMNS, NodeExecution};
use crate::plans::{SaveWorkflowVersionInput, get_version_opt, save_workflow_version};

/// Имя тулза сохранения версии DAG-плана.
pub const WORKFLOW_PLAN_TOOL_NAME: &str = TOOL_WORKFLOW_PLAN;
/// Имя тулза графовой передачи результата узла.
pub const WORKFLOW_HANDOFF_TOOL_NAME: &str = OFFICE_TOOL_HANDOFF;
/// Исходы handoff по умолчанию (если список допустимых исходов не задан).
pub const DEFAULT_HANDOFF_OUTCOMES: &[&str] = &[OUTCOME_SUCCESS, OUTCOME_REWORK, OUTCOME_FAILURE];

/// Информация об активном узле DAG для сборки `RoleContext` / `ToolBootstrapContext`.
#[derive(Debug, Clone, Default)]
pub struct ActiveWorkflowNodeContext {
    pub in_workflow_run: bool,
    pub node_execution_id: Option<Uuid>,
    pub graph_context: Option<GraphNodeContext>,
    pub allowed_outcomes: Vec<String>,
    pub output_schema: Option<Value>,
}

/// Определяет активный `NodeExecution` сессии, допустимые `outcome` и `output_schema`.
pub async fn resolve_active_node_context(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
) -> Result<ActiveWorkflowNodeContext> {
    let mut execution: Option<NodeExecution> = None;
    if let Some(exec_id) = agent_session.node_execution_id {
        let sql = format!("SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE id = $1");
        execution = sqlx::query_as(&sql)
            .bind(exec_id)
            .fetch_optional(&mut *conn)
            .await?;
    }
    if execution.is_none() {
        let sql = format!(
            "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
             WHERE session_id = $1 AND status = ANY($2) \
             ORDER BY created_at DESC, id DESC \
             LIMIT 1"
        );
        execution = sqlx::query_as(&sql)
            .bind(agent_session.id)
            .bind(NODE_EXEC_ACTIVE_STATUSES)
            .fetch_optional(&mut *conn)
            .await?;
    }

    let Some(exec) = execution else {
        return Ok(ActiveWorkflowNodeContext::default());
    };
    if !exec.status.is_active() {
        return Ok(ActiveWorkflowNodeContext::default());
    }

    let Some(run) = get_run_opt(conn, exec.run_id).await? else {
        return Ok(ActiveWorkflowNodeContext::default());
    };
    let ver_id = exec.plan_version_id.unwrap_or(run.version_id);
    let Some(version) = get_version_opt(conn, ver_id).await? else {
        return Ok(ActiveWorkflowNodeContext {
            in_workflow_run: true,
            node_execution_id: Some(exec.id),
            ..ActiveWorkflowNodeContext::default()
        });
    };

    let definition: PlanDefinition = serde_json::from_value(version.definition)?;
    let node = definition.node(&exec.node_key);
    let outcomes = definition.allowed_agent_outcomes(&exec.node_key);
    let (output_schema, node_instructions) = match node {
        Some(PlanNode::Agent {
            output_schema,
            instructions,
            ..
        }) => (output_schema.clone(), instructions.clone()),
        _ => (None, None),
    };

    let graph_context = GraphNodeContext {
        node_key: exec.node_key.clone(),
        allowed_outcomes: outcomes.clone(),
        output_schema: output_schema.clone(),
        node_instructions,
        git_branch: exec.git_branch.clone(),
    };

    Ok(ActiveWorkflowNodeContext {
        in_workflow_run: true,
        node_execution_id: Some(exec.id),
        graph_context: Some(graph_context),
        allowed_outcomes: outcomes,
        output_schema,
    })
}

/// Спецификация тулза `workflow_plan` с полной JSON Schema определения плана.
pub fn workflow_plan_spec() -> ToolSpec {
    let mut plan_schema = plan_json_schema();
    if let Value::Object(ref mut map) = plan_schema {
        map.insert(
            "description".to_string(),
            Value::String(
                "План задачи: стартовая нода, ноды, рёбра с условиями и лимиты.".to_string(),
            ),
        );
    }

    ToolSpec {
        name: WORKFLOW_PLAN_TOOL_NAME.to_string(),
        description: "Сохранить новую версию плана задачи: стартовая нода, ноды, рёбра и лимиты."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "plan": plan_schema,
                "summary": {
                    "type": "string",
                    "description": "Описание изменений плана: попадает в подтверждение человека, но не в журнал событий."
                }
            },
            "required": ["plan"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Строит динамический `ToolSpec` для графового `handoff` по допустимым исходам
/// и опциональной `output_schema` узла.
pub fn build_workflow_handoff_spec(
    allowed_outcomes: &[String],
    output_schema: Option<&Value>,
) -> ToolSpec {
    let mut outcomes: Vec<String> = Vec::new();
    for item in allowed_outcomes {
        if !item.trim().is_empty() && !outcomes.contains(item) {
            outcomes.push(item.clone());
        }
    }
    if outcomes.is_empty() {
        outcomes = DEFAULT_HANDOFF_OUTCOMES
            .iter()
            .map(|s| (*s).to_string())
            .collect();
    }

    let has_schema = output_schema
        .and_then(Value::as_object)
        .is_some_and(|obj| !obj.is_empty());
    let details_schema = if has_schema {
        output_schema
            .cloned()
            .unwrap_or_else(|| json!({"type": "object"}))
    } else {
        json!({
            "type": "object",
            "description": "Структурированные детали результата работы узла."
        })
    };

    let mut required = vec!["outcome".to_string()];
    if let Some(req_arr) = output_schema
        .and_then(|s| s.get("required"))
        .and_then(Value::as_array)
        && !req_arr.is_empty()
    {
        required.push("details".to_string());
    }

    let outcome_desc = format!(
        "Исход работы текущего узла. Допустимые значения: {}.",
        outcomes.join(", ")
    );

    ToolSpec {
        name: WORKFLOW_HANDOFF_TOOL_NAME.to_string(),
        description:
            "Завершить работу текущего узла и передать структурированный результат дальше по графу."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": outcomes,
                    "description": outcome_desc,
                },
                "summary": {
                    "type": "string",
                    "description": "Краткое описание выполненной работы и передачи."
                },
                "artifacts": {
                    "type": "array",
                    "items": { "type": "string" },
                    "description": "Список идентификаторов созданных или обновлённых артефактов."
                },
                "git_ref": {
                    "type": "string",
                    "description": "Ветка или SHA коммита с внесёнными изменениями."
                },
                "details": details_schema,
                "to_role": {
                    "type": "string",
                    "description": "Необязательный ключ роли получателя (не требуется для графа)."
                },
                "payload": {
                    "type": "object",
                    "description": "Дополнительный совместимый объект данных (объединяется с `details`)."
                }
            },
            "required": required,
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Обработчик тулза `workflow_plan`: сохраняет версию плана и при `v1 active` запускает прогон.
#[derive(Clone)]
pub struct WorkflowPlanTool {
    pool: PgPool,
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl WorkflowPlanTool {
    /// Создаёт обработчик тулза `workflow_plan`.
    pub fn new(
        pool: PgPool,
        settings: Arc<Settings>,
        recipients: Option<Arc<dyn RecipientResolver>>,
    ) -> Self {
        Self {
            pool,
            settings,
            recipients,
        }
    }
}

#[async_trait]
impl ToolHandler for WorkflowPlanTool {
    fn spec(&self) -> ToolSpec {
        workflow_plan_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(plan_val) = args.get("plan").filter(|v| v.is_object()).cloned() else {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "План должен быть объектом",
            ));
        };
        let summary = match args.get("summary") {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => {
                let trimmed = s.trim();
                if trimmed.is_empty() {
                    None
                } else {
                    Some(trimmed.to_string())
                }
            }
            Some(_) => {
                return Ok(ToolExecResult::error(
                    ERROR_INVALID_ARGUMENTS,
                    "Описание изменений должно быть строкой",
                ));
            }
        };

        let mut tx = self.pool.begin().await?;
        let Some(agent_session) = get_session_by_id(&mut tx, ctx.session_id).await? else {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Сессия хода не найдена",
            ));
        };
        let Some(task_id) = agent_session.task_id else {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Планирование доступно только из шага задачи",
            ));
        };
        let task = match get_task(&mut tx, ctx.workspace_id, task_id).await {
            Ok(t) => t,
            Err(_) => {
                return Ok(ToolExecResult::error(
                    ERROR_INVALID_ARGUMENTS,
                    "Задача шага не найдена",
                ));
            }
        };

        let known_roles = known_profile_keys(&mut tx, ctx.workspace_id, ctx.project_id).await?;
        let version = match save_workflow_version(
            &mut tx,
            &self.settings,
            self.recipients.as_deref(),
            SaveWorkflowVersionInput {
                workspace_id: ctx.workspace_id,
                task_id: task.id,
                definition: plan_val,
                known_roles,
                created_by_step_id: agent_session.step_id,
                created_by_execution_id: agent_session.node_execution_id,
                created_by_user_id: None,
                summary,
                from_approved_playbook: false,
            },
        )
        .await
        {
            Ok(v) => v,
            Err(err) if err.code == ERROR_INVALID_PLAN => {
                let problems = err
                    .details
                    .get("problems")
                    .cloned()
                    .unwrap_or_else(|| json!([]));
                let body = json!({
                    "error": ERROR_INVALID_PLAN,
                    "problems": problems,
                });
                return Ok(ToolExecResult::error(ERROR_INVALID_PLAN, body.to_string()));
            }
            Err(err) => {
                return Ok(ToolExecResult::error(err.code, err.message));
            }
        };

        let run = start_run_for_version(
            &mut tx,
            &self.settings,
            self.recipients.as_deref(),
            ctx.workspace_id,
            task.id,
            &version,
            None,
            None,
            "agent",
        )
        .await?;

        tx.commit().await?;

        let start_node_key = version
            .definition
            .get("start")
            .and_then(Value::as_str)
            .unwrap_or("");
        let out = json!({
            "plan_id": version.plan_id.to_string(),
            "version_id": version.id.to_string(),
            "version": version.version,
            "status": version.status.as_str(),
            "start_node_key": start_node_key,
            "approval_id": version.approval_id.map(|u| u.to_string()),
            "run_id": run.map(|r| r.id.to_string()),
        });
        Ok(ToolExecResult::ok(out.to_string()))
    }
}

/// Обработчик динамического графового тулза `handoff` внутри активного `NodeExecution`.
#[derive(Clone)]
pub struct WorkflowHandoffTool {
    pool: PgPool,
    spec: ToolSpec,
}

impl WorkflowHandoffTool {
    /// Создаёт графовый `handoff` с динамическими допустимыми исходами и `output_schema`.
    pub fn new(pool: PgPool, allowed_outcomes: &[String], output_schema: Option<&Value>) -> Self {
        Self {
            pool,
            spec: build_workflow_handoff_spec(allowed_outcomes, output_schema),
        }
    }
}

#[async_trait]
impl ToolHandler for WorkflowHandoffTool {
    fn spec(&self) -> ToolSpec {
        self.spec.clone()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let mut tx = self.pool.begin().await?;
        let Some((execution, run, definition)) = lock_execution_context(&mut tx, ctx).await? else {
            return Ok(ToolExecResult::error(
                ERROR_HANDOFF_NOT_ALLOWED,
                "Графовый handoff доступен только внутри активного узла прогона",
            ));
        };

        if let Some(ref existing_outcome) = execution.outcome {
            return Ok(ToolExecResult::error(
                ERROR_HANDOFF_ALREADY_DONE,
                format!(
                    "Handoff для узла {} уже зафиксирован с исходом {existing_outcome}; повторный вызов запрещён.",
                    execution.node_key
                ),
            ));
        }

        let node = definition.node(&execution.node_key);
        let allowed = definition.allowed_agent_outcomes(&execution.node_key);
        let outcome = args
            .get("outcome")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        if outcome.is_empty() {
            return Ok(ToolExecResult::error(
                ERROR_OUTCOME_REQUIRED,
                format!(
                    "Укажите исход работы (`outcome`). Допустимые значения: {}",
                    allowed.join(", ")
                ),
            ));
        }
        if !allowed.iter().any(|item| item == outcome) {
            return Ok(ToolExecResult::error(
                ERROR_HANDOFF_NOT_ALLOWED,
                format!(
                    "Исход `{outcome}` недопустим для узла `{}`. Допустимые исходы: {}",
                    execution.node_key,
                    allowed.join(", ")
                ),
            ));
        }

        let edge = definition.edge_for_str(&execution.node_key, outcome);
        let next_node = edge.and_then(|e| definition.node(&e.to_key));
        if let Some(e) = edge
            && next_node.is_none()
        {
            return Ok(ToolExecResult::error(
                ERROR_HANDOFF_NOT_ALLOWED,
                format!("В плане отсутствует целевой узел `{}`", e.to_key),
            ));
        }

        if let Some(raw_to_role) = args
            .get("to_role")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            && let Some(PlanNode::Agent {
                key: next_key,
                role: next_role,
                ..
            }) = next_node
            && canonical_role_key(raw_to_role) != canonical_role_key(next_role)
        {
            return Ok(ToolExecResult::error(
                ERROR_HANDOFF_NOT_ALLOWED,
                format!(
                    "Ребро плана по исходу `{outcome}` ведёт в узел `{next_key}` \
                     с профилем `{next_role}`, а не `{raw_to_role}`"
                ),
            ));
        }

        let output_schema = match node {
            Some(PlanNode::Agent { output_schema, .. }) => output_schema.as_ref(),
            _ => None,
        };
        let (envelope, problems) = validate_handoff_envelope(&args, outcome, output_schema);
        if !problems.is_empty() {
            let body = json!({
                "error": ERROR_INVALID_HANDOFF_PAYLOAD,
                "problems": problems,
            });
            return Ok(ToolExecResult::error(
                ERROR_INVALID_HANDOFF_PAYLOAD,
                body.to_string(),
            ));
        }

        let head_sha = if execution.head_commit_sha.is_none() {
            envelope
                .get("git_ref")
                .and_then(Value::as_str)
                .map(|s| s.chars().take(64).collect::<String>())
        } else {
            execution.head_commit_sha.clone()
        };

        sqlx::query(
            "UPDATE node_executions \
             SET outcome = $2, output_payload = $3, head_commit_sha = $4 \
             WHERE id = $1",
        )
        .bind(execution.id)
        .bind(outcome)
        .bind(&envelope)
        .bind(&head_sha)
        .execute(&mut *tx)
        .await?;

        let payload_size = serde_json::to_vec(&envelope).map_or(0, |v| v.len());
        let next_role = next_node.and_then(PlanNode::role);
        let ev = PublishInput::new(
            EVENT_HANDOFF_CREATED,
            format!("handoff:{}:created", execution.id),
            json!({
                "entity_type": "handoff",
                "entity_id": execution.id.to_string(),
                "workspace_id": run.workspace_id.to_string(),
                "project_id": run.project_id.to_string(),
                "task_id": run.task_id.to_string(),
                "run_id": run.id.to_string(),
                "from_node_execution_id": execution.id.to_string(),
                "from_node_key": execution.node_key,
                "to_node_key": next_node.map(PlanNode::key),
                "from_role": execution.role_key,
                "to_role": next_role,
                "outcome": outcome,
                "payload_size": payload_size,
            }),
        )
        .with_workspace_id(run.workspace_id)
        .with_project_id(run.project_id)
        .with_task_id(run.task_id);
        let _ = publish_event(&mut tx, &ev).await?;

        tx.commit().await?;

        let out = json!({
            "node_execution_id": execution.id.to_string(),
            "next_node_key": next_node.map(PlanNode::key),
            "outcome": outcome,
            "to_role": next_role,
            "terminal": next_node.is_none(),
        });
        Ok(ToolExecResult::ok(out.to_string()))
    }
}

/// Проверяет универсальный конверт `handoff` и валидирует `details` по `output_schema`
/// (JSON Schema Draft 2020-12) со сбором всех путей ошибок `loc`.
pub fn validate_handoff_envelope(
    args: &Value,
    outcome: &str,
    output_schema: Option<&Value>,
) -> (Value, Vec<Value>) {
    let mut problems: Vec<Value> = Vec::new();

    let summary = match args.get("summary") {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.trim().to_string(),
        Some(_) => {
            problems.push(json!({
                "loc": ["summary"],
                "message": "Поле summary должно быть строкой",
            }));
            String::new()
        }
    };

    let mut artifacts: Vec<String> = Vec::new();
    match args.get("artifacts") {
        None | Some(Value::Null) => {}
        Some(Value::Array(items)) => {
            if items.iter().all(Value::is_string) {
                artifacts = items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
                    .collect();
            } else {
                problems.push(json!({
                    "loc": ["artifacts"],
                    "message": "Поле artifacts должно быть списком строк",
                }));
            }
        }
        Some(_) => {
            problems.push(json!({
                "loc": ["artifacts"],
                "message": "Поле artifacts должно быть списком строк",
            }));
        }
    }

    let git_ref: Option<String> = match args.get("git_ref") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        }
        Some(_) => {
            problems.push(json!({
                "loc": ["git_ref"],
                "message": "Поле git_ref должно быть строкой",
            }));
            None
        }
    };

    let mut details_map = Map::new();
    match args.get("payload") {
        None | Some(Value::Null) => {}
        Some(Value::Object(map)) => {
            for (k, v) in map {
                details_map.insert(k.clone(), v.clone());
            }
        }
        Some(_) => {
            problems.push(json!({
                "loc": ["payload"],
                "message": "Поле payload должно быть объектом",
            }));
        }
    }
    match args.get("details") {
        None | Some(Value::Null) => {}
        Some(Value::Object(map)) => {
            for (k, v) in map {
                details_map.insert(k.clone(), v.clone());
            }
        }
        Some(_) => {
            problems.push(json!({
                "loc": ["details"],
                "message": "Поле details должно быть объектом",
            }));
        }
    }

    let details_value = Value::Object(details_map);

    if let Some(schema) = output_schema
        && schema.as_object().is_some_and(|o| !o.is_empty())
    {
        match jsonschema::draft202012::new(schema) {
            Ok(validator) => {
                let mut schema_errors: Vec<(Vec<String>, String)> = validator
                    .iter_errors(&details_value)
                    .map(|err| {
                        let mut loc = vec!["details".to_string()];
                        let raw_path = err.instance_path.to_string();
                        for seg in raw_path.trim_start_matches('/').split('/') {
                            if !seg.is_empty() {
                                loc.push(seg.to_string());
                            }
                        }
                        (loc, err.to_string())
                    })
                    .collect();
                schema_errors.sort();
                for (loc, message) in schema_errors {
                    problems.push(json!({
                        "loc": loc,
                        "message": message,
                    }));
                }
            }
            Err(err) => {
                problems.push(json!({
                    "loc": ["details"],
                    "message": format!("Некорректная output_schema узла: {err}"),
                }));
            }
        }
    }

    let envelope = json!({
        "outcome": outcome,
        "summary": summary,
        "artifacts": artifacts,
        "git_ref": git_ref,
        "details": details_value,
    });
    (envelope, problems)
}

async fn lock_execution_context(
    conn: &mut PgConnection,
    ctx: &ToolExecContext,
) -> Result<Option<(NodeExecution, ExecutionRun, PlanDefinition)>> {
    let Some(agent_session) = get_session_by_id(conn, ctx.session_id).await? else {
        return Ok(None);
    };

    let mut execution: Option<NodeExecution> = None;
    if let Some(exec_id) = agent_session.node_execution_id {
        let sql = format!(
            "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions WHERE id = $1 FOR UPDATE"
        );
        execution = sqlx::query_as(&sql)
            .bind(exec_id)
            .fetch_optional(&mut *conn)
            .await?;
    }
    if execution.is_none() {
        let sql = format!(
            "SELECT {NODE_EXECUTION_COLUMNS} FROM node_executions \
             WHERE turn_id = $1 AND status = ANY($2) \
             LIMIT 1 \
             FOR UPDATE"
        );
        execution = sqlx::query_as(&sql)
            .bind(ctx.turn_id)
            .bind(NODE_EXEC_ACTIVE_STATUSES)
            .fetch_optional(&mut *conn)
            .await?;
    }

    let Some(exec) = execution else {
        return Ok(None);
    };
    if !exec.status.is_active() {
        return Ok(None);
    }

    let Some(run) = get_run_opt(conn, exec.run_id).await? else {
        return Ok(None);
    };
    let ver_id = exec.plan_version_id.unwrap_or(run.version_id);
    let Some(version) = get_version_opt(conn, ver_id).await? else {
        return Ok(None);
    };
    let definition: PlanDefinition = serde_json::from_value(version.definition)?;
    Ok(Some((exec, run, definition)))
}

/// Провайдер тулзов DAG-движка (`workflow_plan` и динамический `handoff`) для `berry-tools`.
#[derive(Clone)]
pub struct WorkflowToolProvider {
    pool: PgPool,
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl std::fmt::Debug for WorkflowToolProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("WorkflowToolProvider")
            .field("has_recipients", &self.recipients.is_some())
            .finish()
    }
}

impl WorkflowToolProvider {
    /// Создаёт провайдер тулзов workflow.
    pub fn new(
        pool: PgPool,
        settings: Arc<Settings>,
        recipients: Option<Arc<dyn RecipientResolver>>,
    ) -> Self {
        Self {
            pool,
            settings,
            recipients,
        }
    }
}

#[async_trait]
impl ToolProvider for WorkflowToolProvider {
    fn name(&self) -> &str {
        "workflow"
    }

    fn specs(&self) -> Vec<ToolSpec> {
        vec![workflow_plan_spec()]
    }

    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        ctx: &ToolBootstrapContext,
    ) -> Result<()> {
        builder.register(Arc::new(WorkflowPlanTool::new(
            self.pool.clone(),
            Arc::clone(&self.settings),
            self.recipients.clone(),
        )));

        if ctx.role_context.in_workflow_run {
            builder.register(Arc::new(WorkflowHandoffTool::new(
                self.pool.clone(),
                &ctx.role_context.allowed_outcomes,
                ctx.role_context.output_schema.as_ref(),
            )));
            builder.exclude(OFFICE_TOOL_REQUEST_ACCEPTANCE);
        }

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workflow_plan_and_dynamic_handoff_specs_compile_in_draft202012() {
        let plan_spec = workflow_plan_spec();
        assert_eq!(plan_spec.name, "workflow_plan");
        assert!(jsonschema::draft202012::new(&plan_spec.parameters).is_ok());

        let schema = json!({
            "type": "object",
            "required": ["tests_passed"],
            "properties": {
                "tests_passed": { "type": "boolean" },
                "notes": { "type": "string" }
            },
            "additionalProperties": false
        });
        let handoff_spec = build_workflow_handoff_spec(
            &["success".to_string(), "rework".to_string()],
            Some(&schema),
        );
        assert_eq!(handoff_spec.name, "handoff");
        assert_eq!(
            handoff_spec.parameters["properties"]["outcome"]["enum"],
            json!(["success", "rework"])
        );
        assert_eq!(
            handoff_spec.parameters["required"],
            json!(["outcome", "details"])
        );
        assert!(jsonschema::draft202012::new(&handoff_spec.parameters).is_ok());
    }

    #[test]
    fn handoff_envelope_validates_output_schema_with_precise_locs() {
        let schema = json!({
            "type": "object",
            "required": ["score", "summary_note"],
            "properties": {
                "score": { "type": "integer", "minimum": 1, "maximum": 5 },
                "summary_note": { "type": "string", "minLength": 1 }
            },
            "additionalProperties": false
        });

        let ok_args = json!({
            "outcome": "success",
            "summary": "Готово",
            "artifacts": ["art-1"],
            "git_ref": "abc1234",
            "details": { "score": 5, "summary_note": "ok" }
        });
        let (env, problems) = validate_handoff_envelope(&ok_args, "success", Some(&schema));
        assert!(problems.is_empty(), "unexpected: {problems:?}");
        assert_eq!(env["details"]["score"], json!(5));

        let bad_args = json!({
            "outcome": "success",
            "details": { "score": 99 }
        });
        let (_env, bad_problems) = validate_handoff_envelope(&bad_args, "success", Some(&schema));
        assert!(bad_problems.len() >= 2, "problems={bad_problems:?}");
        assert!(
            bad_problems
                .iter()
                .any(|p| p["loc"] == json!(["details", "score"])),
            "missing details.score loc in {bad_problems:?}"
        );
    }
}
