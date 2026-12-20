//! Подсистема MCP (Model Context Protocol `2025-03-26`):
//! - CRUD `mcp_servers` (AES-256-GCM шифрование `headers`/`env` с AAD, SSRF-проверка, события);
//! - `HttpMcpTransport` (JSON-RPC 2.0, `Mcp-Session-Id`, JSON и потоковый SSE через `SseParser`,
//!   лимит 2 MiB, фильтр hop-by-hop заголовков, DNS-pinned `reqwest` клиент);
//! - `StdioMcpTransport` (изолированный эфемерный контейнер `berry-mcp-...` с `--read-only`,
//!   `--cap-drop ALL`, `--user mcp_uid`, запись секретов через stdin в `/srv/mcp/env` `0600`);
//! - `McpClient`, `discover_mcp_tools_detached`, `mcp__<server>__<tool>` (лимит 64 + дедупликация)
//!   и `check_mcp_server`.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::IpAddr;
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use async_trait::async_trait;
use berry_agent::{
    ProviderHttpTimeouts, SseParser, ToolKind, ToolMode, ToolSpec, build_pinned_http_client,
    parse_base_url_syntax, validate_and_resolve_provider_url,
};
use berry_core::{AppError, CryptoKeyring, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use futures::StreamExt;
use regex::Regex;
use reqwest::header::{ACCEPT, CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::{PgConnection, PgPool};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout};
use tokio::sync::Mutex;
use uuid::Uuid;

use crate::contracts::{
    EVENT_MCP_SERVER_CREATED, EVENT_MCP_SERVER_DELETED, EVENT_MCP_SERVER_UPDATED,
    MCP_NETWORK_EGRESS_PROXY, MCP_NETWORK_MODES, MCP_NETWORK_NONE, MCP_TRANSPORT_HTTP,
    MCP_TRANSPORT_STDIO, MCP_TRANSPORTS, ToolBinding, ToolExecContext, ToolExecResult,
};
use crate::egress_proxy::{is_public_ip, proxy_env_with_domains, resolve_egress_policy_secret};
use crate::sandbox::daemon::{
    DockerCli, MANAGED_LABEL, RESOURCE_KIND_LABEL, RESOURCE_KIND_MCP_STDIO,
};

/// Префикс имени эфемерного контейнера stdio MCP-сервера.
pub const MCP_CONTAINER_PREFIX: &str = "berry-mcp-";

/// Версия протокола MCP (`2025-03-26`).
pub const MCP_PROTOCOL_VERSION: &str = "2025-03-26";
/// HTTP-заголовок идентификатора сессии MCP.
pub const MCP_SESSION_HEADER: &str = "Mcp-Session-Id";
/// Версия JSON-RPC.
pub const JSONRPC_VERSION: &str = "2.0";
/// Максимальный размер HTTP/SSE ответа MCP-сервера (2 MiB, защита от OOM).
pub const MAX_HTTP_RESPONSE_BYTES: usize = 2 * 1024 * 1024;
/// Максимальная длина имени MCP-тулза для LLM (`mcp__<server>__<tool>`).
pub const TOOL_NAME_MAX_LENGTH: usize = 64;
/// Максимальная длина описания тулза MCP (в символах).
pub const MAX_TOOL_DESCRIPTION_CHARS: usize = 1024;
/// Максимальный размер JSON Schema аргументов тулза MCP (в байтах).
pub const MAX_TOOL_SCHEMA_BYTES: usize = 16_384;
/// Максимум страниц при пагинации `tools/list`.
pub const MAX_TOOLS_LIST_PAGES: usize = 20;
/// Изолированная рабочая директория stdio-контейнера MCP.
pub const MCP_ISOLATED_WORKDIR: &str = "/srv/mcp";

/// Код ошибки MCP по умолчанию.
pub const MCP_ERROR: &str = "mcp_error";
/// Код таймаута MCP.
pub const MCP_TIMEOUT: &str = "mcp_timeout";
/// Код недоступности MCP.
pub const MCP_UNAVAILABLE: &str = "mcp_unavailable";
/// Код отклонения URL MCP по SSRF.
pub const MCP_FORBIDDEN_ADDRESS: &str = "mcp_forbidden_address";

/// Заголовки HTTP, запрещённые к подделке в настройках HTTP MCP-сервера.
pub const FORBIDDEN_HTTP_HEADERS: &[&str] = &[
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "upgrade",
    "te",
    "trailer",
    "proxy-connection",
    "proxy-authorization",
    "proxy-authenticate",
    "mcp-session-id",
];

/// Максимальное число записей в `headers` или `env` одного MCP-сервера.
pub const MAX_MCP_MAP_ENTRIES: usize = 64;
/// Максимальный размер одного значения заголовка или переменной окружения MCP-сервера (байт).
pub const MAX_MCP_VALUE_BYTES: usize = 8192;

static TOOL_NAME_UNSAFE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[^A-Za-z0-9_-]").expect("tool name unsafe regex"));
static ENV_NAME_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*$").expect("env name regex"));
static HEADER_NAME_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$").expect("header name regex"));
static CONTROL_CHARS_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]").expect("control chars regex"));
static MCP_IMAGE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}$").expect("mcp image regex")
});

const MCP_SERVER_COLUMNS: &str = "id, project_id, name, transport, url, command, args, image, \
                                  network_mode, allowed_domains, encrypted_headers, encrypted_env, \
                                  header_names, env_names, enabled, requires_approval, \
                                  timeout_seconds, discovered_tools, created_at, updated_at";

// --- Модели и DTO ---

/// Строка таблицы `mcp_servers` (зашифрованные секреты скрыты из `Debug` и `Serialize`).
#[derive(Clone, Serialize, Deserialize, sqlx::FromRow)]
pub struct McpServer {
    pub id: Uuid,
    pub project_id: Uuid,
    pub name: String,
    pub transport: String,
    pub url: Option<String>,
    pub command: Option<String>,
    #[sqlx(json)]
    pub args: Vec<String>,
    pub image: Option<String>,
    pub network_mode: String,
    #[sqlx(json)]
    pub allowed_domains: Vec<String>,
    #[serde(skip_serializing)]
    pub encrypted_headers: Option<String>,
    #[serde(skip_serializing)]
    pub encrypted_env: Option<String>,
    #[sqlx(json)]
    pub header_names: Vec<String>,
    #[sqlx(json)]
    pub env_names: Vec<String>,
    pub enabled: bool,
    pub requires_approval: bool,
    pub timeout_seconds: i32,
    #[sqlx(json)]
    pub discovered_tools: Vec<Value>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl std::fmt::Debug for McpServer {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("McpServer")
            .field("id", &self.id)
            .field("project_id", &self.project_id)
            .field("name", &self.name)
            .field("transport", &self.transport)
            .field("url", &self.url)
            .field("network_mode", &self.network_mode)
            .field("header_names", &self.header_names)
            .field("env_names", &self.env_names)
            .field("enabled", &self.enabled)
            .field("discovered_tools_count", &self.discovered_tools.len())
            .finish()
    }
}

/// Безопасная публичная проекция `McpServer` для ответов HTTP API.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct McpServerPublic {
    pub id: Uuid,
    pub project_id: Uuid,
    pub name: String,
    pub transport: String,
    pub url: Option<String>,
    pub command: Option<String>,
    pub args: Vec<String>,
    pub image: Option<String>,
    pub network_mode: String,
    pub allowed_domains: Vec<String>,
    pub header_names: Vec<String>,
    pub env_names: Vec<String>,
    pub enabled: bool,
    pub requires_approval: bool,
    pub timeout_seconds: i32,
    pub discovered_tools: Vec<Value>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl From<&McpServer> for McpServerPublic {
    fn from(s: &McpServer) -> Self {
        Self {
            id: s.id,
            project_id: s.project_id,
            name: s.name.clone(),
            transport: s.transport.clone(),
            url: s.url.clone(),
            command: s.command.clone(),
            args: s.args.clone(),
            image: s.image.clone(),
            network_mode: s.network_mode.clone(),
            allowed_domains: s.allowed_domains.clone(),
            header_names: s.header_names.clone(),
            env_names: s.env_names.clone(),
            enabled: s.enabled,
            requires_approval: s.requires_approval,
            timeout_seconds: s.timeout_seconds,
            discovered_tools: s.discovered_tools.clone(),
            created_at: s.created_at,
            updated_at: s.updated_at,
        }
    }
}

/// Санитизированное описание одного тулза, полученного от MCP-сервера.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct McpTool {
    pub name: String,
    pub description: String,
    pub input_schema: Value,
}

/// JSON-дескриптор обнаруженного тулза, сохраняемый в `mcp_servers.discovered_tools`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct McpToolDescriptor {
    pub name: String,
    pub mcp_tool_name: String,
    pub description: String,
    pub parameters: Value,
}

/// Итог проверки подключения MCP-сервера (`check_mcp_server`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct McpCheckResult {
    pub ok: bool,
    pub tools: Vec<(String, String)>,
    pub discovered_descriptors: Vec<McpToolDescriptor>,
    pub error_code: Option<String>,
    pub message: Option<String>,
}

/// Входные данные создания MCP-сервера проекта.
#[derive(Clone)]
pub struct CreateMcpServerInput {
    pub name: String,
    pub transport: String,
    pub url: Option<String>,
    pub command: Option<String>,
    pub args: Vec<String>,
    pub image: Option<String>,
    pub network_mode: String,
    pub allowed_domains: Vec<String>,
    pub headers: BTreeMap<String, String>,
    pub env: BTreeMap<String, String>,
    pub enabled: bool,
    pub requires_approval: bool,
    pub timeout_seconds: Option<i32>,
}

impl std::fmt::Debug for CreateMcpServerInput {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CreateMcpServerInput")
            .field("name", &self.name)
            .field("transport", &self.transport)
            .field("url", &self.url)
            .field("network_mode", &self.network_mode)
            .field("headers_count", &self.headers.len())
            .field("env_count", &self.env.len())
            .finish()
    }
}

