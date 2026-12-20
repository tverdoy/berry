//! Все 8 офисных тулзов (`task_create`, `task_comment`, `handoff`, `ask_human`,
//! `request_acceptance`, `artifact_create`, `artifact_list`, `open_surface`) и провайдер
//! `OfficeToolProvider` (`berry_tools::ToolProvider`).

use std::str::FromStr;
use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{
    AgentSession, STREAM_SURFACE_OPEN, ToolKind, ToolMode, ToolSpec, append_stream_event,
    get_session_by_id, surface_open_data,
};
use berry_core::{AppError, Result};
use berry_tools::{
    ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolHandler, ToolProvider,
    ToolRegistryBuilder,
};
use serde_json::{Map, Value, json};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::artifacts::{
    CreateArtifactInput, artifact_content_length, create_artifact, list_task_artifacts,
};
use crate::contracts::{
    ARTIFACT_KINDS, ArtifactKind, ERROR_INVALID_ARGUMENTS, ERROR_INVALID_SURFACE, ERROR_TASK_BUSY,
    StartTaskExecutionInput, SurfaceAuthorizer, TaskExecutionStarter,
};
use crate::models::Task;
use crate::roles::{
    OFFICE_TOOL_ARTIFACT_CREATE, OFFICE_TOOL_ARTIFACT_LIST, OFFICE_TOOL_ASK_HUMAN,
    OFFICE_TOOL_HANDOFF, OFFICE_TOOL_OPEN_SURFACE, OFFICE_TOOL_REQUEST_ACCEPTANCE,
    OFFICE_TOOL_TASK_COMMENT, OFFICE_TOOL_TASK_CREATE, ROLE_COORDINATOR,
};
use crate::surfaces::{SETTINGS_SECTIONS, validate_surface_open};
use crate::tasks::{CreateTaskInput, add_task_comment, create_task, get_task};

// --- Спецификации 8 офисных тулзов (1:1 с `app/office/tools/specs.py`) ---

/// Спецификация тулза `task_create`.
pub fn task_create_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_TASK_CREATE.to_string(),
        description: "Создать задачу проекта (опционально сразу запустить плейбук).".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Название задачи; не может быть пустым."
                },
                "description": {
                    "type": "string",
                    "description": "Описание задачи: что нужно сделать."
                },
                "playbook_slug": {
                    "type": "string",
                    "description": "Необязательный slug плейбука (например, `quick_fix`, `feature_delivery`, `parallel_fullstack`, `code_review`) для немедленного запуска DAG-прогона."
                }
            },
            "required": ["title"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `task_comment`.
pub fn task_comment_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_TASK_COMMENT.to_string(),
        description: "Добавить комментарий к задаче.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Идентификатор задачи; в ходе шага берётся из шага, вне шага аргумент обязателен."
                },
                "content": {
                    "type": "string",
                    "description": "Текст комментария."
                }
            },
            "required": ["content"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `handoff`.
pub fn handoff_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_HANDOFF.to_string(),
        description: "Передать результат работы дальше по графу прогона или запустить задачу по плейбуку/профилю из основной сессии.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": ["success", "rework", "failure"],
                    "description": "Исход работы узла: в прогоне выбирается из исходящих рёбер узла."
                },
                "summary": {
                    "type": "string",
                    "description": "Краткое описание выполненной работы и передачи."
                },
                "artifacts": {
                    "type": "array",
                    "items": { "type": "string" },
                    "description": "Идентификаторы созданных или обновлённых артефактов задачи."
                },
                "git_ref": {
                    "type": "string",
                    "description": "Имя ветки или SHA коммита с внесёнными изменениями."
                },
                "details": {
                    "type": "object",
                    "description": "Структурированные детали результата (проверяются по output_schema узла)."
                },
                "to_role": {
                    "type": "string",
                    "description": "Необязательный ключ профиля-получателя (вне прогона — для запуска одноузлового прогона из Coordinator; в прогоне не требуется)."
                },
                "playbook_slug": {
                    "type": "string",
                    "description": "Необязательный slug плейбука для запуска задачи вне прогона."
                },
                "payload": {
                    "type": "object",
                    "description": "Совместимое поле данных передачи (дополняет `details`)."
                },
                "task_id": {
                    "type": "string",
                    "description": "Идентификатор задачи; в ходе узла берётся автоматически, в основной сессии проекта обязателен."
                }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `ask_human`.
