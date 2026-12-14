//! Все 6 тулзов Engineering Ops / COO (`imp_create` + 5 read-only диагностических тулзов)
//! и провайдер `CooToolProvider`, реализующий `berry_tools::ToolProvider`.
//!
//! Все диагностические тулзы строго read-only и редактируют секреты (`redact_str` / `redact_value`)
//! перед возвратом модели.

use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{ToolKind, ToolMode, ToolSpec};
use berry_core::{AppError, Result, Settings, redact_str, redact_value};
use berry_office::{
    AgentProfile, RecipientResolver, TOOL_COO_LIST_IMPROVEMENTS, TOOL_COO_LIST_INCIDENT_SAMPLES,
    TOOL_COO_QUERY_METRICS, TOOL_COO_READ_PROFILE_CONFIG, TOOL_COO_READ_WORKFLOW_PLAN,
    TOOL_IMP_CREATE,
};
use berry_tools::{
    ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolHandler, ToolProvider,
    ToolRegistryBuilder,
};
use berry_workflow::{PlaybookTemplate, WorkflowVersion};
use chrono::Utc;
use serde_json::{Value, json};
use sqlx::{PgPool, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    CooError, IMP_CATEGORIES, IMP_STATUSES, METRIC_KEYS, OBS_KIND_NODE, OBS_KIND_RUN, coo_code_of,
};
use crate::improvements::{CreateImprovementInput, create_improvement};
use crate::metrics::{MAX_WINDOW_DAYS, MetricsQueryFilter, read_series, rolling_window};
use crate::models::{COO_OBSERVATION_COLUMNS, CooObservation, IMPROVEMENT_COLUMNS, Improvement};

/// Код ошибки слоя тулзов при непредвиденном сбое.
pub const ERROR_TOOL_FAILED: &str = "tool_failed";

/// Имена 5 read-only диагностических тулзов Engineering Ops.
pub const DIAGNOSTIC_TOOL_NAMES: &[&str] = &[
    TOOL_COO_QUERY_METRICS,
    TOOL_COO_LIST_INCIDENT_SAMPLES,
    TOOL_COO_LIST_IMPROVEMENTS,
    TOOL_COO_READ_PROFILE_CONFIG,
    TOOL_COO_READ_WORKFLOW_PLAN,
];

// --- Спецификации 6 тулзов COO ---

/// Спецификация тулза `imp_create`.
pub fn imp_create_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_IMP_CREATE.to_string(),
        description: "Создать доказательное предложение улучшения по находкам текущего анализа."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Название предложения: тема, по которой оно открыто."
                },
                "summary": {
                    "type": "string",
                    "description": "Сводка предложения: что предлагается изменить."
                },
                "problem": {
                    "type": "string",
                    "description": "Описание проблемы: в чём она и почему важна."
                },
                "finding_ids": {
                    "type": "array",
                    "items": { "type": "string" },
                    "description": "Идентификаторы находок анализа; доказательства собирает система."
                },
                "analysis_id": {
                    "type": "string",
                    "description": "Идентификатор текущего анализа, которому принадлежат находки."
                },
                "category": {
                    "type": "string",
                    "enum": IMP_CATEGORIES,
                    "description": "Категория улучшения (prompt, playbook, model, environment, policy, process)."
                },
                "proposed_change": {
                    "type": "string",
                    "description": "Конкретное предлагаемое изменение промпта, плейбука, модели или среды."
                },
                "dedup_key": {
                    "type": "string",
                    "description": "Стабильный ключ дедупликации для предотвращения повтора отклонённых идей."
                }
            },
            "required": ["title", "summary", "problem", "finding_ids"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация read-only тулза `coo_query_metrics`.
pub fn coo_query_metrics_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_COO_QUERY_METRICS.to_string(),
        description:
            "Прочитать точные метрики проекта (p50/p90, rework, отказы, стоимость) за окно."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "days": { "type": "integer", "minimum": 1, "maximum": 90 },
                "metric_key": { "type": "string", "enum": METRIC_KEYS },
                "role_key": { "type": "string", "maxLength": 64 },
                "node_key": { "type": "string", "maxLength": 128 },
                "model_id": { "type": "string", "maxLength": 128 },
                "error_code": { "type": "string", "maxLength": 64 }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: true,
    }
}