/// Входные данные частичного обновления MCP-сервера проекта.
#[derive(Clone, Default)]
pub struct UpdateMcpServerInput {
    pub name: Option<String>,
    pub transport: Option<String>,
    pub url: Option<String>,
    pub command: Option<String>,
    pub args: Option<Vec<String>>,
    pub image: Option<String>,
    pub network_mode: Option<String>,
    pub allowed_domains: Option<Vec<String>>,
    pub headers: Option<BTreeMap<String, String>>,
    pub env: Option<BTreeMap<String, String>>,
    pub enabled: Option<bool>,
    pub requires_approval: Option<bool>,
    pub timeout_seconds: Option<i32>,
}

impl std::fmt::Debug for UpdateMcpServerInput {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("UpdateMcpServerInput")
            .field("name", &self.name)
            .field("transport", &self.transport)
            .field("has_headers", &self.headers.is_some())
            .field("has_env", &self.env.is_some())
            .finish()
    }
}

// --- AAD, валидация, санитизация, неймспейсинг ---

/// AAD шифрования HTTP-заголовков MCP-сервера (`mcp_server:<id>:headers`).
pub fn headers_aad(server_id: Uuid) -> String {
    format!("mcp_server:{server_id}:headers")
}

/// AAD шифрования переменных окружения MCP-сервера (`mcp_server:<id>:env`).
pub fn env_aad(server_id: Uuid) -> String {
    format!("mcp_server:{server_id}:env")
}

/// Проверяет имена, количество и значения пользовательских HTTP-заголовков
/// (макс. 64 записи, 8192 байта на значение, блокирует hop-by-hop и CRLF).
pub fn validate_header_names(headers: &BTreeMap<String, String>) -> Result<()> {
    if headers.len() > MAX_MCP_MAP_ENTRIES {
        return Err(AppError::validation(format!(
            "Превышено максимальное число HTTP-заголовков MCP ({MAX_MCP_MAP_ENTRIES})"
        )));
    }
    for (name, value) in headers {
        if !HEADER_NAME_RE.is_match(name) {
            return Err(AppError::validation(format!(
                "Недопустимое имя HTTP-заголовка MCP: '{name}'"
            )));
        }
        let lower = name.to_ascii_lowercase();
        if FORBIDDEN_HTTP_HEADERS.contains(&lower.as_str()) {
            return Err(AppError::validation(format!(
                "Заголовок '{name}' запрещён в настройках HTTP MCP-сервера"
            )));
        }
        if value.len() > MAX_MCP_VALUE_BYTES {
            return Err(AppError::validation(format!(
                "Значение HTTP-заголовка '{name}' превышает лимит {MAX_MCP_VALUE_BYTES} байт"
            )));
        }
        if value.contains('\r') || value.contains('\n') || value.contains('\0') {
            return Err(AppError::validation(format!(
                "Значение HTTP-заголовка '{name}' содержит недопустимые управляющие символы"
            )));
        }
    }
    Ok(())
}

/// Проверяет имена, количество и значения переменных окружения stdio MCP-сервера
/// (макс. 64 записи, 8192 байта на значение).
pub fn validate_env_names(env: &BTreeMap<String, String>) -> Result<()> {
    if env.len() > MAX_MCP_MAP_ENTRIES {
        return Err(AppError::validation(format!(
            "Превышено максимальное число переменных окружения MCP ({MAX_MCP_MAP_ENTRIES})"
        )));
    }
    for (name, value) in env {
        if !ENV_NAME_RE.is_match(name) {
            return Err(AppError::validation(format!(
                "Недопустимое имя переменной окружения MCP: '{name}'"
            )));
        }
        if value.len() > MAX_MCP_VALUE_BYTES {
            return Err(AppError::validation(format!(
                "Значение переменной окружения '{name}' превышает лимит {MAX_MCP_VALUE_BYTES} байт"
            )));
        }
        if value.contains('\0') {
            return Err(AppError::validation(format!(
                "Значение переменной окружения '{name}' содержит нулевой байт"
            )));
        }
    }
    Ok(())
}

/// Проверяет имя Docker-образа stdio MCP-сервера (`^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}$`).
///
/// Блокирует ведущий `-` (CLI flag injection), пробелы и shell-метасимволы.
pub fn validate_mcp_image(raw: Option<&str>) -> Result<Option<String>> {
    let Some(clean) = raw.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    if !MCP_IMAGE_RE.is_match(clean) {
        return Err(AppError::validation(
            "Недопустимое имя Docker-образа MCP-сервера (разрешены [A-Za-z0-9._:/@-], без ведущего '-')",
        ));
    }
    Ok(Some(clean.to_string()))
}

/// Синтаксическая SSRF-проверка URL HTTP MCP-сервера без блокирующего DNS-запроса
/// (безопасна для вызова внутри транзакции БД).
pub fn validate_mcp_url_syntax(raw_url: &str, allow_private: bool) -> Result<String> {
    let parsed = parse_base_url_syntax(raw_url).map_err(|err| {
        AppError::new(
            reqwest::StatusCode::UNPROCESSABLE_ENTITY,
            MCP_FORBIDDEN_ADDRESS,
            err.message,
        )
    })?;
    if !allow_private {
        if parsed.scheme != "https" {
            return Err(AppError::new(
                reqwest::StatusCode::UNPROCESSABLE_ENTITY,
                MCP_FORBIDDEN_ADDRESS,
                "URL HTTP MCP-сервера должен использовать схему HTTPS",
            ));
        }
        if parsed.host == "localhost"
            || parsed.host == "localhost.localdomain"
            || parsed.host.ends_with(".localhost")
        {
            return Err(AppError::new(
                reqwest::StatusCode::UNPROCESSABLE_ENTITY,
                MCP_FORBIDDEN_ADDRESS,
                "Локальные адреса запрещены для HTTP MCP-сервера (SSRF)",
            ));
        }
        if let Ok(ip) = parsed.host.parse::<IpAddr>()
            && !is_public_ip(ip)
        {
            return Err(AppError::new(
                reqwest::StatusCode::UNPROCESSABLE_ENTITY,
                MCP_FORBIDDEN_ADDRESS,
                "Приватные и внутренние IP-адреса запрещены для HTTP MCP-сервера (SSRF)",
            ));
        }
    }
    Ok(parsed.normalized)
}

/// Асинхронная DNS SSRF-проверка URL HTTP MCP-сервера (вызывается маршрутами ДО `pool.begin()`).
pub async fn validate_mcp_url_dns(url: &str, settings: &Settings) -> Result<String> {
    let trimmed = url.trim();
    let _ = validate_mcp_url_syntax(trimmed, settings.agent_allow_private_provider_urls)?;
    let validated =
        validate_and_resolve_provider_url(trimmed, settings.agent_allow_private_provider_urls)
            .await
            .map_err(|err| {
                AppError::new(
                    reqwest::StatusCode::UNPROCESSABLE_ENTITY,
                    MCP_FORBIDDEN_ADDRESS,
                    err.message,
                )
            })?;
    Ok(validated.normalized)
}

/// Удаляет управляющие символы и ограничивает длину описания тулза MCP.
pub fn sanitize_tool_description(raw: &str) -> String {
    let cleaned = CONTROL_CHARS_RE.replace_all(raw, "");
    let trimmed = cleaned.trim();
    if trimmed.chars().count() <= MAX_TOOL_DESCRIPTION_CHARS {
        return trimmed.to_string();
    }
    let prefix: String = trimmed.chars().take(MAX_TOOL_DESCRIPTION_CHARS).collect();
    format!("{prefix}…")
}

/// Проверяет и ограничивает размер JSON Schema аргументов тулза MCP.
pub fn sanitize_tool_schema(schema: Option<&Value>) -> Value {
    let Some(val) = schema else {
        return json!({ "type": "object" });
    };
    if !val.is_object() {
        return json!({ "type": "object" });
    }
    match serde_json::to_vec(val) {
        Ok(bytes) if bytes.len() <= MAX_TOOL_SCHEMA_BYTES => val.clone(),
        _ => json!({ "type": "object" }),
    }
}

/// Формирует имя тулза для модели `mcp__<server>__<tool>` (<= 64 символов) с дедупликацией (`_2`, `_3`, ...).
pub fn build_mcp_tool_name(
    server_name: &str,
    tool_name: &str,
    used: &mut HashSet<String>,
) -> String {
    let raw = format!("mcp__{server_name}__{tool_name}");
    let sanitized = TOOL_NAME_UNSAFE_RE.replace_all(&raw, "_");
    let base: String = sanitized.chars().take(TOOL_NAME_MAX_LENGTH).collect();
    let mut name = base.clone();
    let mut counter: usize = 2;
    while used.contains(&name) {
        let suffix = format!("_{counter}");
        let prefix_len = TOOL_NAME_MAX_LENGTH.saturating_sub(suffix.len());
        let prefix: String = base.chars().take(prefix_len).collect();
        name = format!("{prefix}{suffix}");
        counter += 1;
    }
    used.insert(name.clone());
    name
}

/// Строит `ToolBinding` для одного обнаруженного MCP-тулза (`default_mode = ApprovalRequired`,
/// `approval_mandatory = false`, игнорирует `readOnlyHint`).
pub fn mcp_tool_binding(
    server: &McpServer,
    tool: &McpTool,
    used: &mut HashSet<String>,
) -> ToolBinding {
    let name = build_mcp_tool_name(&server.name, &tool.name, used);
    let description = if tool.description.is_empty() {
        format!("Тулз MCP-сервера {}", tool.name)
    } else {
        tool.description.clone()
    };
    let spec = ToolSpec {
        name,
        description,
        parameters: tool.input_schema.clone(),
        kind: ToolKind::Mcp,
        default_mode: ToolMode::ApprovalRequired,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    };
    ToolBinding::from_mcp(spec, server.id, tool.name.clone())
}