pub fn ask_human_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_ASK_HUMAN.to_string(),
        description: "Задать вопрос человеку и дождаться ответа.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "Текст вопроса; не может быть пустым."
                },
                "context": {
                    "type": "string",
                    "description": "Контекст вопроса: что сделано и что нужно решить."
                }
            },
            "required": ["question"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `request_acceptance`.
pub fn request_acceptance_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_REQUEST_ACCEPTANCE.to_string(),
        description: "Запросить у человека приёмку результата задачи.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Описание результата, который предлагается принять."
                }
            },
            "required": ["summary"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `artifact_create`.
pub fn artifact_create_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_ARTIFACT_CREATE.to_string(),
        description: "Создать артефакт задачи: спецификацию, отчёт, diff или ссылку.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ARTIFACT_KINDS,
                    "description": "Вид артефакта."
                },
                "title": {
                    "type": "string",
                    "description": "Название артефакта."
                },
                "content": {
                    "type": "string",
                    "description": "Содержимое артефакта."
                },
                "url": {
                    "type": "string",
                    "description": "Адрес артефакта."
                },
                "metadata": {
                    "type": "object",
                    "description": "Метаданные артефакта."
                },
                "task_id": {
                    "type": "string",
                    "description": "Идентификатор задачи; в ходе шага берётся из шага, вне шага аргумент обязателен."
                }
            },
            "required": ["kind", "title"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Спецификация тулза `artifact_list`.
pub fn artifact_list_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_ARTIFACT_LIST.to_string(),
        description: "Перечислить артефакты задачи.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Идентификатор задачи; в ходе шага берётся из шага, вне шага аргумент обязателен."
                }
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

/// Спецификация тулза `open_surface`.
pub fn open_surface_spec() -> ToolSpec {
    ToolSpec {
        name: OFFICE_TOOL_OPEN_SURFACE.to_string(),
        description: "Открыть поверхность проекта в правой панели.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "surface": {
                    "type": "string",
                    "description": "Вид поверхности: `board`, `task`, `workflow`, `artifact`, `questions`, `approvals`, `settings`, `coo`, `improvements` или `improvement`."
                },
                "params": {
                    "type": "object",
                    "description": "Параметры поверхности.",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "Идентификатор задачи для поверхностей `task`, `workflow` и `artifact`."
                        },
                        "artifact_id": {
                            "type": "string",
                            "description": "Идентификатор артефакта для поверхности `artifact`."
                        },
                        "imp_id": {
                            "type": "string",
                            "description": "Идентификатор предложения улучшения для поверхности `improvement`."
                        },
                        "section": {
                            "type": "string",
                            "enum": SETTINGS_SECTIONS,
                            "description": "Необязательный раздел поверхности `settings`."
                        }
                    },
                    "additionalProperties": false
                }
            },
            "required": ["surface"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Полный список спецификаций всех 8 офисных тулзов.
pub fn office_tool_specs() -> Vec<ToolSpec> {
    vec![
        task_create_spec(),
        task_comment_spec(),
        handoff_spec(),
        ask_human_spec(),
        request_acceptance_spec(),
        artifact_create_spec(),
        artifact_list_spec(),
        open_surface_spec(),
    ]
}

// --- Провайдер тулзов `OfficeToolProvider` (`berry_tools::ToolProvider`) ---

/// Провайдер 8 оркестрационных тулзов офиса для `ToolExecutorImpl`.
#[derive(Clone)]
pub struct OfficeToolProvider {
    pool: PgPool,
    execution_starter: Option<Arc<dyn TaskExecutionStarter>>,
    surface_authorizer: Option<Arc<dyn SurfaceAuthorizer>>,
}

impl std::fmt::Debug for OfficeToolProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("OfficeToolProvider")
            .field("has_execution_starter", &self.execution_starter.is_some())
            .field("has_surface_authorizer", &self.surface_authorizer.is_some())
            .finish()
    }
}

