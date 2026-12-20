//! Маршруты MCP-серверов проекта: список, CRUD и проверка подключения вне транзакции БД.

use std::collections::BTreeMap;
use std::sync::Arc;

use axum::extract::State;
use axum::routing::{get, patch, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize};
use berry_tools::{
    CreateMcpServerInput, DockerCli, MCP_NETWORK_NONE, MCP_TRANSPORT_HTTP, McpServer,
    UpdateMcpServerInput, check_mcp_server, create_mcp_server, delete_mcp_server, get_mcp_server,
    list_mcp_servers, save_discovered_tools, update_mcp_server, validate_mcp_url_dns,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер MCP-серверов `/workspaces/{workspace_id}/projects/{project_id}/mcp-servers`.
pub fn router() -> Router<AppState> {
    let base = "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers";
    Router::new()
        .route(
            base,
            get(list_mcp_servers_handler).post(create_mcp_server_handler),
        )
        .route(
            &format!("{base}/{{id}}"),
            patch(update_mcp_server_handler).delete(delete_mcp_server_handler),
        )
        .route(
            &format!("{base}/{{id}}/check"),
            post(check_mcp_server_handler),
        )
}

fn default_network_mode() -> String {
    MCP_NETWORK_NONE.to_string()
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
struct McpServerCreateRequest {
    name: String,
    transport: String,
    #[serde(default)]
    url: Option<String>,
    #[serde(default)]
    command: Option<String>,
    #[serde(default)]
    args: Vec<String>,
    #[serde(default)]
    image: Option<String>,
    #[serde(default = "default_network_mode")]
    network_mode: String,
    #[serde(default)]
    allowed_domains: Vec<String>,
    #[serde(default)]
    headers: BTreeMap<String, String>,
    #[serde(default)]
    env: BTreeMap<String, String>,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default = "default_true")]
    requires_approval: bool,
    #[serde(default)]
    timeout_seconds: Option<i32>,
}

#[derive(Debug, Deserialize)]
struct McpServerUpdateRequest {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    transport: Option<String>,
    #[serde(default)]
    url: Option<String>,
    #[serde(default)]
    command: Option<String>,
    #[serde(default)]
    args: Option<Vec<String>>,
    #[serde(default)]
    image: Option<String>,
    #[serde(default)]
    network_mode: Option<String>,
    #[serde(default)]
    allowed_domains: Option<Vec<String>>,
    #[serde(default)]
    headers: Option<BTreeMap<String, String>>,
    #[serde(default)]
    env: Option<BTreeMap<String, String>>,
    #[serde(default)]
    enabled: Option<bool>,
    #[serde(default)]
    requires_approval: Option<bool>,
    #[serde(default)]
    timeout_seconds: Option<i32>,
}