/// Преобразует список обнаруженных `McpTool` в сериализуемые дескрипторы для `mcp_servers.discovered_tools`.
pub fn serialize_discovered_tools(server: &McpServer, tools: &[McpTool]) -> Vec<McpToolDescriptor> {
    let mut used = HashSet::new();
    tools
        .iter()
        .map(|tool| {
            let binding = mcp_tool_binding(server, tool, &mut used);
            McpToolDescriptor {
                name: binding.spec.name,
                mcp_tool_name: tool.name.clone(),
                description: binding.spec.description,
                parameters: binding.spec.parameters,
            }
        })
        .collect()
}

/// Преобразует `result` ответа `tools/call` в текст: склеивает текстовые блоки `content`.
pub fn result_to_text(result: &Value) -> String {
    if let Some(items) = result.get("content").and_then(Value::as_array) {
        let texts: Vec<&str> = items
            .iter()
            .filter_map(|item| item.get("text").and_then(Value::as_str))
            .collect();
        if !texts.is_empty() {
            return texts.join("\n");
        }
    }
    serde_json::to_string(result).unwrap_or_default()
}

/// Усекает текст результата MCP до `max_bytes` UTF-8 байт с явным маркером усечения.
pub fn truncate_mcp_text(text: &str, max_bytes: usize) -> String {
    let bytes = text.as_bytes();
    if bytes.len() <= max_bytes {
        return text.to_string();
    }
    let omitted = bytes.len() - max_bytes;
    let marker = format!("\n[... truncated {omitted} bytes ...]");
    if max_bytes <= marker.len() {
        return truncate_utf8_prefix(text, max_bytes).to_string();
    }
    let head = truncate_utf8_prefix(text, max_bytes - marker.len());
    format!("{head}{marker}")
}

fn truncate_utf8_prefix(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

fn encrypt_mapping(
    map: &BTreeMap<String, String>,
    aad: &str,
    keyring: &CryptoKeyring,
) -> Result<Option<String>> {
    if map.is_empty() {
        return Ok(None);
    }
    let serialized = serde_json::to_string(map)
        .map_err(|err| AppError::internal(format!("Ошибка сериализации секретов MCP: {err}")))?;
    Ok(Some(keyring.encrypt(&serialized, aad)?))
}

fn decrypt_mapping(
    ciphertext: Option<&str>,
    aad: &str,
    keyring: &CryptoKeyring,
) -> Result<BTreeMap<String, String>> {
    let Some(enc) = ciphertext.filter(|s| !s.is_empty()) else {
        return Ok(BTreeMap::new());
    };
    let raw = keyring.decrypt(enc, aad, None)?;
    let parsed: BTreeMap<String, String> = serde_json::from_str(&raw)
        .map_err(|_| AppError::internal("Некорректный формат зашифрованных секретов MCP"))?;
    Ok(parsed)
}

/// Расшифровывает HTTP-заголовки MCP-сервера.
pub fn decrypt_server_headers(
    server: &McpServer,
    keyring: &CryptoKeyring,
) -> Result<BTreeMap<String, String>> {
    decrypt_mapping(
        server.encrypted_headers.as_deref(),
        &headers_aad(server.id),
        keyring,
    )
}

/// Расшифровывает переменные окружения stdio MCP-сервера.
pub fn decrypt_server_env(
    server: &McpServer,
    keyring: &CryptoKeyring,
) -> Result<BTreeMap<String, String>> {
    decrypt_mapping(
        server.encrypted_env.as_deref(),
        &env_aad(server.id),
        keyring,
    )
}

fn validate_transport(transport: &str) -> Result<()> {
    if !MCP_TRANSPORTS.contains(&transport) {
        return Err(AppError::validation(format!(
            "Неподдерживаемый транспорт MCP '{transport}': допустимы {}",
            MCP_TRANSPORTS.join(", ")
        )));
    }
    Ok(())
}

fn validate_network_mode(mode: &str) -> Result<()> {
    if !MCP_NETWORK_MODES.contains(&mode) {
        return Err(AppError::validation(format!(
            "Недопустимый сетевой режим MCP '{mode}': допустимы {}",
            MCP_NETWORK_MODES.join(", ")
        )));
    }
    Ok(())
}

fn validate_approval(requires_approval: bool) -> Result<()> {
    if !requires_approval {
        return Err(AppError::validation(
            "MCP-серверы обязаны иметь requires_approval=true (политика настраивается per-tool)",
        ));
    }
    Ok(())
}

fn validate_target_syntax(
    transport: &str,
    url: Option<&str>,
    command: Option<&str>,
    settings: &Settings,
) -> Result<(Option<String>, Option<String>)> {
    if transport == MCP_TRANSPORT_HTTP {
        let raw_url = url
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| AppError::validation("Для HTTP MCP-сервера требуется url"))?;
        let normalized =
            validate_mcp_url_syntax(raw_url, settings.agent_allow_private_provider_urls)?;
        return Ok((Some(normalized), None));
    }
    let raw_cmd = command
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| AppError::validation("Для stdio MCP-сервера требуется command"))?;
    Ok((None, Some(raw_cmd.to_string())))
}

// --- CRUD `mcp_servers` ---

/// Возвращает список MCP-серверов проекта, отсортированный по имени.
pub async fn list_mcp_servers(conn: &mut PgConnection, project_id: Uuid) -> Result<Vec<McpServer>> {
    let sql = format!(
        "SELECT {MCP_SERVER_COLUMNS} FROM mcp_servers WHERE project_id = $1 ORDER BY name ASC"
    );
    let rows = sqlx::query_as::<_, McpServer>(&sql)
        .bind(project_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Возвращает MCP-сервер проекта по идентификатору или `NotFound`.
pub async fn get_mcp_server(
    conn: &mut PgConnection,
    project_id: Uuid,
    server_id: Uuid,
) -> Result<McpServer> {
    let sql =
        format!("SELECT {MCP_SERVER_COLUMNS} FROM mcp_servers WHERE id = $1 AND project_id = $2");
    sqlx::query_as::<_, McpServer>(&sql)
        .bind(server_id)
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("MCP-сервер не найден"))
}

/// Создаёт MCP-сервер проекта с SSRF-проверкой, шифрованием секретов и публикацией события.
pub async fn create_mcp_server(
    conn: &mut PgConnection,
    settings: &Settings,
    keyring: &CryptoKeyring,
    workspace_id: Uuid,
    project_id: Uuid,
    input: CreateMcpServerInput,
) -> Result<McpServer> {
    let name = input.name.trim();
    if name.is_empty() {
        return Err(AppError::validation(
            "Название MCP-сервера не может быть пустым",
        ));
    }
    validate_transport(&input.transport)?;
    let network_mode = if input.network_mode.is_empty() {
        MCP_NETWORK_NONE.to_string()
    } else {
        input.network_mode
    };
    validate_network_mode(&network_mode)?;
    validate_approval(input.requires_approval)?;
    validate_header_names(&input.headers)?;
    validate_env_names(&input.env)?;

    let (norm_url, norm_cmd) = validate_target_syntax(
        &input.transport,
        input.url.as_deref(),
        input.command.as_deref(),
        settings,
    )?;
    let clean_image = validate_mcp_image(input.image.as_deref())?;

    let id = Uuid::new_v4();
    let enc_headers = encrypt_mapping(&input.headers, &headers_aad(id), keyring)?;
    let enc_env = encrypt_mapping(&input.env, &env_aad(id), keyring)?;
    let header_names: Vec<String> = input.headers.keys().cloned().collect();
    let env_names: Vec<String> = input.env.keys().cloned().collect();
    let allowed_domains: Vec<String> = input
        .allowed_domains
        .into_iter()
        .map(|d| d.trim().to_ascii_lowercase())
        .filter(|d| !d.is_empty())
        .collect();
    let timeout = input
        .timeout_seconds
        .unwrap_or(settings.mcp_timeout_seconds as i32)
        .clamp(1, 300);
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO mcp_servers \
         (id, project_id, name, transport, url, command, args, image, network_mode, \
          allowed_domains, encrypted_headers, encrypted_env, header_names, env_names, \
          enabled, requires_approval, timeout_seconds, discovered_tools, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20) \
         RETURNING {MCP_SERVER_COLUMNS}"
    );
    let row = sqlx::query_as::<_, McpServer>(&sql)
        .bind(id)
        .bind(project_id)
        .bind(name)
        .bind(&input.transport)
        .bind(&norm_url)
        .bind(&norm_cmd)
        .bind(sqlx::types::Json(&input.args))
        .bind(&clean_image)
        .bind(&network_mode)
        .bind(sqlx::types::Json(&allowed_domains))
        .bind(&enc_headers)
        .bind(&enc_env)
        .bind(sqlx::types::Json(&header_names))
        .bind(sqlx::types::Json(&env_names))
        .bind(input.enabled)
        .bind(true)
        .bind(timeout)
        .bind(sqlx::types::Json(Vec::<Value>::new()))
        .bind(now)
        .bind(now)
        .fetch_one(&mut *conn)
        .await
        .map_err(map_mcp_unique_error)?;

    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_MCP_SERVER_CREATED,
            format!("mcp_server:{}:created", row.id),
            json!({
                "entity_id": row.id.to_string(),
                "project_id": project_id.to_string(),
                "name": row.name,
                "transport": row.transport,
                "enabled": row.enabled,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id),
    )
    .await?;

    Ok(row)
}