/// Спецификация read-only тулза `coo_list_incident_samples`.
pub fn coo_list_incident_samples_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_COO_LIST_INCIDENT_SAMPLES.to_string(),
        description:
            "Получить выборку инцидентов (отказов, rework или дорогих прогонов) без секретов."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "days": { "type": "integer", "minimum": 1, "maximum": 90 },
                "error_code": { "type": "string", "maxLength": 64 },
                "role_key": { "type": "string", "maxLength": 64 },
                "limit": { "type": "integer", "minimum": 1, "maximum": 50 }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: true,
    }
}

/// Спецификация read-only тулза `coo_list_improvements`.
pub fn coo_list_improvements_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_COO_LIST_IMPROVEMENTS.to_string(),
        description:
            "Просмотреть открытые, отклонённые (с комментариями) и проверенные IMP проекта."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "status": { "type": "string", "enum": IMP_STATUSES },
                "limit": { "type": "integer", "minimum": 1, "maximum": 50 }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: true,
    }
}

/// Спецификация read-only тулза `coo_read_profile_config`.
pub fn coo_read_profile_config_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_COO_READ_PROFILE_CONFIG.to_string(),
        description:
            "Прочитать конфигурации профилей агентов проекта/workspace (с редакцией секретов)."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "profile_key": { "type": "string", "maxLength": 64 }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: true,
    }
}

/// Спецификация read-only тулза `coo_read_workflow_plan`.
pub fn coo_read_workflow_plan_spec() -> ToolSpec {
    ToolSpec {
        name: TOOL_COO_READ_WORKFLOW_PLAN.to_string(),
        description:
            "Прочитать шаблоны плейбуков и недавние версии DAG-планов проекта (с редакцией)."
                .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "limit": { "type": "integer", "minimum": 1, "maximum": 20 }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: true,
    }
}

/// Список спецификаций 5 диагностических read-only тулзов COO.
pub fn diagnostic_tool_specs() -> Vec<ToolSpec> {
    vec![
        coo_query_metrics_spec(),
        coo_list_incident_samples_spec(),
        coo_list_improvements_spec(),
        coo_read_profile_config_spec(),
        coo_read_workflow_plan_spec(),
    ]
}

/// Полный список спецификаций всех 6 тулзов Engineering Ops / COO.
pub fn coo_tool_specs() -> Vec<ToolSpec> {
    let mut specs = Vec::with_capacity(6);
    specs.push(imp_create_spec());
    specs.extend(diagnostic_tool_specs());
    specs
}

// --- Общие хелперы обработчиков тулзов ---

fn tool_ok(payload: Value) -> ToolExecResult {
    let text = serde_json::to_string(&payload).unwrap_or_else(|_| "{}".to_string());
    ToolExecResult::ok(text)
}

fn tool_err(err: &AppError) -> ToolExecResult {
    let code = coo_code_of(err).unwrap_or(ERROR_TOOL_FAILED);
    let msg = if err.message.is_empty() {
        "Ошибка вызова тулза COO"
    } else {
        err.message.as_str()
    };
    ToolExecResult::error(code, msg)
}