impl OfficeToolProvider {
    /// Создаёт провайдер офисных тулзов с пулом БД и опциональными DI-хуками.
    pub fn new(
        pool: PgPool,
        execution_starter: Option<Arc<dyn TaskExecutionStarter>>,
        surface_authorizer: Option<Arc<dyn SurfaceAuthorizer>>,
    ) -> Self {
        Self {
            pool,
            execution_starter,
            surface_authorizer,
        }
    }
}

#[async_trait]
impl ToolProvider for OfficeToolProvider {
    fn name(&self) -> &str {
        "office"
    }

    fn specs(&self) -> Vec<ToolSpec> {
        office_tool_specs()
    }

    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        ctx: &ToolBootstrapContext,
    ) -> Result<()> {
        builder.register(Arc::new(TaskCreateTool {
            pool: self.pool.clone(),
            execution_starter: self.execution_starter.clone(),
        }));
        builder.register(Arc::new(TaskCommentTool {
            pool: self.pool.clone(),
        }));
        builder.register(Arc::new(HandoffTool {
            pool: self.pool.clone(),
            execution_starter: self.execution_starter.clone(),
        }));
        builder.register(Arc::new(AskHumanTool {
            pool: self.pool.clone(),
        }));
        builder.register(Arc::new(RequestAcceptanceTool {
            pool: self.pool.clone(),
        }));
        builder.register(Arc::new(ArtifactCreateTool {
            pool: self.pool.clone(),
        }));
        builder.register(Arc::new(ArtifactListTool {
            pool: self.pool.clone(),
        }));
        builder.register(Arc::new(OpenSurfaceTool {
            pool: self.pool.clone(),
            surface_authorizer: self.surface_authorizer.clone(),
        }));

        // Внутри DAG-прогона приёмка оформляется безмодельным узлом `human_approval`,
        // поэтому тулз `request_acceptance` исключается из реестра хода.
        if ctx.role_context.in_workflow_run {
            builder.exclude(OFFICE_TOOL_REQUEST_ACCEPTANCE);
        }

        Ok(())
    }
}

// --- Общие хелперы обработчиков офисных тулзов ---

struct StepContext {
    agent_session: AgentSession,
    role_key: String,
    task: Option<Task>,
}

impl StepContext {
    fn in_step(&self) -> bool {
        self.agent_session.node_execution_id.is_some() || self.agent_session.step_id.is_some()
    }
}

async fn load_step_context(conn: &mut PgConnection, ctx: &ToolExecContext) -> Result<StepContext> {
    let agent_session = get_session_by_id(conn, ctx.session_id)
        .await?
        .ok_or_else(|| {
            AppError::validation_code(ERROR_INVALID_ARGUMENTS, "Сессия хода не найдена")
        })?;
    let task = match agent_session.task_id {
        Some(tid) => get_task(conn, ctx.workspace_id, tid).await.ok(),
        None => None,
    };
    let role_key = agent_session
        .role_key
        .clone()
        .unwrap_or_else(|| ROLE_COORDINATOR.to_string());
    Ok(StepContext {
        agent_session,
        role_key,
        task,
    })
}

fn parse_uuid_arg(raw: &Value, field: &str, err_code: &str) -> Result<Uuid> {
    let Some(s) = raw.as_str().map(str::trim).filter(|s| !s.is_empty()) else {
        return Err(AppError::validation_code(
            err_code,
            format!("Некорректный идентификатор {field}"),
        ));
    };
    Uuid::parse_str(s).map_err(|_| {
        AppError::validation_code(err_code, format!("Некорректный идентификатор {field}"))
    })
}

async fn resolve_tool_task(
    conn: &mut PgConnection,
    ctx: &ToolExecContext,
    step_ctx: &StepContext,
    task_id_arg: Option<&Value>,
) -> Result<Task> {
    let explicit = task_id_arg.filter(|v| !v.is_null() && v.as_str() != Some(""));
    if let Some(ref task) = step_ctx.task {
        if let Some(raw_id) = explicit {
            let given = parse_uuid_arg(raw_id, "task_id", ERROR_INVALID_ARGUMENTS)?;
            if given != task.id {
                return Err(AppError::validation_code(
                    ERROR_INVALID_ARGUMENTS,
                    "Задача не совпадает с задачей шага",
                ));
            }
        }
        return Ok(task.clone());
    }

    let raw_id = explicit.ok_or_else(|| {
        AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Укажите task_id: вызов вне шага задачи",
        )
    })?;
    let parsed = parse_uuid_arg(raw_id, "task_id", ERROR_INVALID_ARGUMENTS)?;
    let task = get_task(conn, ctx.workspace_id, parsed)
        .await
        .map_err(|_| {
            AppError::validation_code(ERROR_INVALID_ARGUMENTS, "Задача не найдена в проекте")
        })?;
    if task.project_id != ctx.project_id {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Задача не найдена в проекте",
        ));
    }
    Ok(task)
}