/// Обновляет MCP-сервер проекта, повторно проверяя SSRF, заголовки и env.
pub async fn update_mcp_server(
    conn: &mut PgConnection,
    settings: &Settings,
    keyring: &CryptoKeyring,
    workspace_id: Uuid,
    project_id: Uuid,
    server_id: Uuid,
    input: UpdateMcpServerInput,
) -> Result<(McpServer, Vec<String>)> {
    let current = get_mcp_server(conn, project_id, server_id).await?;
    if let Some(req_app) = input.requires_approval {
        validate_approval(req_app)?;
    }
    let next_transport = input
        .transport
        .as_deref()
        .unwrap_or(&current.transport)
        .to_string();
    validate_transport(&next_transport)?;
    if let Some(nm) = input.network_mode.as_deref() {
        validate_network_mode(nm)?;
    }

    let raw_url = input.url.as_deref().or(current.url.as_deref());
    let raw_cmd = input.command.as_deref().or(current.command.as_deref());
    let (next_url, next_cmd) =
        if input.transport.is_some() || input.url.is_some() || input.command.is_some() {
            validate_target_syntax(&next_transport, raw_url, raw_cmd, settings)?
        } else {
            (current.url.clone(), current.command.clone())
        };

    let mut changed: Vec<String> = Vec::new();
    let next_name = match input.name {
        Some(n) => {
            let trimmed = n.trim().to_string();
            if trimmed.is_empty() {
                return Err(AppError::validation(
                    "Название MCP-сервера не может быть пустым",
                ));
            }
            if trimmed != current.name {
                changed.push("name".to_string());
            }
            trimmed
        }
        None => current.name.clone(),
    };
    if next_transport != current.transport {
        changed.push("transport".to_string());
    }
    if next_url != current.url {
        changed.push("url".to_string());
    }
    if next_cmd != current.command {
        changed.push("command".to_string());
    }
    let next_args = match input.args {
        Some(a) => {
            if a != current.args {
                changed.push("args".to_string());
            }
            a
        }
        None => current.args.clone(),
    };
    let next_image = match input.image {
        Some(img) => {
            let clean_opt = validate_mcp_image(Some(&img))?;
            if clean_opt != current.image {
                changed.push("image".to_string());
            }
            clean_opt
        }
        None => current.image.clone(),
    };
    let next_network_mode = match input.network_mode {
        Some(nm) => {
            if nm != current.network_mode {
                changed.push("network_mode".to_string());
            }
            nm
        }
        None => current.network_mode.clone(),
    };
    let next_domains = match input.allowed_domains {
        Some(doms) => {
            let clean: Vec<String> = doms
                .into_iter()
                .map(|d| d.trim().to_ascii_lowercase())
                .filter(|d| !d.is_empty())
                .collect();
            if clean != current.allowed_domains {
                changed.push("allowed_domains".to_string());
            }
            clean
        }
        None => current.allowed_domains.clone(),
    };
    let (next_enc_headers, next_header_names) = match input.headers {
        Some(hmap) => {
            validate_header_names(&hmap)?;
            changed.push("headers".to_string());
            let enc = encrypt_mapping(&hmap, &headers_aad(current.id), keyring)?;
            let names: Vec<String> = hmap.keys().cloned().collect();
            (enc, names)
        }
        None => (
            current.encrypted_headers.clone(),
            current.header_names.clone(),
        ),
    };
    let (next_enc_env, next_env_names) = match input.env {
        Some(emap) => {
            validate_env_names(&emap)?;
            changed.push("env".to_string());
            let enc = encrypt_mapping(&emap, &env_aad(current.id), keyring)?;
            let names: Vec<String> = emap.keys().cloned().collect();
            (enc, names)
        }
        None => (current.encrypted_env.clone(), current.env_names.clone()),
    };
    let next_enabled = match input.enabled {
        Some(e) => {
            if e != current.enabled {
                changed.push("enabled".to_string());
            }
            e
        }
        None => current.enabled,
    };
    let next_timeout = match input.timeout_seconds {
        Some(t) => {
            let clamped = t.clamp(1, 300);
            if clamped != current.timeout_seconds {
                changed.push("timeout_seconds".to_string());
            }
            clamped
        }
        None => current.timeout_seconds,
    };

    if changed.is_empty() {
        return Ok((current, changed));
    }

    let sql = format!(
        "UPDATE mcp_servers \
         SET name = $1, transport = $2, url = $3, command = $4, args = $5, image = $6, \
             network_mode = $7, allowed_domains = $8, encrypted_headers = $9, encrypted_env = $10, \
             header_names = $11, env_names = $12, enabled = $13, timeout_seconds = $14, \
             updated_at = $15 \
         WHERE id = $16 \
         RETURNING {MCP_SERVER_COLUMNS}"
    );
    let updated = sqlx::query_as::<_, McpServer>(&sql)
        .bind(&next_name)
        .bind(&next_transport)
        .bind(&next_url)
        .bind(&next_cmd)
        .bind(sqlx::types::Json(&next_args))
        .bind(&next_image)
        .bind(&next_network_mode)
        .bind(sqlx::types::Json(&next_domains))
        .bind(&next_enc_headers)
        .bind(&next_enc_env)
        .bind(sqlx::types::Json(&next_header_names))
        .bind(sqlx::types::Json(&next_env_names))
        .bind(next_enabled)
        .bind(next_timeout)
        .bind(Utc::now())
        .bind(current.id)
        .fetch_one(&mut *conn)
        .await
        .map_err(map_mcp_unique_error)?;

    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_MCP_SERVER_UPDATED,
            format!("mcp_server:{}:updated:{}", updated.id, Uuid::new_v4()),
            json!({
                "entity_id": updated.id.to_string(),
                "project_id": project_id.to_string(),
                "name": updated.name,
                "changed_fields": changed,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id),
    )
    .await?;

    Ok((updated, changed))
}

/// Удаляет MCP-сервер проекта и публикует `mcp.server_deleted`.
pub async fn delete_mcp_server(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    server_id: Uuid,
) -> Result<()> {
    let server = get_mcp_server(conn, project_id, server_id).await?;
    sqlx::query("DELETE FROM mcp_servers WHERE id = $1")
        .bind(server.id)
        .execute(&mut *conn)
        .await?;
    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_MCP_SERVER_DELETED,
            format!("mcp_server:{}:deleted", server.id),
            json!({
                "entity_id": server.id.to_string(),
                "project_id": project_id.to_string(),
                "name": server.name,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id),
    )
    .await?;
    Ok(())
}

/// Сохраняет кэш обнаруженных тулзов в `mcp_servers.discovered_tools`.
pub async fn save_discovered_tools(
    conn: &mut PgConnection,
    server_id: Uuid,
    descriptors: &[McpToolDescriptor],
) -> Result<()> {
    let raw: Vec<Value> = descriptors
        .iter()
        .filter_map(|d| serde_json::to_value(d).ok())
        .collect();
    sqlx::query("UPDATE mcp_servers SET discovered_tools = $1, updated_at = $2 WHERE id = $3")
        .bind(sqlx::types::Json(raw))
        .bind(Utc::now())
        .bind(server_id)
        .execute(&mut *conn)
        .await?;
    Ok(())
}

fn map_mcp_unique_error(err: sqlx::Error) -> AppError {
    if let sqlx::Error::Database(db_err) = &err
        && db_err.code().as_deref() == Some("23505")
    {
        return AppError::conflict("MCP-сервер с таким названием уже есть в проекте");
    }
    AppError::from(err)
}

// --- Транспорты MCP (`HttpMcpTransport`, `StdioMcpTransport`) ---

/// Контракт транспорта JSON-RPC 2.0 MCP.
#[async_trait]
pub trait McpTransport: Send + Sync {
    /// Выполняет JSON-RPC запрос и возвращает объект `result`.
    async fn request(&self, method: &str, params: Option<Value>) -> Result<Value>;
    /// Отправляет JSON-RPC уведомление без ожидания ответа.
    async fn notify(&self, method: &str, params: Option<Value>) -> Result<()>;
    /// Освобождает ресурсы транспорта (`DELETE` сессии или остановка контейнера).
    async fn close(&self);
}

struct HttpTransportState {
    session_id: Option<String>,
    request_id: u64,
}

/// Потоковый HTTP/SSE транспорт MCP `2025-03-26` с DNS-pinned SSRF и `Mcp-Session-Id`.
pub struct HttpMcpTransport {
    url: String,
    headers: BTreeMap<String, String>,
    timeout: Duration,
    max_response_bytes: usize,
    client: reqwest::Client,
    state: Mutex<HttpTransportState>,
}