fn opt_trimmed_str(args: &Value, key: &str) -> Option<String> {
    args.get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

fn opt_i64_clamped(args: &Value, key: &str, default: i64, min: i64, max: i64) -> i64 {
    args.get(key)
        .and_then(Value::as_i64)
        .unwrap_or(default)
        .clamp(min, max)
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    text.chars().take(max_chars).collect()
}

// --- Обработчик `imp_create` ---

/// Тулз создания доказательного предложения улучшения `imp_create`.
#[derive(Clone)]
pub struct ImpCreateTool {
    pool: PgPool,
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl ImpCreateTool {
    /// Создаёт обработчик `imp_create`.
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
impl ToolHandler for ImpCreateTool {
    fn spec(&self) -> ToolSpec {
        imp_create_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let title = opt_trimmed_str(&args, "title").unwrap_or_default();
        let summary = opt_trimmed_str(&args, "summary").unwrap_or_default();
        let problem = opt_trimmed_str(&args, "problem").unwrap_or_default();

        let finding_ids: Vec<String> = match args.get("finding_ids").and_then(Value::as_array) {
            Some(arr) => {
                let mut out = Vec::with_capacity(arr.len());
                for item in arr {
                    let Some(s) = item.as_str() else {
                        let err: AppError = CooError::InvalidArguments(
                            "finding_ids должен быть списком идентификаторов находок".to_string(),
                        )
                        .into();
                        return Ok(tool_err(&err));
                    };
                    out.push(s.to_string());
                }
                out
            }
            None => {
                let err: AppError = CooError::InvalidArguments(
                    "finding_ids должен быть списком идентификаторов находок".to_string(),
                )
                .into();
                return Ok(tool_err(&err));
            }
        };

        if title.is_empty() || summary.is_empty() || problem.is_empty() {
            let err: AppError = CooError::InvalidArguments(
                "Название, сводка и описание проблемы обязательны".to_string(),
            )
            .into();
            return Ok(tool_err(&err));
        }

        let analysis_id = match opt_trimmed_str(&args, "analysis_id") {
            Some(raw) => match Uuid::parse_str(&raw) {
                Ok(parsed) => Some(parsed),
                Err(_) => {
                    let err: AppError = CooError::InvalidArguments(
                        "Некорректный идентификатор analysis_id".to_string(),
                    )
                    .into();
                    return Ok(tool_err(&err));
                }
            },
            None => None,
        };

        let category = opt_trimmed_str(&args, "category");
        let proposed_change = opt_trimmed_str(&args, "proposed_change");
        let dedup_key = opt_trimmed_str(&args, "dedup_key");

        let mut tx = self.pool.begin().await?;
        let created = create_improvement(
            &mut tx,
            &self.settings,
            self.recipients.as_deref(),
            CreateImprovementInput {
                workspace_id: ctx.workspace_id,
                project_id: ctx.project_id,
                title,
                summary,
                problem,
                finding_ids,
                analysis_id,
                category,
                proposed_change,
                dedup_key,
                task_id: None,
                created_by_session_id: Some(ctx.session_id),
                created_by_user_id: None,
                evidence: None,
                now: None,
            },
        )
        .await;

        match created {
            Ok(imp) => {
                tx.commit().await?;
                Ok(tool_ok(json!({
                    "imp_id": imp.id.to_string(),
                    "status": imp.status.as_str(),
                    "severity": imp.severity.as_str(),
                    "category": imp.category,
                    "findings_count": imp.finding_ids.len(),
                })))
            }
            Err(err) => {
                let _ = tx.rollback().await;
                if coo_code_of(&err).is_some() {
                    Ok(tool_err(&err))
                } else {
                    Err(err)
                }
            }
        }
    }
}

// --- 5 read-only диагностических тулзов ---

/// Read-only тулз `coo_query_metrics`: точные метрики проекта за скользящее окно.
#[derive(Clone)]
pub struct CooQueryMetricsTool {
    pool: PgPool,
}

impl CooQueryMetricsTool {
    /// Создаёт обработчик `coo_query_metrics`.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl ToolHandler for CooQueryMetricsTool {
    fn spec(&self) -> ToolSpec {
        coo_query_metrics_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let days = opt_i64_clamped(&args, "days", 7, 1, MAX_WINDOW_DAYS);
        let filter = MetricsQueryFilter {
            metric_key: opt_trimmed_str(&args, "metric_key"),
            dimension: None,
            role_key: opt_trimmed_str(&args, "role_key"),
            node_key: opt_trimmed_str(&args, "node_key"),
            model_id: opt_trimmed_str(&args, "model_id"),
            error_code: opt_trimmed_str(&args, "error_code"),
        };
        let now = Utc::now();
        let (window_start, window_end) = rolling_window(days, Some(now));

        let mut conn = self.pool.acquire().await?;
        let series = match read_series(
            &mut conn,
            ctx.workspace_id,
            ctx.project_id,
            window_start,
            window_end,
            &filter,
            Some(now),
        )
        .await
        {
            Ok(s) => s,
            Err(err) => return Ok(tool_err(&err)),
        };

        let items: Vec<Value> = series
            .into_iter()
            .map(|item| {
                json!({
                    "metric_key": item.metric_key,
                    "dimension": item.dimension,
                    "count": item.count,
                    "sum_value": item.sum_value,
                    "mean": item.mean,
                    "p50": item.p50,
                    "p90": item.p90,
                })
            })
            .collect();

        Ok(tool_ok(json!({
            "window_start": window_start.to_rfc3339(),
            "window_end": window_end.to_rfc3339(),
            "series": items,
        })))
    }
}

/// Read-only тулз `coo_list_incident_samples`: выборка отказов, rework и дорогих прогонов.
#[derive(Clone)]
pub struct CooListIncidentSamplesTool {
    pool: PgPool,
}

impl CooListIncidentSamplesTool {
    /// Создаёт обработчик `coo_list_incident_samples`.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl ToolHandler for CooListIncidentSamplesTool {
    fn spec(&self) -> ToolSpec {
        coo_list_incident_samples_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let days = opt_i64_clamped(&args, "days", 7, 1, MAX_WINDOW_DAYS);
        let limit = opt_i64_clamped(&args, "limit", 20, 1, 50);
        let error_code = opt_trimmed_str(&args, "error_code");
        let role_key = opt_trimmed_str(&args, "role_key");
        let (window_start, _) = rolling_window(days, Some(Utc::now()));

        let kinds = vec![OBS_KIND_NODE.to_string(), OBS_KIND_RUN.to_string()];
        let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(format!(
            "SELECT {COO_OBSERVATION_COLUMNS} FROM coo_observations WHERE workspace_id = "
        ));
        qb.push_bind(ctx.workspace_id);
        qb.push(" AND project_id = ");
        qb.push_bind(ctx.project_id);
        qb.push(" AND kind = ANY(");
        qb.push_bind(kinds);
        qb.push(") AND occurred_at >= ");
        qb.push_bind(window_start);

        if let Some(ref ec) = error_code {
            qb.push(" AND error_code = ");
            qb.push_bind(ec.as_str());
        } else {
            qb.push(
                " AND (error_code IS NOT NULL OR outcome IN ('rework', 'human_reject', 'failed'))",
            );
        }
        if let Some(ref rk) = role_key {
            qb.push(" AND role_key = ");
            qb.push_bind(rk.as_str());
        }
        qb.push(" ORDER BY occurred_at DESC LIMIT ");
        qb.push_bind(limit);

        let mut conn = self.pool.acquire().await?;
        let rows: Vec<CooObservation> = qb.build_query_as().fetch_all(&mut *conn).await?;

        let samples: Vec<Value> = rows
            .into_iter()
            .map(|row| {
                json!({
                    "occurred_at": row.occurred_at.to_rfc3339(),
                    "kind": row.kind.as_str(),
                    "task_id": row.task_id.map(|id| id.to_string()),
                    "run_id": row.run_id.map(|id| id.to_string()),
                    "role_key": row.role_key,
                    "node_key": row.node_key,
                    "node_type": row.node_type,
                    "model_id": row.model_id,
                    "outcome": row.outcome,
                    "error_code": row.error_code,
                    "active_duration_ms": row.active_duration_ms,
                    "cost_usd": row.cost_usd,
                })
            })
            .collect();

        Ok(tool_ok(json!({ "samples": samples })))
    }
}

/// Read-only тулз `coo_list_improvements`: история предложений улучшения с редакцией секретов.
#[derive(Clone)]
pub struct CooListImprovementsTool {
    pool: PgPool,
}

impl CooListImprovementsTool {
    /// Создаёт обработчик `coo_list_improvements`.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl ToolHandler for CooListImprovementsTool {
    fn spec(&self) -> ToolSpec {
        coo_list_improvements_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let status = opt_trimmed_str(&args, "status");
        if let Some(ref st) = status
            && !IMP_STATUSES.contains(&st.as_str())
        {
            let err: AppError = CooError::InvalidArguments(format!(
                "status должен быть одним из: {}",
                IMP_STATUSES.join(", ")
            ))
            .into();
            return Ok(tool_err(&err));
        }
        let limit = opt_i64_clamped(&args, "limit", 20, 1, 50);

        let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(format!(
            "SELECT {IMPROVEMENT_COLUMNS} FROM improvements WHERE workspace_id = "
        ));
        qb.push_bind(ctx.workspace_id);
        qb.push(" AND project_id = ");
        qb.push_bind(ctx.project_id);
        if let Some(ref st) = status {
            qb.push(" AND status = ");
            qb.push_bind(st.as_str());
        }
        qb.push(" ORDER BY created_at DESC LIMIT ");
        qb.push_bind(limit);

        let mut conn = self.pool.acquire().await?;
        let rows: Vec<Improvement> = qb.build_query_as().fetch_all(&mut *conn).await?;

        let items: Vec<Value> = rows
            .into_iter()
            .map(|item| {
                json!({
                    "id": item.id.to_string(),
                    "status": item.status.as_str(),
                    "severity": item.severity.as_str(),
                    "category": item.category,
                    "dedup_key": item.dedup_key,
                    "title": redact_str(&item.title),
                    "summary": redact_str(&item.summary),
                    "decision_comment": item.decision_comment.as_deref().map(redact_str),
                    "cooldown_until": item.cooldown_until.map(|t| t.to_rfc3339()),
                    "impact_status": item.impact_status,
                    "created_at": item.created_at.to_rfc3339(),
                })
            })
            .collect();

        Ok(tool_ok(json!({ "improvements": items })))
    }
}

/// Read-only тулз `coo_read_profile_config`: профили агентов проекта/workspace с редакцией секретов.
#[derive(Clone)]
pub struct CooReadProfileConfigTool {
    pool: PgPool,
}

impl CooReadProfileConfigTool {
    /// Создаёт обработчик `coo_read_profile_config`.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl ToolHandler for CooReadProfileConfigTool {
    fn spec(&self) -> ToolSpec {
        coo_read_profile_config_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let profile_key = opt_trimmed_str(&args, "profile_key");
        let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
            "SELECT id, workspace_id, project_id, role_key, name, purpose, instructions, \
                    tool_groups, tool_names, allow_mcp, can_request_acceptance, skill_ids, \
                    environment_profile, is_builtin, enabled, created_at, updated_at \
             FROM agent_profiles \
             WHERE workspace_id = ",
        );
        qb.push_bind(ctx.workspace_id);
        qb.push(" AND (project_id = ");
        qb.push_bind(ctx.project_id);
        qb.push(" OR project_id IS NULL)");
        if let Some(ref pk) = profile_key {
            qb.push(" AND role_key = ");
            qb.push_bind(pk.as_str());
        }
        qb.push(" ORDER BY role_key ASC");

        let mut conn = self.pool.acquire().await?;
        let rows: Vec<AgentProfile> = qb.build_query_as().fetch_all(&mut *conn).await?;

        let profiles: Vec<Value> = rows
            .into_iter()
            .map(|row| {
                json!({
                    "role_key": row.role_key,
                    "name": redact_str(&row.name),
                    "purpose": truncate_chars(&redact_str(&row.purpose), 300),
                    "project_scoped": row.project_id.is_some(),
                    "tool_groups": row.tool_groups,
                    "allow_mcp": row.allow_mcp,
                    "instructions_preview": truncate_chars(&redact_str(&row.instructions), 500),
                })
            })
            .collect();

        Ok(tool_ok(json!({ "profiles": profiles })))
    }
}

/// Read-only тулз `coo_read_workflow_plan`: шаблоны плейбуков и недавние версии планов с редакцией.
#[derive(Clone)]
pub struct CooReadWorkflowPlanTool {
    pool: PgPool,
}

impl CooReadWorkflowPlanTool {
    /// Создаёт обработчик `coo_read_workflow_plan`.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl ToolHandler for CooReadWorkflowPlanTool {
    fn spec(&self) -> ToolSpec {
        coo_read_workflow_plan_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let limit = opt_i64_clamped(&args, "limit", 10, 1, 20);
        let mut conn = self.pool.acquire().await?;

        let playbooks: Vec<PlaybookTemplate> = sqlx::query_as(
            "SELECT id, workspace_id, project_id, slug, name, description, definition, \
                    is_builtin, enabled, created_at, updated_at \
             FROM playbook_templates \
             WHERE workspace_id = $1 AND (project_id = $2 OR project_id IS NULL) \
             ORDER BY slug ASC \
             LIMIT $3",
        )
        .bind(ctx.workspace_id)
        .bind(ctx.project_id)
        .bind(limit)
        .fetch_all(&mut *conn)
        .await?;

        let versions: Vec<WorkflowVersion> = sqlx::query_as(
            "SELECT v.id, v.plan_id, v.version, v.status, v.definition, \
                    v.created_by_step_id, v.created_by_execution_id, v.created_by_user_id, \
                    v.approval_id, v.decided_by, v.created_at, v.decided_at \
             FROM workflow_versions v \
             JOIN workflow_plans p ON p.id = v.plan_id \
             WHERE p.workspace_id = $1 AND p.project_id = $2 \
             ORDER BY v.created_at DESC \
             LIMIT $3",
        )
        .bind(ctx.workspace_id)
        .bind(ctx.project_id)
        .bind(limit)
        .fetch_all(&mut *conn)
        .await?;

        let pb_json: Vec<Value> = playbooks
            .into_iter()
            .map(|pb| {
                json!({
                    "slug": pb.slug,
                    "name": redact_str(&pb.name),
                    "definition": redact_value(&pb.definition),
                })
            })
            .collect();

        let ver_json: Vec<Value> = versions
            .into_iter()
            .map(|v| {
                json!({
                    "version_id": v.id.to_string(),
                    "version": v.version,
                    "status": v.status.as_str(),
                    "definition": redact_value(&v.definition),
                })
            })
            .collect();

        Ok(tool_ok(json!({
            "playbooks": pb_json,
            "recent_versions": ver_json,
        })))
    }
}

// --- Провайдер `CooToolProvider` (`berry_tools::ToolProvider`) ---

/// Провайдер 6 тулзов Engineering Ops / COO для `berry_tools::ToolRegistryBuilder`.
#[derive(Clone)]
pub struct CooToolProvider {
    pool: PgPool,
    settings: Arc<Settings>,
    recipients: Option<Arc<dyn RecipientResolver>>,
}

impl std::fmt::Debug for CooToolProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CooToolProvider")
            .field("has_recipients", &self.recipients.is_some())
            .finish()
    }
}