fn tool_ok(payload: Value) -> ToolExecResult {
    let text = serde_json::to_string(&payload).unwrap_or_else(|_| "{}".to_string());
    ToolExecResult::ok(text)
}

fn tool_err(err: AppError) -> ToolExecResult {
    let code = if err.code.is_empty() || err.code == "validation_error" {
        ERROR_INVALID_ARGUMENTS.to_string()
    } else {
        err.code
    };
    let msg = if err.message.is_empty() {
        "Ошибка вызова тулза офиса".to_string()
    } else {
        err.message
    };
    ToolExecResult::error(code, msg)
}

// --- Реализации 8 обработчиков `ToolHandler` ---

/// Обработчик тулза `task_create`.
pub struct TaskCreateTool {
    pub pool: PgPool,
    pub execution_starter: Option<Arc<dyn TaskExecutionStarter>>,
}

#[async_trait]
impl ToolHandler for TaskCreateTool {
    fn spec(&self) -> ToolSpec {
        task_create_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let title = args
            .get("title")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        if title.is_empty() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Название задачи не может быть пустым",
            ));
        }
        let description = args
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let playbook_slug = args
            .get("playbook_slug")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);

        let mut tx = self.pool.begin().await?;
        let task = match create_task(
            &mut tx,
            CreateTaskInput {
                workspace_id: ctx.workspace_id,
                project_id: ctx.project_id,
                title: title.to_string(),
                description,
                created_by: None,
                imp_id: None,
            },
        )
        .await
        {
            Ok(t) => t,
            Err(err) => {
                let _ = tx.rollback().await;
                return Ok(tool_err(err));
            }
        };

        let mut payload = Map::new();
        payload.insert("task_id".to_string(), json!(task.id.to_string()));
        payload.insert("status".to_string(), json!(task.status.as_str()));

        if let Some(slug) = playbook_slug {
            let Some(ref starter) = self.execution_starter else {
                let _ = tx.rollback().await;
                return Ok(ToolExecResult::error(
                    ERROR_TASK_BUSY,
                    "Движок исполнения задач не инициализирован",
                ));
            };
            match starter
                .start_execution(
                    &mut tx,
                    StartTaskExecutionInput {
                        workspace_id: ctx.workspace_id,
                        project_id: ctx.project_id,
                        task_id: task.id,
                        playbook_slug: Some(slug),
                        to_role: None,
                        from_role: None,
                        input_payload: json!({}),
                    },
                )
                .await
            {
                Ok(started) => {
                    payload.insert("run_id".to_string(), json!(started.run_id.to_string()));
                    payload.insert("playbook_slug".to_string(), json!(started.playbook_slug));
                    if let Ok(refreshed) = get_task(&mut tx, ctx.workspace_id, task.id).await {
                        payload.insert("status".to_string(), json!(refreshed.status.as_str()));
                    }
                }
                Err(err) => {
                    let _ = tx.rollback().await;
                    return Ok(tool_err(err));
                }
            }
        }

        tx.commit().await?;
        Ok(tool_ok(Value::Object(payload)))
    }
}

/// Обработчик тулза `task_comment`.
pub struct TaskCommentTool {
    pub pool: PgPool,
}

#[async_trait]
impl ToolHandler for TaskCommentTool {
    fn spec(&self) -> ToolSpec {
        task_comment_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let content = args.get("content").and_then(Value::as_str).unwrap_or("");
        if content.trim().is_empty() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Комментарий не может быть пустым",
            ));
        }

        let mut tx = self.pool.begin().await?;
        let outcome = async {
            let step_ctx = load_step_context(&mut tx, ctx).await?;
            let task = resolve_tool_task(&mut tx, ctx, &step_ctx, args.get("task_id")).await?;
            let comment = add_task_comment(
                &mut tx,
                ctx.workspace_id,
                task.project_id,
                task.id,
                content,
                None,
            )
            .await?;
            Ok::<Value, AppError>(json!({
                "comment_id": comment.id.to_string(),
                "task_id": task.id.to_string(),
            }))
        }
        .await;

        match outcome {
            Ok(payload) => {
                tx.commit().await?;
                Ok(tool_ok(payload))
            }
            Err(err) => {
                let _ = tx.rollback().await;
                Ok(tool_err(err))
            }
        }
    }
}