#[derive(Debug, Serialize)]
struct McpServerItemResponse {
    id: Uuid,
    name: String,
    transport: String,
    url: Option<String>,
    command: Option<String>,
    args: Vec<String>,
    image: Option<String>,
    network_mode: String,
    allowed_domains: Vec<String>,
    header_names: Vec<String>,
    env_names: Vec<String>,
    enabled: bool,
    requires_approval: bool,
    timeout_seconds: i32,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<McpServer> for McpServerItemResponse {
    fn from(s: McpServer) -> Self {
        Self {
            id: s.id,
            name: s.name,
            transport: s.transport,
            url: s.url,
            command: s.command,
            args: s.args,
            image: s.image,
            network_mode: s.network_mode,
            allowed_domains: s.allowed_domains,
            header_names: s.header_names,
            env_names: s.env_names,
            enabled: s.enabled,
            requires_approval: s.requires_approval,
            timeout_seconds: s.timeout_seconds,
            created_at: s.created_at,
            updated_at: s.updated_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct McpServerListResponse {
    servers: Vec<McpServerItemResponse>,
}

#[derive(Debug, Serialize)]
struct McpServerToolResponse {
    name: String,
    description: String,
}

#[derive(Debug, Serialize)]
struct McpServerCheckResponse {
    ok: bool,
    tools: Vec<McpServerToolResponse>,
    error_code: Option<String>,
    message: Option<String>,
}

async fn list_mcp_servers_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<McpServerListResponse>> {
    let servers = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::McpRead,
            Some(project_id),
        )
        .await?;
        list_mcp_servers(&mut conn, project_id).await
    })
    .await?;

    Ok(Json(McpServerListResponse {
        servers: servers
            .into_iter()
            .map(McpServerItemResponse::from)
            .collect(),
    }))
}

async fn create_mcp_server_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<McpServerCreateRequest>,
) -> ApiResult<(StatusCode, Json<McpServerItemResponse>)> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    // Предварительная авторизация и DNS/SSRF-валидация URL строго вне открытой транзакции БД.
    with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::McpManage,
            Some(project_id),
        )
        .await?;
        Ok::<(), AppError>(())
    })
    .await?;
    if payload.transport.trim() == MCP_TRANSPORT_HTTP
        && let Some(ref raw_url) = payload.url
        && !raw_url.trim().is_empty()
    {
        let _ = validate_mcp_url_dns(raw_url, &state.settings).await?;
    }
    let server = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::McpManage,
            Some(project_id),
        )
        .await?;
        let created = create_mcp_server(
            &mut tx,
            &state.settings,
            &keyring,
            workspace_id,
            project_id,
            CreateMcpServerInput {
                name: payload.name,
                transport: payload.transport,
                url: payload.url,
                command: payload.command,
                args: payload.args,
                image: payload.image,
                network_mode: payload.network_mode,
                allowed_domains: payload.allowed_domains,
                headers: payload.headers,
                env: payload.env,
                enabled: payload.enabled,
                requires_approval: payload.requires_approval,
                timeout_seconds: payload.timeout_seconds,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;
    Ok((
        StatusCode::CREATED,
        Json(McpServerItemResponse::from(server)),
    ))
}

async fn update_mcp_server_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, server_id)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiJson(payload): ApiJson<McpServerUpdateRequest>,
) -> ApiResult<Json<McpServerItemResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    // Чтение текущей конфигурации в коротком соединении и DNS/SSRF-проверка строго ДО `pool.begin()`.
    let (existing_transport, existing_url) =
        with_actor_context(&actor, Some(workspace_id), async {
            let mut conn = state.db.pool().acquire().await?;
            let _ = authorize(
                state.db.pool(),
                &mut conn,
                &actor,
                workspace_id,
                Action::McpManage,
                Some(project_id),
            )
            .await?;
            let existing = get_mcp_server(&mut conn, project_id, server_id).await?;
            Ok::<_, AppError>((existing.transport, existing.url))
        })
        .await?;
    let effective_transport = payload
        .transport
        .as_deref()
        .map(str::trim)
        .unwrap_or(existing_transport.as_str());
    let effective_url = payload
        .url
        .as_deref()
        .or(existing_url.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    if effective_transport == MCP_TRANSPORT_HTTP
        && let Some(raw_url) = effective_url
    {
        let _ = validate_mcp_url_dns(raw_url, &state.settings).await?;
    }
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::McpManage,
            Some(project_id),
        )
        .await?;
        let (server, _changed) = update_mcp_server(
            &mut tx,
            &state.settings,
            &keyring,
            workspace_id,
            project_id,
            server_id,
            UpdateMcpServerInput {
                name: payload.name,
                transport: payload.transport,
                url: payload.url,
                command: payload.command,
                args: payload.args,
                image: payload.image,
                network_mode: payload.network_mode,
                allowed_domains: payload.allowed_domains,
                headers: payload.headers,
                env: payload.env,
                enabled: payload.enabled,
                requires_approval: payload.requires_approval,
                timeout_seconds: payload.timeout_seconds,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(server)
    })
    .await?;
    Ok(Json(McpServerItemResponse::from(updated)))
}

async fn delete_mcp_server_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, server_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::McpManage,
            Some(project_id),
        )
        .await?;
        delete_mcp_server(&mut tx, workspace_id, project_id, server_id).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn check_mcp_server_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id, server_id)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<Json<McpServerCheckResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    let docker = Arc::new(DockerCli::from_settings(&state.settings)?);

    // Чтение MCP-сервера в короткой DB-сессии; сетевой/контейнерный check идёт вне транзакции БД.
    let server = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::McpManage,
            Some(project_id),
        )
        .await?;
        get_mcp_server(&mut conn, project_id, server_id).await
    })
    .await?;

    let result = check_mcp_server(&server, &keyring, docker, &state.settings).await;

    if result.ok {
        let mut tx = state.db.pool().begin().await?;
        save_discovered_tools(&mut tx, server_id, &result.discovered_descriptors).await?;
        tx.commit().await?;
    }

    Ok(Json(McpServerCheckResponse {
        ok: result.ok,
        tools: result
            .tools
            .into_iter()
            .map(|(name, description)| McpServerToolResponse { name, description })
            .collect(),
        error_code: result.error_code,
        message: result.message,
    }))
}