impl CooToolProvider {
    /// Создаёт провайдер тулзов COO с пулом БД, конфигурацией и опциональным резолвером уведомлений.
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
impl ToolProvider for CooToolProvider {
    fn name(&self) -> &str {
        "coo"
    }

    fn specs(&self) -> Vec<ToolSpec> {
        coo_tool_specs()
    }

    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        _ctx: &ToolBootstrapContext,
    ) -> Result<()> {
        builder.register(Arc::new(ImpCreateTool::new(
            self.pool.clone(),
            Arc::clone(&self.settings),
            self.recipients.clone(),
        )));
        builder.register(Arc::new(CooQueryMetricsTool::new(self.pool.clone())));
        builder.register(Arc::new(CooListIncidentSamplesTool::new(self.pool.clone())));
        builder.register(Arc::new(CooListImprovementsTool::new(self.pool.clone())));
        builder.register(Arc::new(CooReadProfileConfigTool::new(self.pool.clone())));
        builder.register(Arc::new(CooReadWorkflowPlanTool::new(self.pool.clone())));
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use berry_agent::RoleContext;
    use berry_office::{OPS_TOOLS, ROLE_COO, ROLE_OPS, get_builtin_role};
    use sqlx::postgres::PgPoolOptions;

    #[test]
    fn coo_tool_specs_compile_in_draft202012_and_align_with_ops_role() {
        let specs = coo_tool_specs();
        assert_eq!(specs.len(), 6);

        let names: Vec<&str> = specs.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "imp_create",
                "coo_query_metrics",
                "coo_list_incident_samples",
                "coo_list_improvements",
                "coo_read_profile_config",
                "coo_read_workflow_plan",
            ]
        );