/// Обработчик тулза `handoff` вне активного прогона DAG (из основной сессии `Coordinator`).
pub struct HandoffTool {
    pub pool: PgPool,
    pub execution_starter: Option<Arc<dyn TaskExecutionStarter>>,
}

#[async_trait]
impl ToolHandler for HandoffTool {
    fn spec(&self) -> ToolSpec {
        handoff_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let mut tx = self.pool.begin().await?;
        let outcome = async {
            let step_ctx = load_step_context(&mut tx, ctx).await?;
            let task = resolve_tool_task(&mut tx, ctx, &step_ctx, args.get("task_id")).await?;

            let to_role = args
                .get("to_role")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            let playbook_slug = args
                .get("playbook_slug")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            if to_role.is_none() && playbook_slug.is_none() {
                return Err(AppError::validation_code(
                    ERROR_INVALID_ARGUMENTS,
                    "Укажите `playbook_slug` или `to_role` для запуска задачи",
                ));
            }

            let mut merged = Map::new();
            if let Some(obj) = args.get("payload").and_then(Value::as_object) {
                for (k, v) in obj {
                    merged.insert(k.clone(), v.clone());
                }
            }
            if let Some(obj) = args.get("details").and_then(Value::as_object) {
                for (k, v) in obj {
                    merged.insert(k.clone(), v.clone());
                }
            }
            if let Some(summary) = args
                .get("summary")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                merged.insert("summary".to_string(), json!(summary));
            }
            if let Some(artifacts) = args.get("artifacts").and_then(Value::as_array) {
                let list: Vec<String> = artifacts
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect();
                merged.insert("artifacts".to_string(), json!(list));
            }
            if let Some(git_ref) = args
                .get("git_ref")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                merged.insert("git_ref".to_string(), json!(git_ref));
            }

            let starter = self.execution_starter.as_deref().ok_or_else(|| {
                AppError::conflict_code(
                    ERROR_TASK_BUSY,
                    "Движок исполнения задач не инициализирован",
                )
            })?;
            let started = starter
                .start_execution(
                    &mut tx,
                    StartTaskExecutionInput {
                        workspace_id: ctx.workspace_id,
                        project_id: ctx.project_id,
                        task_id: task.id,
                        playbook_slug,
                        to_role: to_role.clone(),
                        from_role: Some(step_ctx.role_key.clone()),
                        input_payload: Value::Object(merged),
                    },
                )
                .await?;

            Ok::<Value, AppError>(json!({
                "task_id": task.id.to_string(),
                "run_id": started.run_id.to_string(),
                "version_id": started.version_id.to_string(),
                "from_role": step_ctx.role_key,
                "to_role": started.to_role.or(to_role),
                "playbook_slug": started.playbook_slug,
                "start_node_key": started.start_node_key,
            }))
        }
        .await;

        match outcome {
            Ok(payload) => {
                tx.commit().await?;
                Ok(tool_ok(payload))
            }
            Err(err) => {
                let _ = tx.rollback().await;
                Ok(tool_err(err))
            }
        }
    }
}

/// Обработчик тулза `ask_human`: валидирует вопрос/контекст и инициирует durable suspend.
pub struct AskHumanTool {
    pub pool: PgPool,
}

#[async_trait]
impl ToolHandler for AskHumanTool {
    fn spec(&self) -> ToolSpec {
        ask_human_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(raw_q) = args.get("question").and_then(Value::as_str) else {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Текст вопроса не может быть пустым",
            ));
        };
        let question_text = raw_q.trim();
        if question_text.is_empty() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Текст вопроса не может быть пустым",
            ));
        }

        let context_text = match args.get("context") {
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
                    "Контекст вопроса должен быть строкой",
                ));
            }
        };

        let mut conn = self.pool.acquire().await?;
        let step_ctx = match load_step_context(&mut conn, ctx).await {
            Ok(s) => s,
            Err(err) => return Ok(tool_err(err)),
        };
        if step_ctx.task.is_none() || !step_ctx.in_step() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Вопрос задаётся только из узла или шага задачи",
            ));
        }

        Ok(ToolExecResult::suspend(
            "question",
            json!({
                "question": question_text,
                "context": context_text,
            }),
        ))
    }
}

