//! Маршруты каталога тулзов и политики тулзов проекта (`/tools`).

use axum::extract::State;
use axum::routing::{get, put};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize};
use berry_tools::{
    CommandRules, ProjectToolItem, find_project_tool_spec, list_project_tools, parse_tool_mode,
    set_project_tool_policy,
};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/workspaces/{workspace_id}/projects/{project_id}/tools`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}/tools",
            get(list_tools_handler),
        )
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}",
            put(update_tool_policy_handler),
        )
}

#[derive(Debug, Deserialize)]
struct CommandRulesPayload {
    #[serde(default)]
    allow_patterns: Vec<String>,
    #[serde(default)]
    approval_patterns: Vec<String>,
    #[serde(default)]
    deny_patterns: Vec<String>,
}

#[derive(Debug, Deserialize)]
struct ToolPolicyUpdateRequest {
    mode: String,
    #[serde(default)]
    command_rules: Option<CommandRulesPayload>,
}

#[derive(Debug, Serialize)]
struct ToolItemResponse {
    name: String,
    description: String,
    kind: String,
    default_mode: String,
    mode: String,
    approval_mandatory: bool,
    requires_sandbox: bool,
    read_only: bool,
    parameters: Value,
    command_rules: Option<Value>,
}

impl From<ProjectToolItem> for ToolItemResponse {
    fn from(item: ProjectToolItem) -> Self {
        Self {
            name: item.name,
            description: item.description,
            kind: item.kind.as_str().to_string(),
            default_mode: item.default_mode.as_str().to_string(),
            mode: item.mode.as_str().to_string(),
            approval_mandatory: item.approval_mandatory,
            requires_sandbox: item.requires_sandbox,
            read_only: item.read_only,
            parameters: item.parameters,
            command_rules: item.command_rules.map(|r| r.to_json_value()),
        }
    }
}

#[derive(Debug, Serialize)]
struct ToolCatalogResponse {
    tools: Vec<ToolItemResponse>,
}

#[derive(Debug, Serialize)]
struct ToolPolicyResponse {
    name: String,
    mode: String,
    command_rules: Option<Value>,
}

async fn list_tools_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<ToolCatalogResponse>> {
    let extra_specs = state.extra_tool_specs();
    let items = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ToolRead,
            Some(project_id),
        )
        .await?;
        list_project_tools(&mut conn, project_id, &extra_specs).await
    })
    .await?;

    Ok(Json(ToolCatalogResponse {
        tools: items.into_iter().map(ToolItemResponse::from).collect(),
    }))
}

async fn update_tool_policy_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, tool_name)): ApiPath<(Uuid, Uuid, String)>,
    ApiJson(payload): ApiJson<ToolPolicyUpdateRequest>,
) -> ApiResult<Json<ToolPolicyResponse>> {
    require_csrf(&actor, &headers)?;
    let mode = parse_tool_mode(&payload.mode)?;
    let rules = payload.command_rules.map(|r| CommandRules {
        allow_patterns: r.allow_patterns,
        approval_patterns: r.approval_patterns,
        deny_patterns: r.deny_patterns,
    });
    let extra_specs = state.extra_tool_specs();

    let stored = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ToolManage,
            Some(project_id),
        )
        .await?;
        let spec = find_project_tool_spec(&mut tx, project_id, &tool_name, &extra_specs)
            .await?
            .ok_or_else(|| AppError::validation(format!("Неизвестный тулз: {tool_name}")))?;
        let updated =
            set_project_tool_policy(&mut tx, workspace_id, project_id, &spec, mode, rules).await?;
        tx.commit().await?;
        Ok::<_, AppError>((spec.name, updated))
    })
    .await?;

    Ok(Json(ToolPolicyResponse {
        name: stored.0,
        mode: stored.1.mode,
        command_rules: stored.1.command_rules,
    }))
}