impl HttpMcpTransport {
    /// Создаёт HTTP-транспорт MCP, предварительно проверяя URL на SSRF и фиксируя DNS.
    pub async fn connect(
        url: &str,
        headers: BTreeMap<String, String>,
        timeout_seconds: u64,
        allow_private: bool,
    ) -> Result<Self> {
        validate_header_names(&headers)?;
        let validated = validate_and_resolve_provider_url(url, allow_private)
            .await
            .map_err(|err| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_UNAVAILABLE,
                    err.message,
                )
            })?;
        let timeout = Duration::from_secs(timeout_seconds.max(1));
        let timeouts = ProviderHttpTimeouts {
            connect: timeout.min(Duration::from_secs(15)),
            read: timeout,
            write: timeout,
        };
        let client = build_pinned_http_client(&validated.host, &validated.addrs, None, timeouts)
            .await
            .map_err(|err| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_UNAVAILABLE,
                    err.message,
                )
            })?;
        Ok(Self {
            url: validated.normalized,
            headers,
            timeout,
            max_response_bytes: MAX_HTTP_RESPONSE_BYTES,
            client,
            state: Mutex::new(HttpTransportState {
                session_id: None,
                request_id: 0,
            }),
        })
    }

    fn build_request_headers(&self, session_id: Option<&str>) -> Result<HeaderMap> {
        let mut map = HeaderMap::new();
        map.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        map.insert(
            ACCEPT,
            HeaderValue::from_static("application/json, text/event-stream"),
        );
        for (k, v) in &self.headers {
            let lower = k.to_ascii_lowercase();
            if FORBIDDEN_HTTP_HEADERS.contains(&lower.as_str()) {
                continue;
            }
            let hname = HeaderName::from_bytes(k.as_bytes()).map_err(|_| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "Некорректный заголовок MCP",
                )
            })?;
            let hval = HeaderValue::from_str(v).map_err(|_| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "Некорректное значение заголовка MCP",
                )
            })?;
            map.insert(hname, hval);
        }
        if let Some(sid) = session_id {
            let hval = HeaderValue::from_str(sid).map_err(|_| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "Некорректный Mcp-Session-Id",
                )
            })?;
            map.insert(HeaderName::from_static("mcp-session-id"), hval);
        }
        Ok(map)
    }

    async fn send_rpc(
        &self,
        method: &str,
        params: Option<Value>,
        request_id: Option<u64>,
    ) -> Result<Option<Value>> {
        let mut body = Map::new();
        body.insert(
            "jsonrpc".to_string(),
            Value::String(JSONRPC_VERSION.to_string()),
        );
        body.insert("method".to_string(), Value::String(method.to_string()));
        if let Some(p) = params {
            body.insert("params".to_string(), p);
        }
        if let Some(id) = request_id {
            body.insert("id".to_string(), json!(id));
        }

        let current_sid = self.state.lock().await.session_id.clone();
        let headers = self.build_request_headers(current_sid.as_deref())?;

        let resp = tokio::time::timeout(
            self.timeout,
            self.client
                .post(&self.url)
                .headers(headers)
                .json(&Value::Object(body))
                .send(),
        )
        .await
        .map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_TIMEOUT,
                "MCP-сервер не ответил за отведённое время",
            )
        })?
        .map_err(|err| {
            if err.is_timeout() {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_TIMEOUT,
                    "MCP-сервер не ответил за отведённое время",
                )
            } else {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_UNAVAILABLE,
                    "MCP-сервер недоступен",
                )
            }
        })?;

        let status = resp.status();
        if status.as_u16() >= 400 {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                format!("MCP-сервер ответил статусом {}", status.as_u16()),
            ));
        }
        if let Some(sid) = resp
            .headers()
            .get(MCP_SESSION_HEADER)
            .and_then(|v| v.to_str().ok())
            .filter(|s| !s.is_empty())
        {
            self.state.lock().await.session_id = Some(sid.to_string());
        }
        let Some(expected_id) = request_id else {
            return Ok(None);
        };
        if status.as_u16() == 202 {
            return Ok(None);
        }

        let content_type = resp
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_ascii_lowercase();

        if content_type.contains("text/event-stream") {
            let payload = read_sse_rpc_response(resp, expected_id, self.max_response_bytes).await?;
            return Ok(Some(payload));
        }

        let raw = read_bounded_bytes(resp, self.max_response_bytes).await?;
        let parsed: Value = serde_json::from_slice(&raw).map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                "MCP-сервер вернул некорректный JSON",
            )
        })?;
        if !parsed.is_object() {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                "MCP-сервер вернул ответ не в формате JSON-RPC",
            ));
        }
        Ok(Some(parsed))
    }
}

#[async_trait]
impl McpTransport for HttpMcpTransport {
    async fn request(&self, method: &str, params: Option<Value>) -> Result<Value> {
        let req_id = {
            let mut st = self.state.lock().await;
            st.request_id += 1;
            st.request_id
        };
        let payload = self
            .send_rpc(method, params, Some(req_id))
            .await?
            .ok_or_else(|| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "Ответ MCP-сервера не содержит сообщения JSON-RPC",
                )
            })?;
        extract_rpc_result(&payload)
    }

    async fn notify(&self, method: &str, params: Option<Value>) -> Result<()> {
        let _ = self.send_rpc(method, params, None).await?;
        Ok(())
    }

    async fn close(&self) {
        let sid = self.state.lock().await.session_id.take();
        if let Some(session_id) = sid
            && let Ok(headers) = self.build_request_headers(Some(&session_id))
        {
            let _ = tokio::time::timeout(
                Duration::from_secs(5),
                self.client.delete(&self.url).headers(headers).send(),
            )
            .await;
        }
    }
}

async fn read_bounded_bytes(resp: reqwest::Response, max_bytes: usize) -> Result<Vec<u8>> {
    let mut buf = Vec::new();
    let mut stream = resp.bytes_stream();
    while let Some(chunk_res) = stream.next().await {
        let chunk = chunk_res.map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Обрыв потока MCP",
            )
        })?;
        if buf.len().saturating_add(chunk.len()) > max_bytes {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                format!("Ответ MCP-сервера превысил лимит {max_bytes} байт"),
            ));
        }
        buf.extend_from_slice(&chunk);
    }
    Ok(buf)
}

async fn read_sse_rpc_response(
    resp: reqwest::Response,
    expected_id: u64,
    max_bytes: usize,
) -> Result<Value> {
    let mut parser = SseParser::default();
    let mut total_bytes = 0usize;
    let mut last_payload: Option<Value> = None;
    let mut stream = resp.bytes_stream();

    while let Some(chunk_res) = stream.next().await {
        let chunk = chunk_res.map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Обрыв SSE MCP",
            )
        })?;
        total_bytes = total_bytes.saturating_add(chunk.len());
        if total_bytes > max_bytes {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                format!("SSE-ответ MCP-сервера превысил лимит {max_bytes} байт"),
            ));
        }
        let frames = parser.push(&chunk).map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_ERROR,
                "Некорректный SSE-поток MCP",
            )
        })?;
        for frame in frames {
            if let Ok(val) = serde_json::from_str::<Value>(&frame.data)
                && val.is_object()
            {
                if val.get("id").and_then(Value::as_u64) == Some(expected_id) {
                    return Ok(val);
                }
                last_payload = Some(val);
            }
        }
    }
    if let Ok(tail_frames) = parser.finish() {
        for frame in tail_frames {
            if let Ok(val) = serde_json::from_str::<Value>(&frame.data)
                && val.is_object()
            {
                if val.get("id").and_then(Value::as_u64) == Some(expected_id) {
                    return Ok(val);
                }
                last_payload = Some(val);
            }
        }
    }
    last_payload.ok_or_else(|| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            "SSE-ответ MCP-сервера не содержит сообщения JSON-RPC",
        )
    })
}

fn extract_rpc_result(payload: &Value) -> Result<Value> {
    if let Some(err) = payload.get("error") {
        let msg = err
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("MCP-сервер вернул ошибку");
        return Err(AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            msg,
        ));
    }
    let Some(res) = payload.get("result") else {
        return Err(AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            "Ответ MCP-сервера не содержит поля result",
        ));
    };
    if !res.is_object() {
        return Err(AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            "Поле result ответа MCP-сервера не является объектом",
        ));
    }
    Ok(res.clone())
}

// --- Изолированный контейнерный `StdioMcpTransport` ---

struct StdioProcessState {
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    stdout: Option<BufReader<ChildStdout>>,
    request_id: u64,
    started: bool,
}

/// Изолированный эфемерный контейнерный stdio-транспорт MCP (`berry-mcp-...`).
///
/// Запускает контейнер с `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`,
/// `--ipc private`, `--user <mcp_uid>:<mcp_uid>` (UID 0 запрещён), рабочим tmpfs `/srv/mcp`
/// (`mode=0700`) и передачей секретов через stdin в `/srv/mcp/env` (`chmod 600`).
pub struct StdioMcpTransport {
    docker: Arc<DockerCli>,
    container_name: String,
    timeout: Duration,
    state: Mutex<StdioProcessState>,
}