/// Обработчик тулза `request_acceptance`: валидирует сводку и инициирует durable suspend
/// (исключается из реестра хода внутри прогонов workflow).
pub struct RequestAcceptanceTool {
    pub pool: PgPool,
}

#[async_trait]
impl ToolHandler for RequestAcceptanceTool {
    fn spec(&self) -> ToolSpec {
        request_acceptance_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(raw_summary) = args.get("summary").and_then(Value::as_str) else {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Описание результата должно быть строкой",
            ));
        };
        let summary = raw_summary.trim();
        if summary.is_empty() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Описание результата не может быть пустым",
            ));
        }

        let mut conn = self.pool.acquire().await?;
        let step_ctx = match load_step_context(&mut conn, ctx).await {
            Ok(s) => s,
            Err(err) => return Ok(tool_err(err)),
        };
        if step_ctx.task.is_none() || !step_ctx.in_step() {
            return Ok(ToolExecResult::error(
                ERROR_INVALID_ARGUMENTS,
                "Приёмка запрашивается только из узла или шага задачи",
            ));
        }

        Ok(ToolExecResult::suspend(
            "task_acceptance",
            json!({ "summary": summary }),
        ))
    }
}

/// Обработчик тулза `artifact_create`.
pub struct ArtifactCreateTool {
    pub pool: PgPool,
}

#[async_trait]
impl ToolHandler for ArtifactCreateTool {
    fn spec(&self) -> ToolSpec {
        artifact_create_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let mut tx = self.pool.begin().await?;
        let outcome = async {
            let kind_raw = args
                .get("kind")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    AppError::validation_code(
                        ERROR_INVALID_ARGUMENTS,
                        "Аргумент kind должен быть непустой строкой",
                    )
                })?;
            let kind = ArtifactKind::from_str(kind_raw)?;

            let title = args
                .get("title")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .ok_or_else(|| {
                    AppError::validation_code(
                        ERROR_INVALID_ARGUMENTS,
                        "Аргумент title должен быть непустой строкой",
                    )
                })?
                .to_string();

            let content = match args.get("content") {
                None | Some(Value::Null) => None,
                Some(Value::String(s)) => Some(s.clone()),
                Some(_) => {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_ARGUMENTS,
                        "Аргумент content должен быть строкой",
                    ));
                }
            };
            let url = match args.get("url") {
                None | Some(Value::Null) => None,
                Some(Value::String(s)) => Some(s.clone()),
                Some(_) => {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_ARGUMENTS,
                        "Аргумент url должен быть строкой",
                    ));
                }
            };
            let metadata = match args.get("metadata") {
                None | Some(Value::Null) => None,
                Some(val @ Value::Object(_)) => Some(val.clone()),
                Some(_) => {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_ARGUMENTS,
                        "Аргумент metadata должен быть объектом",
                    ));
                }
            };

            let step_ctx = load_step_context(&mut tx, ctx).await?;
            let task = resolve_tool_task(&mut tx, ctx, &step_ctx, args.get("task_id")).await?;
            let artifact = create_artifact(
                &mut tx,
                CreateArtifactInput {
                    workspace_id: ctx.workspace_id,
                    project_id: task.project_id,
                    task_id: task.id,
                    step_id: step_ctx.agent_session.step_id,
                    node_execution_id: step_ctx.agent_session.node_execution_id,
                    kind,
                    title,
                    content,
                    url,
                    metadata,
                    now: None,
                },
            )
            .await?;

            Ok::<Value, AppError>(json!({
                "artifact_id": artifact.id.to_string(),
                "kind": artifact.kind.as_str(),
                "task_id": task.id.to_string(),
                "content_length": artifact_content_length(&artifact),
            }))
        }
        .await;

        match outcome {
            Ok(payload) => {
                tx.commit().await?;
                Ok(tool_ok(payload))
            }
            Err(err) => {
                let _ = tx.rollback().await;
                Ok(tool_err(err))
            }
        }
    }
}