        let ops_role = get_builtin_role(ROLE_OPS).expect("ops role").tool_names();
        let coo_role = get_builtin_role(ROLE_COO).expect("coo role").tool_names();

        for spec in &specs {
            assert_eq!(spec.kind, ToolKind::Builtin);
            assert_eq!(spec.default_mode, ToolMode::Allowed);
            assert!(!spec.requires_sandbox);
            assert!(
                jsonschema::draft202012::new(&spec.parameters).is_ok(),
                "invalid JSON schema for {}",
                spec.name
            );
            assert!(OPS_TOOLS.contains(&spec.name.as_str()));
            assert!(ops_role.contains(&spec.name));
            assert!(coo_role.contains(&spec.name));
            if DIAGNOSTIC_TOOL_NAMES.contains(&spec.name.as_str()) {
                assert!(spec.read_only, "{} must be read_only", spec.name);
            } else {
                assert!(!spec.read_only, "imp_create must not be read_only");
            }
        }
    }

    #[tokio::test]
    async fn coo_tool_provider_registers_all_six_tools() {
        let pool = PgPoolOptions::new()
            .connect_lazy("postgresql://berry:berry@localhost:5433/berry")
            .expect("lazy pool");
        let provider = CooToolProvider::new(pool, Arc::new(Settings::default()), None);
        assert_eq!(provider.name(), "coo");
        assert_eq!(provider.specs().len(), 6);

        let mut builder = ToolRegistryBuilder::new();
        let ctx = ToolBootstrapContext {
            workspace_id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            turn_id: Uuid::new_v4(),
            role_context: RoleContext::default(),
            task_id: None,
            step_id: None,
            is_subagent: false,
        };
        provider.register_tools(&mut builder, &ctx).await.unwrap();
        assert_eq!(builder.specs().len(), 6);
        assert_eq!(builder.handlers().len(), 6);
        assert!(builder.excluded().is_empty());
    }
}