impl StdioMcpTransport {
    /// Запускает изолированный контейнер stdio MCP-сервера, записывает секреты и открывает канал.
    pub async fn launch(
        server: &McpServer,
        env_map: BTreeMap<String, String>,
        docker: Arc<DockerCli>,
        settings: &Settings,
    ) -> Result<Self> {
        let uid = settings.sandbox_mcp_uid;
        if uid == 0 {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Запуск stdio MCP-сервера от root (UID 0) запрещён",
            ));
        }
        validate_env_names(&env_map)?;
        let mut parts = split_shell_words(server.command.as_deref().unwrap_or(""))?;
        parts.extend(server.args.iter().cloned());
        if parts.is_empty() {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Команда stdio-сервера MCP не задана",
            ));
        }

        let mut effective_env = env_map;
        let network = if server.network_mode == MCP_NETWORK_EGRESS_PROXY {
            let proxy_url = settings
                .sandbox_egress_proxy_url
                .as_deref()
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    AppError::new(
                        reqwest::StatusCode::BAD_GATEWAY,
                        MCP_UNAVAILABLE,
                        "Режим egress_proxy требует настроенный BERRY_SANDBOX_EGRESS_PROXY_URL",
                    )
                })?;
            let policy_secret = resolve_egress_policy_secret(settings);
            for (k, v) in proxy_env_with_domains(
                proxy_url,
                "",
                &server.allowed_domains,
                policy_secret.as_deref(),
            )? {
                effective_env.insert(k, v);
            }
            settings.sandbox_egress_network.clone()
        } else {
            "none".to_string()
        };

        let validated_server_image = validate_mcp_image(server.image.as_deref())?;
        let image = validated_server_image
            .as_deref()
            .unwrap_or(&settings.sandbox_image);
        let id_hex = server.id.simple().to_string();
        let rnd_hex = Uuid::new_v4().simple().to_string();
        let container_name = format!("{MCP_CONTAINER_PREFIX}{}-{}", &id_hex[..8], &rnd_hex[..8]);
        let user_spec = format!("{uid}:{uid}");
        let run_args = vec![
            "run".to_string(),
            "-d".to_string(),
            "--name".to_string(),
            container_name.clone(),
            "--network".to_string(),
            network,
            "--read-only".to_string(),
            "--cap-drop".to_string(),
            "ALL".to_string(),
            "--security-opt".to_string(),
            "no-new-privileges".to_string(),
            "--ipc".to_string(),
            "private".to_string(),
            "--ulimit".to_string(),
            "nofile=512:512".to_string(),
            "--memory".to_string(),
            "512m".to_string(),
            "--cpus".to_string(),
            "0.5".to_string(),
            "--pids-limit".to_string(),
            "128".to_string(),
            "--user".to_string(),
            user_spec.clone(),
            "--tmpfs".to_string(),
            "/tmp:rw,noexec,nosuid,size=64m".to_string(),
            "--tmpfs".to_string(),
            format!(
                "{MCP_ISOLATED_WORKDIR}:rw,noexec,nosuid,uid={uid},gid={uid},mode=0700,size=16m"
            ),
            "--workdir".to_string(),
            MCP_ISOLATED_WORKDIR.to_string(),
            "--label".to_string(),
            format!("{MANAGED_LABEL}=true"),
            "--label".to_string(),
            format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_MCP_STDIO}"),
            "--label".to_string(),
            format!("berry.mcp_server_id={}", server.id),
            image.to_string(),
            "sh".to_string(),
            "-c".to_string(),
            "while true; do sleep 3600; done".to_string(),
        ];

        let run_out = docker
            .run_docker(&run_args, None, Duration::from_secs(30))
            .await
            .map_err(|_| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_UNAVAILABLE,
                    "Не удалось запустить изолированный контейнер stdio MCP",
                )
            })?;
        if !run_out.success() {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Не удалось запустить изолированный контейнер stdio MCP",
            ));
        }

        // Записываем секреты через stdin в `/srv/mcp/env` с правами 0600 (никогда в CLI-аргументах).
        let env_file = format!("{MCP_ISOLATED_WORKDIR}/env");
        let mut env_payload = String::new();
        for (k, v) in &effective_env {
            env_payload.push_str(k);
            env_payload.push('=');
            env_payload.push_str(&posix_shell_quote(v));
            env_payload.push('\n');
        }
        let write_args = vec![
            "exec".to_string(),
            "-i".to_string(),
            "--user".to_string(),
            user_spec.clone(),
            container_name.clone(),
            "sh".to_string(),
            "-c".to_string(),
            format!("umask 077; cat > {env_file} && chmod 600 {env_file}"),
        ];
        let write_res = docker
            .run_docker(
                &write_args,
                Some(env_payload.as_bytes()),
                Duration::from_secs(15),
            )
            .await;
        if !matches!(write_res, Ok(ref out) if out.success()) {
            let _ = docker.stop_container(&container_name).await;
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Не удалось записать секреты в контейнер stdio MCP",
            ));
        }

        let inner = build_stdio_exec_command(&env_file, &parts);
        let exec_args = vec![
            "exec".to_string(),
            "-i".to_string(),
            "--user".to_string(),
            user_spec,
            container_name.clone(),
            "sh".to_string(),
            "-c".to_string(),
            inner,
        ];
        let mut child = match docker.spawn_docker(&exec_args) {
            Ok(c) => c,
            Err(_) => {
                let _ = docker.stop_container(&container_name).await;
                return Err(AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_UNAVAILABLE,
                    "Не удалось запустить процесс stdio MCP",
                ));
            }
        };
        let stdin = child.stdin.take();
        let stdout = child.stdout.take().map(BufReader::new);
        Ok(Self {
            docker,
            container_name,
            timeout: Duration::from_secs(server.timeout_seconds.max(1) as u64),
            state: Mutex::new(StdioProcessState {
                child: Some(child),
                stdin,
                stdout,
                request_id: 0,
                started: true,
            }),
        })
    }

    /// Имя запущенного эфемерного контейнера stdio MCP.
    pub fn container_name(&self) -> &str {
        &self.container_name
    }
}

fn build_stdio_exec_command(env_file: &str, parts: &[String]) -> String {
    let cmd_line = parts
        .iter()
        .map(|p| posix_shell_quote(p))
        .collect::<Vec<_>>()
        .join(" ");
    format!("set -a; . {env_file}; set +a; rm -f {env_file}; exec {cmd_line}")
}

#[async_trait]
impl McpTransport for StdioMcpTransport {
    async fn request(&self, method: &str, params: Option<Value>) -> Result<Value> {
        let mut st = self.state.lock().await;
        st.request_id += 1;
        let req_id = st.request_id;
        let msg = json!({
            "jsonrpc": JSONRPC_VERSION,
            "id": req_id,
            "method": method,
            "params": params.unwrap_or_else(|| json!({})),
        });
        write_json_line(&mut st.stdin, &msg, self.timeout).await?;

        let deadline = tokio::time::Instant::now() + self.timeout;
        loop {
            let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
            if remaining.is_zero() {
                return Err(AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_TIMEOUT,
                    "MCP-сервер не ответил за отведённое время",
                ));
            }
            let line = read_json_line(&mut st.stdout, remaining).await?;
            let parsed: Value = serde_json::from_str(&line).map_err(|_| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "MCP-сервер вернул сообщение не в формате JSON-RPC",
                )
            })?;
            if !parsed.is_object() {
                return Err(AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "MCP-сервер вернул сообщение не в формате JSON-RPC",
                ));
            }
            // Пропускаем серверные уведомления и чужие id.
            if parsed.get("id").and_then(Value::as_u64) != Some(req_id) {
                continue;
            }
            return extract_rpc_result(&parsed);
        }
    }

    async fn notify(&self, method: &str, params: Option<Value>) -> Result<()> {
        let mut st = self.state.lock().await;
        let msg = json!({
            "jsonrpc": JSONRPC_VERSION,
            "method": method,
            "params": params.unwrap_or_else(|| json!({})),
        });
        write_json_line(&mut st.stdin, &msg, self.timeout).await
    }

    async fn close(&self) {
        let (child, started) = {
            let mut st = self.state.lock().await;
            st.stdin.take();
            st.stdout.take();
            let started = st.started;
            st.started = false;
            (st.child.take(), started)
        };
        if let Some(mut c) = child {
            let _ = c.start_kill();
            let _ = tokio::time::timeout(Duration::from_secs(5), c.wait()).await;
        }
        if started {
            let _ = self.docker.stop_container(&self.container_name).await;
        }
    }
}

async fn write_json_line(
    stdin_opt: &mut Option<ChildStdin>,
    msg: &Value,
    timeout: Duration,
) -> Result<()> {
    let stdin = stdin_opt.as_mut().ok_or_else(|| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_UNAVAILABLE,
            "Процесс stdio MCP не принимает ввод",
        )
    })?;
    let mut line = serde_json::to_string(msg).map_err(|_| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            "Ошибка сериализации JSON-RPC",
        )
    })?;
    line.push('\n');
    tokio::time::timeout(timeout, async {
        stdin.write_all(line.as_bytes()).await?;
        stdin.flush().await
    })
    .await
    .map_err(|_| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_TIMEOUT,
            "MCP-сервер не принял сообщение за отведённое время",
        )
    })?
    .map_err(|_| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_UNAVAILABLE,
            "Ошибка записи в stdio MCP",
        )
    })
}

async fn read_json_line(
    stdout_opt: &mut Option<BufReader<ChildStdout>>,
    timeout: Duration,
) -> Result<String> {
    let stdout = stdout_opt.as_mut().ok_or_else(|| {
        AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_UNAVAILABLE,
            "Процесс stdio MCP не отдаёт вывод",
        )
    })?;
    let mut buf = String::new();
    let n = tokio::time::timeout(timeout, stdout.read_line(&mut buf))
        .await
        .map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_TIMEOUT,
                "MCP-сервер не ответил за отведённое время",
            )
        })?
        .map_err(|_| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "Ошибка чтения stdout MCP",
            )
        })?;
    if n == 0 {
        return Err(AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_UNAVAILABLE,
            "Процесс stdio MCP завершился",
        ));
    }
    Ok(buf.trim_end_matches(['\r', '\n']).to_string())
}