/// Обработчик тулза `artifact_list` (возвращает только метаданные и размер без содержимого).
pub struct ArtifactListTool {
    pub pool: PgPool,
}

#[async_trait]
impl ToolHandler for ArtifactListTool {
    fn spec(&self) -> ToolSpec {
        artifact_list_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let mut conn = self.pool.acquire().await?;
        let outcome = async {
            let step_ctx = load_step_context(&mut conn, ctx).await?;
            let task = resolve_tool_task(&mut conn, ctx, &step_ctx, args.get("task_id")).await?;
            let artifacts = list_task_artifacts(&mut conn, ctx.workspace_id, task.id).await?;
            let items: Vec<Value> = artifacts
                .iter()
                .map(|art| {
                    json!({
                        "artifact_id": art.id.to_string(),
                        "kind": art.kind.as_str(),
                        "title": art.title,
                        "content_length": artifact_content_length(art),
                    })
                })
                .collect();
            Ok::<Value, AppError>(json!({
                "task_id": task.id.to_string(),
                "artifacts": items,
            }))
        }
        .await;

        match outcome {
            Ok(payload) => Ok(tool_ok(payload)),
            Err(err) => Ok(tool_err(err)),
        }
    }
}

/// Обработчик тулза `open_surface`: проверяет поверхность, принадлежность сущностей проекту,
/// право пользователя через `SurfaceAuthorizer` и публикует потоковое событие `surface_open`.
pub struct OpenSurfaceTool {
    pub pool: PgPool,
    pub surface_authorizer: Option<Arc<dyn SurfaceAuthorizer>>,
}