fn posix_shell_quote(s: &str) -> String {
    if s.is_empty() {
        return "''".to_string();
    }
    if s.bytes().all(|b| {
        b.is_ascii_alphanumeric()
            || matches!(
                b,
                b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-' | b'_'
            )
    }) {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

fn split_shell_words(input: &str) -> Result<Vec<String>> {
    let mut words = Vec::new();
    let mut current = String::new();
    let mut in_single = false;
    let mut in_double = false;
    let mut escaped = false;
    let mut has_token = false;

    for ch in input.chars() {
        if escaped {
            current.push(ch);
            escaped = false;
            has_token = true;
            continue;
        }
        if in_single {
            if ch == '\'' {
                in_single = false;
            } else {
                current.push(ch);
            }
            continue;
        }
        if in_double {
            match ch {
                '"' => in_double = false,
                '\\' => escaped = true,
                _ => current.push(ch),
            }
            continue;
        }
        match ch {
            '\\' => {
                escaped = true;
                has_token = true;
            }
            '\'' => {
                in_single = true;
                has_token = true;
            }
            '"' => {
                in_double = true;
                has_token = true;
            }
            c if c.is_whitespace() => {
                if has_token {
                    words.push(std::mem::take(&mut current));
                    has_token = false;
                }
            }
            _ => {
                current.push(ch);
                has_token = true;
            }
        }
    }
    if in_single || in_double || escaped {
        return Err(AppError::validation(
            "Команда stdio MCP содержит незакрытую кавычку или экранирование",
        ));
    }
    if has_token {
        words.push(current);
    }
    Ok(words)
}

// --- `McpClient` и `McpToolService` ---

/// Клиент MCP `2025-03-26`: инициализация, пагинированный `tools/list` и вызов `tools/call`.
pub struct McpClient {
    transport: Box<dyn McpTransport>,
    max_result_bytes: usize,
}

impl McpClient {
    /// Создаёт клиент поверх заданного транспорта.
    pub fn new(transport: Box<dyn McpTransport>, max_result_bytes: usize) -> Self {
        Self {
            transport,
            max_result_bytes,
        }
    }

    /// Инициализирует сессию MCP `2025-03-26` и отправляет `notifications/initialized`.
    pub async fn initialize(&self) -> Result<Value> {
        let res = self
            .transport
            .request(
                "initialize",
                Some(json!({
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": { "name": "berry", "version": "2.0.0" },
                })),
            )
            .await?;
        self.transport
            .notify("notifications/initialized", None)
            .await?;
        Ok(res)
    }

    /// Загружает все страницы `tools/list` (`nextCursor`, до 20 страниц) и санитизирует метаданные.
    ///
    /// Намеренно игнорирует `annotations.readOnlyHint`, чтобы сервер не мог обойти политику подтверждений.
    pub async fn list_tools(&self) -> Result<Vec<McpTool>> {
        let mut tools = Vec::new();
        let mut cursor: Option<String> = None;
        let mut seen_cursors = HashSet::new();

        for _ in 0..MAX_TOOLS_LIST_PAGES {
            let params = cursor.as_ref().map(|c| json!({ "cursor": c }));
            let res = self.transport.request("tools/list", params).await?;
            let raw_list = res.get("tools").and_then(Value::as_array).ok_or_else(|| {
                AppError::new(
                    reqwest::StatusCode::BAD_GATEWAY,
                    MCP_ERROR,
                    "Ответ MCP-сервера не содержит списка тулзов",
                )
            })?;
            for item in raw_list {
                let Some(name) = item
                    .get("name")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                else {
                    continue;
                };
                let description = item
                    .get("description")
                    .and_then(Value::as_str)
                    .map(sanitize_tool_description)
                    .unwrap_or_default();
                let input_schema = sanitize_tool_schema(item.get("inputSchema"));
                tools.push(McpTool {
                    name: name.to_string(),
                    description,
                    input_schema,
                });
            }
            let Some(next) = res
                .get("nextCursor")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            else {
                break;
            };
            if !seen_cursors.insert(next.to_string()) {
                break;
            }
            cursor = Some(next.to_string());
        }
        Ok(tools)
    }

    /// Вызывает тулз MCP-сервера и возвращает результат с маркером усечения.
    pub async fn call_tool(&self, name: &str, arguments: Value) -> ToolExecResult {
        match self
            .transport
            .request(
                "tools/call",
                Some(json!({ "name": name, "arguments": arguments })),
            )
            .await
        {
            Ok(res) => {
                let text = truncate_mcp_text(&result_to_text(&res), self.max_result_bytes);
                let is_err = res.get("isError").and_then(Value::as_bool).unwrap_or(false);
                if is_err {
                    ToolExecResult::error(MCP_ERROR, text)
                } else {
                    ToolExecResult::ok(text)
                }
            }
            Err(err) => ToolExecResult::error(err.code, err.message),
        }
    }

    /// Закрывает транспорт.
    pub async fn close(&self) {
        self.transport.close().await;
    }
}

/// Открывает и инициализирует `McpClient` для одного `McpServer`.
pub async fn open_mcp_client(
    server: &McpServer,
    keyring: &CryptoKeyring,
    docker: Arc<DockerCli>,
    settings: &Settings,
) -> Result<McpClient> {
    let transport: Box<dyn McpTransport> = if server.transport == MCP_TRANSPORT_HTTP {
        let url = server.url.as_deref().ok_or_else(|| {
            AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "URL HTTP MCP-сервера не задан",
            )
        })?;
        let headers = decrypt_server_headers(server, keyring)?;
        let http = HttpMcpTransport::connect(
            url,
            headers,
            server.timeout_seconds.max(1) as u64,
            settings.agent_allow_private_provider_urls,
        )
        .await?;
        Box::new(http)
    } else if server.transport == MCP_TRANSPORT_STDIO {
        let env = decrypt_server_env(server, keyring)?;
        let stdio = StdioMcpTransport::launch(server, env, docker, settings).await?;
        Box::new(stdio)
    } else {
        return Err(AppError::new(
            reqwest::StatusCode::BAD_GATEWAY,
            MCP_ERROR,
            format!("Неподдерживаемый транспорт MCP: {}", server.transport),
        ));
    };

    let client = McpClient::new(transport, settings.mcp_result_max_bytes);
    if let Err(err) = client.initialize().await {
        client.close().await;
        return Err(err);
    }
    Ok(client)
}

/// Проверяет подключение к MCP-серверу (вне транзакции БД) и возвращает обнаруженные тулзы.
pub async fn check_mcp_server(
    server: &McpServer,
    keyring: &CryptoKeyring,
    docker: Arc<DockerCli>,
    settings: &Settings,
) -> McpCheckResult {
    let client = match open_mcp_client(server, keyring, docker, settings).await {
        Ok(c) => c,
        Err(err) => {
            return McpCheckResult {
                ok: false,
                tools: Vec::new(),
                discovered_descriptors: Vec::new(),
                error_code: Some(err.code),
                message: Some(err.message),
            };
        }
    };
    let list_res = client.list_tools().await;
    client.close().await;
    match list_res {
        Ok(tools) => {
            let descriptors = serialize_discovered_tools(server, &tools);
            let pairs = tools.into_iter().map(|t| (t.name, t.description)).collect();
            McpCheckResult {
                ok: true,
                tools: pairs,
                discovered_descriptors: descriptors,
                error_code: None,
                message: None,
            }
        }
        Err(err) => McpCheckResult {
            ok: false,
            tools: Vec::new(),
            discovered_descriptors: Vec::new(),
            error_code: Some(err.code),
            message: Some(err.message),
        },
    }
}

/// Обнаруживает тулзы всех включённых MCP-серверов проекта в 3 фазы (без удержания транзакции БД)
/// и сохраняет обновлённые дескрипторы в `mcp_servers.discovered_tools`.
pub async fn discover_mcp_tools_detached(
    pool: &PgPool,
    project_id: Uuid,
    keyring: &CryptoKeyring,
    docker: Arc<DockerCli>,
    settings: &Settings,
) -> Result<Vec<ToolBinding>> {
    // Фаза 1: короткое чтение включённых серверов проекта.
    let servers: Vec<McpServer> = {
        let mut conn = pool.acquire().await?;
        list_mcp_servers(&mut conn, project_id)
            .await?
            .into_iter()
            .filter(|s| s.enabled)
            .collect()
    };

    // Фаза 2: сетевое / контейнерное обнаружение вне транзакции БД.
    let mut used = HashSet::new();
    let mut bindings = Vec::new();
    let mut discovered_updates: Vec<(Uuid, Vec<McpToolDescriptor>)> = Vec::new();

    for server in &servers {
        let client = match open_mcp_client(server, keyring, Arc::clone(&docker), settings).await {
            Ok(c) => c,
            Err(err) => {
                tracing::warn!(
                    server_id = %server.id,
                    server_name = %server.name,
                    code = %err.code,
                    "mcp.discover_failed"
                );
                // Фоллбэк на уже кэшированные дескрипторы, если есть.
                for desc in &server.discovered_tools {
                    if let Some(binding) = binding_from_cached_descriptor(server, desc, &mut used) {
                        bindings.push(binding);
                    }
                }
                continue;
            }
        };
        let list_res = client.list_tools().await;
        client.close().await;
        match list_res {
            Ok(tools) => {
                let descriptors = serialize_discovered_tools(server, &tools);
                discovered_updates.push((server.id, descriptors));
                for tool in &tools {
                    bindings.push(mcp_tool_binding(server, tool, &mut used));
                }
            }
            Err(err) => {
                tracing::warn!(
                    server_id = %server.id,
                    server_name = %server.name,
                    code = %err.code,
                    "mcp.list_tools_failed"
                );
            }
        }
    }

    // Фаза 3: короткая запись обновлённого кэша `discovered_tools`.
    if !discovered_updates.is_empty() {
        let mut tx = pool.begin().await?;
        for (sid, descs) in &discovered_updates {
            save_discovered_tools(&mut tx, *sid, descs).await?;
        }
        tx.commit().await?;
    }

    Ok(bindings)
}

fn binding_from_cached_descriptor(
    server: &McpServer,
    desc: &Value,
    used: &mut HashSet<String>,
) -> Option<ToolBinding> {
    let raw_mcp_name = desc
        .get("mcp_tool_name")
        .or_else(|| desc.get("name"))
        .and_then(Value::as_str)?
        .trim();
    if raw_mcp_name.is_empty() {
        return None;
    }
    let tool = McpTool {
        name: raw_mcp_name.to_string(),
        description: desc
            .get("description")
            .and_then(Value::as_str)
            .map(sanitize_tool_description)
            .unwrap_or_default(),
        input_schema: sanitize_tool_schema(desc.get("parameters")),
    };
    Some(mcp_tool_binding(server, &tool, used))
}

/// Сервис исполнения MCP-тулзов одного хода с кэшированием открытых клиентов.
pub struct McpToolService {
    pool: PgPool,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    docker: Arc<DockerCli>,
    clients: Mutex<HashMap<Uuid, (String, Arc<McpClient>)>>,
}

impl std::fmt::Debug for McpToolService {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("McpToolService").finish()
    }
}

impl McpToolService {
    /// Создаёт сервис исполнения MCP-тулзов для хода.
    pub fn new(
        pool: PgPool,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        docker: Arc<DockerCli>,
    ) -> Self {
        Self {
            pool,
            settings,
            keyring,
            docker,
            clients: Mutex::new(HashMap::new()),
        }
    }