#[async_trait]
impl ToolHandler for OpenSurfaceTool {
    fn spec(&self) -> ToolSpec {
        open_surface_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let surface_raw = args.get("surface").and_then(Value::as_str).unwrap_or("");
        let validated = match validate_surface_open(
            surface_raw,
            args.get("params"),
            ctx.workspace_id,
            ctx.project_id,
        ) {
            Ok(v) => v,
            Err(err) => return Ok(tool_err(err)),
        };

        let mut tx = self.pool.begin().await?;
        let outcome = async {
            // Проверка принадлежности указанных сущностей текущему проекту и workspace.
            if let Some(tid) = validated.task_id {
                let exists: Option<Uuid> = sqlx::query_scalar(
                    "SELECT id FROM tasks \
                     WHERE id = $1 AND project_id = $2 AND workspace_id = $3",
                )
                .bind(tid)
                .bind(ctx.project_id)
                .bind(ctx.workspace_id)
                .fetch_optional(&mut *tx)
                .await?;
                if exists.is_none() {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_SURFACE,
                        "Задача не найдена в проекте",
                    ));
                }
            }
            if let Some(aid) = validated.artifact_id {
                let exists: Option<Uuid> = if let Some(tid) = validated.task_id {
                    sqlx::query_scalar(
                        "SELECT a.id FROM artifacts AS a \
                         JOIN tasks AS t ON t.id = a.task_id \
                         WHERE a.id = $1 AND a.workspace_id = $2 AND t.project_id = $3 \
                           AND a.task_id = $4",
                    )
                    .bind(aid)
                    .bind(ctx.workspace_id)
                    .bind(ctx.project_id)
                    .bind(tid)
                    .fetch_optional(&mut *tx)
                    .await?
                } else {
                    sqlx::query_scalar(
                        "SELECT a.id FROM artifacts AS a \
                         JOIN tasks AS t ON t.id = a.task_id \
                         WHERE a.id = $1 AND a.workspace_id = $2 AND t.project_id = $3",
                    )
                    .bind(aid)
                    .bind(ctx.workspace_id)
                    .bind(ctx.project_id)
                    .fetch_optional(&mut *tx)
                    .await?
                };
                if exists.is_none() {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_SURFACE,
                        "Артефакт не найден в проекте",
                    ));
                }
            }
            if let Some(imp_id) = validated.imp_id {
                let exists: Option<Uuid> = sqlx::query_scalar(
                    "SELECT id FROM improvements \
                     WHERE id = $1 AND project_id = $2 AND workspace_id = $3",
                )
                .bind(imp_id)
                .bind(ctx.project_id)
                .bind(ctx.workspace_id)
                .fetch_optional(&mut *tx)
                .await?;
                if exists.is_none() {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_SURFACE,
                        "Предложение улучшения не найдено в проекте",
                    ));
                }
            }

            // Проверка права пользователя (создателя сессии) через `SurfaceAuthorizer`.
            let agent_session = get_session_by_id(&mut tx, ctx.session_id).await?;
            if let Some(user_id) = agent_session.and_then(|s| s.created_by) {
                let authorizer = self.surface_authorizer.as_deref().ok_or_else(|| {
                    AppError::validation_code(
                        ERROR_INVALID_SURFACE,
                        "Проверка права на поверхность недоступна",
                    )
                })?;
                let allowed = authorizer
                    .can_open_surface(
                        &mut tx,
                        ctx.workspace_id,
                        ctx.project_id,
                        user_id,
                        &validated.required_action,
                    )
                    .await?;
                if !allowed {
                    return Err(AppError::validation_code(
                        ERROR_INVALID_SURFACE,
                        "Нет права на чтение поверхности",
                    ));
                }
            }

            let params_value = if validated.params.is_empty() {
                None
            } else {
                Some(serde_json::to_value(&validated.params).unwrap_or(Value::Null))
            };
            let _ = append_stream_event(
                &mut tx,
                ctx.session_id,
                ctx.turn_id,
                STREAM_SURFACE_OPEN,
                surface_open_data(&validated.surface, &validated.path, params_value),
            )
            .await?;

            Ok::<Value, AppError>(json!({
                "surface": validated.surface,
                "path": validated.path,
            }))
        }
        .await;

        match outcome {
            Ok(payload) => {
                tx.commit().await?;
                Ok(tool_ok(payload))
            }
            Err(err) => {
                let _ = tx.rollback().await;
                Ok(tool_err(err))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use berry_agent::RoleContext;
    use sqlx::postgres::PgPoolOptions;

    #[test]
    fn office_tool_specs_contains_all_eight_tools_with_valid_schemas() {
        let specs = office_tool_specs();
        assert_eq!(specs.len(), 8);
        let names: Vec<&str> = specs.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "task_create",
                "task_comment",
                "handoff",
                "ask_human",
                "request_acceptance",
                "artifact_create",
                "artifact_list",
                "open_surface",
            ]
        );
        for spec in &specs {
            assert_eq!(spec.kind, ToolKind::Builtin);
            assert_eq!(spec.default_mode, ToolMode::Allowed);
            assert!(!spec.requires_sandbox);
            assert_eq!(spec.parameters["type"], "object");
        }
        assert!(artifact_list_spec().read_only);
        assert!(!task_create_spec().read_only);
    }

    #[tokio::test]
    async fn office_tool_provider_excludes_request_acceptance_in_workflow_run() {
        let pool = PgPoolOptions::new()
            .connect_lazy("postgresql://berry:berry@localhost:5433/berry")
            .expect("lazy pool");
        let provider = OfficeToolProvider::new(pool, None, None);
        assert_eq!(provider.name(), "office");
        assert_eq!(provider.specs().len(), 8);

        let mut builder_outside = ToolRegistryBuilder::new();
        let ctx_outside = ToolBootstrapContext {
            workspace_id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            turn_id: Uuid::new_v4(),
            role_context: RoleContext {
                in_workflow_run: false,
                ..RoleContext::default()
            },
            task_id: None,
            step_id: None,
            is_subagent: false,
        };
        provider
            .register_tools(&mut builder_outside, &ctx_outside)
            .await
            .unwrap();
        assert_eq!(builder_outside.specs().len(), 8);
        assert!(!builder_outside.excluded().contains("request_acceptance"));

        let mut builder_inside = ToolRegistryBuilder::new();
        let ctx_inside = ToolBootstrapContext {
            role_context: RoleContext {
                in_workflow_run: true,
                ..RoleContext::default()
            },
            ..ctx_outside
        };
        provider
            .register_tools(&mut builder_inside, &ctx_inside)
            .await
            .unwrap();
        assert_eq!(builder_inside.specs().len(), 8);
        assert!(builder_inside.excluded().contains("request_acceptance"));
    }
}