    /// Выполняет вызов тулза указанного MCP-сервера с записью метрик `mcp_calls_total`.
    pub async fn call_tool(
        &self,
        ctx: &ToolExecContext,
        server_id: Uuid,
        mcp_tool_name: &str,
        arguments: Value,
    ) -> ToolExecResult {
        let started = Instant::now();
        let (transport_label, client) =
            match self.get_or_open_client(ctx.project_id, server_id).await {
                Ok(pair) => pair,
                Err(err) => {
                    metrics().inc_counter(
                        "mcp_calls_total",
                        &[("transport", "unknown"), ("result", "error")],
                    );
                    return ToolExecResult::error(err.code, err.message)
                        .with_mcp_server_id(server_id);
                }
            };

        let mut res = client.call_tool(mcp_tool_name, arguments).await;
        res.mcp_server_id = Some(server_id);
        let result_label = if res.is_error {
            if res.error_code.as_deref() == Some(MCP_TIMEOUT) {
                "timeout"
            } else {
                "error"
            }
        } else {
            "success"
        };
        let elapsed = started.elapsed().as_secs_f64();
        metrics().inc_counter(
            "mcp_calls_total",
            &[
                ("transport", transport_label.as_str()),
                ("result", result_label),
            ],
        );
        metrics().observe_histogram(
            "mcp_call_duration_seconds",
            &[("transport", transport_label.as_str())],
            elapsed,
        );
        res
    }

    async fn get_or_open_client(
        &self,
        project_id: Uuid,
        server_id: Uuid,
    ) -> Result<(String, Arc<McpClient>)> {
        {
            let guard = self.clients.lock().await;
            if let Some((tr, cli)) = guard.get(&server_id) {
                return Ok((tr.clone(), Arc::clone(cli)));
            }
        }
        let server = {
            let mut conn = self.pool.acquire().await?;
            get_mcp_server(&mut conn, project_id, server_id).await?
        };
        if !server.enabled {
            return Err(AppError::new(
                reqwest::StatusCode::BAD_GATEWAY,
                MCP_UNAVAILABLE,
                "MCP-сервер отключён",
            ));
        }
        let client = Arc::new(
            open_mcp_client(
                &server,
                &self.keyring,
                Arc::clone(&self.docker),
                &self.settings,
            )
            .await?,
        );
        let mut guard = self.clients.lock().await;
        if let Some((tr, existing)) = guard.get(&server_id) {
            let extra = Arc::clone(&client);
            tokio::spawn(async move { extra.close().await });
            return Ok((tr.clone(), Arc::clone(existing)));
        }
        guard.insert(server_id, (server.transport.clone(), Arc::clone(&client)));
        Ok((server.transport, client))
    }

    /// Закрывает все открытые MCP-клиенты и останавливает эфемерные stdio-контейнеры.
    pub async fn close(&self) {
        let drained: Vec<Arc<McpClient>> = {
            let mut guard = self.clients.lock().await;
            guard.drain().map(|(_, (_, cli))| cli).collect()
        };
        for cli in drained {
            cli.close().await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mcp_tool_namespacing_64_chars_and_dedup() {
        let mut used = HashSet::new();
        let n1 = build_mcp_tool_name("my server!", "search/docs", &mut used);
        assert_eq!(n1, "mcp__my_server___search_docs");
        let n2 = build_mcp_tool_name("my server!", "search/docs", &mut used);
        assert_eq!(n2, "mcp__my_server___search_docs_2");
        let n3 = build_mcp_tool_name("my server!", "search/docs", &mut used);
        assert_eq!(n3, "mcp__my_server___search_docs_3");

        let long_server = "s".repeat(40);
        let long_tool = "t".repeat(40);
        let l1 = build_mcp_tool_name(&long_server, &long_tool, &mut used);
        let l2 = build_mcp_tool_name(&long_server, &long_tool, &mut used);
        assert_eq!(l1.len(), TOOL_NAME_MAX_LENGTH);
        assert_eq!(l2.len(), TOOL_NAME_MAX_LENGTH);
        assert!(l2.ends_with("_2"));
        assert_ne!(l1, l2);
    }

    #[test]
    fn header_and_env_validation_blocks_hop_by_hop_and_crlf() {
        let mut ok = BTreeMap::new();
        ok.insert("Authorization".to_string(), "Bearer tok".to_string());
        ok.insert("X-Custom-Header".to_string(), "value".to_string());
        assert!(validate_header_names(&ok).is_ok());

        for forbidden in [
            "Host",
            "Proxy-Authorization",
            "Transfer-Encoding",
            "Mcp-Session-Id",
        ] {
            let mut bad = BTreeMap::new();
            bad.insert(forbidden.to_string(), "x".to_string());
            assert!(
                validate_header_names(&bad).is_err(),
                "{forbidden} must be rejected"
            );
        }

        let mut crlf = BTreeMap::new();
        crlf.insert("X-Test".to_string(), "val\r\nInjected: 1".to_string());
        assert!(validate_header_names(&crlf).is_err());

        let mut bad_env = BTreeMap::new();
        bad_env.insert("123_INVALID".to_string(), "x".to_string());
        assert!(validate_env_names(&bad_env).is_err());

        let mut good_env = BTreeMap::new();
        good_env.insert("API_TOKEN".to_string(), "secret".to_string());
        assert!(validate_env_names(&good_env).is_ok());
    }

    #[test]
    fn sanitization_and_truncation_behave_safely() {
        let desc = format!(
            "hello\x00world\x07 {}",
            "x".repeat(MAX_TOOL_DESCRIPTION_CHARS + 50)
        );
        let clean = sanitize_tool_description(&desc);
        assert!(!clean.contains('\x00'));
        assert!(clean.ends_with('…'));

        assert_eq!(
            sanitize_tool_schema(Some(&json!("not-object"))),
            json!({"type": "object"})
        );
        let huge =
            json!({ "type": "object", "description": "a".repeat(MAX_TOOL_SCHEMA_BYTES + 10) });
        assert_eq!(sanitize_tool_schema(Some(&huge)), json!({"type": "object"}));

        let text = result_to_text(&json!({
            "content": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}]
        }));
        assert_eq!(text, "line1\nline2");

        let truncated = truncate_mcp_text(&"абвг".repeat(50), 80);
        assert!(truncated.len() <= 80);
        assert!(truncated.contains("[... truncated"));
    }

    #[test]
    fn split_shell_words_handles_quotes_and_errors() {
        assert_eq!(
            split_shell_words(r#"npx -y "@modelcontextprotocol/server" 'my arg'"#).unwrap(),
            vec!["npx", "-y", "@modelcontextprotocol/server", "my arg"]
        );
        assert!(split_shell_words("npx 'unclosed").is_err());
    }

    #[test]
    fn mcp_image_validation_blocks_flag_injection_and_shell_chars() {
        assert_eq!(validate_mcp_image(None).unwrap(), None);
        assert_eq!(validate_mcp_image(Some("   ")).unwrap(), None);
        assert_eq!(
            validate_mcp_image(Some("ghcr.io/org/mcp-server:v1.2@sha256:abcdef0123"))
                .unwrap()
                .as_deref(),
            Some("ghcr.io/org/mcp-server:v1.2@sha256:abcdef0123")
        );
        assert!(validate_mcp_image(Some("--privileged")).is_err());
        assert!(validate_mcp_image(Some("-v=/:/host")).is_err());
        assert!(validate_mcp_image(Some("alpine; rm -rf /")).is_err());
        assert!(validate_mcp_image(Some("alpine latest")).is_err());
        assert!(validate_mcp_image(Some(&"a".repeat(256))).is_err());
    }

    #[test]
    fn header_and_env_maps_enforce_entry_and_value_size_limits() {
        let mut too_many_headers = BTreeMap::new();
        for idx in 0..=MAX_MCP_MAP_ENTRIES {
            too_many_headers.insert(format!("X-Header-{idx}"), "v".to_string());
        }
        assert!(validate_header_names(&too_many_headers).is_err());

        let mut huge_header = BTreeMap::new();
        huge_header.insert("X-Big".to_string(), "a".repeat(MAX_MCP_VALUE_BYTES + 1));
        assert!(validate_header_names(&huge_header).is_err());

        let mut too_many_env = BTreeMap::new();
        for idx in 0..=MAX_MCP_MAP_ENTRIES {
            too_many_env.insert(format!("VAR_{idx}"), "v".to_string());
        }
        assert!(validate_env_names(&too_many_env).is_err());

        let mut huge_env = BTreeMap::new();
        huge_env.insert("BIG_VAR".to_string(), "b".repeat(MAX_MCP_VALUE_BYTES + 1));
        assert!(validate_env_names(&huge_env).is_err());
    }

    #[test]
    fn stdio_exec_command_unlinks_env_file_before_exec() {
        let cmd = build_stdio_exec_command(
            "/srv/mcp/env",
            &[
                "npx".to_string(),
                "-y".to_string(),
                "@mcp/server".to_string(),
            ],
        );
        assert!(cmd.contains("set -a; . /srv/mcp/env; set +a; rm -f /srv/mcp/env; exec "));
    }

    #[tokio::test]
    async fn mcp_url_syntax_and_dns_reject_private_and_http_urls() {
        assert!(validate_mcp_url_syntax("https://mcp.example.com/rpc", false).is_ok());
        assert!(validate_mcp_url_syntax("http://mcp.example.com/rpc", false).is_err());
        assert!(validate_mcp_url_syntax("https://169.254.169.254/latest", false).is_err());
        assert!(validate_mcp_url_syntax("https://127.0.0.1/rpc", false).is_err());
        assert!(validate_mcp_url_syntax("https://localhost/rpc", false).is_err());

        let settings = Settings {
            agent_allow_private_provider_urls: false,
            ..Default::default()
        };
        assert!(
            validate_mcp_url_dns("https://127.0.0.1/rpc", &settings)
                .await
                .is_err()
        );
        assert!(
            validate_mcp_url_dns("https://169.254.169.254/rpc", &settings)
                .await
                .is_err()
        );
    }
}
