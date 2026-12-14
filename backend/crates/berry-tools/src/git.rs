//! Интеграция с git-репозиториями и pull request'ами проектов:
//! - CRUD `project_repositories` (AES-256-GCM шифрование токена и секрета вебхука с AAD, SSRF-проверки);
//! - CRUD `pull_requests` и фоновая синхронизация открытых PR (`sync_open_pull_requests`);
//! - DNS-pinned клиенты `GitHubProvider`, `GitLabProvider`, `GiteaProvider`;
//! - `GitToolService` для тулзов `git_status`, `git_diff`, `git_log`, `git_commit`, `git_push`, `git_open_pr`;
//! - проверка подписей вебхуков GitHub, GitLab, Gitea.

use std::collections::BTreeMap;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::{Arc, LazyLock};
use std::time::Duration;

use async_trait::async_trait;
use berry_agent::{
    ProviderHttpTimeouts, build_pinned_http_client, get_session_by_id,
    validate_and_resolve_provider_url,
};
use berry_core::redaction::redact_str_with_secrets;
use berry_core::{Actor, AppError, CryptoKeyring, Result, Settings, mask_secret, redact_str};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use hmac::{Hmac, Mac};
use regex::Regex;
use reqwest::header::{ACCEPT, AUTHORIZATION, CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::Sha256;
use sqlx::{PgConnection, PgPool};
use subtle::ConstantTimeEq;
use url::Url;
use uuid::Uuid;

use crate::contracts::{
    EVENT_GIT_PULL_REQUEST_OPENED, EVENT_GIT_PULL_REQUEST_UPDATED, EVENT_REPOSITORY_CONFIGURED,
    EVENT_REPOSITORY_REMOVED, EVENT_REPOSITORY_UPDATED, GIT_PROVIDER_GITEA, GIT_PROVIDER_GITHUB,
    GIT_PROVIDER_GITLAB, GIT_PROVIDERS, TaskGitHook, ToolExecContext, ToolExecResult,
};
use crate::egress_proxy::is_public_ip;
use crate::sandbox::git_mirror::{
    HostGitService, HostRepositoryConfig, has_dangerous_git_url_syntax, has_embedded_credentials,
    is_agent_owned_branch, is_local_url, is_protected_branch, repository_aad, session_branch,
    validate_branch_name, webhook_secret_aad,
};
use crate::sandbox::manager::SandboxManagerImpl;

type HmacSha256 = Hmac<Sha256>;

/// Версия REST API GitHub.
pub const GITHUB_API_VERSION: &str = "2022-11-28";
/// Таймаут HTTP-запросов к git-провайдерам (секунды).
pub const PROVIDER_TIMEOUT_SECONDS: u64 = 30;
/// Базовый URL GitHub API по умолчанию.
pub const DEFAULT_GITHUB_API_URL: &str = "https://api.github.com";
/// Базовый URL GitLab API v4 по умолчанию.
pub const DEFAULT_GITLAB_API_URL: &str = "https://gitlab.com/api/v4";
/// Базовый URL Gitea API v1 по умолчанию.
pub const DEFAULT_GITEA_API_URL: &str = "https://gitea.com/api/v1";
/// Статус открытого pull request.
pub const PULL_REQUEST_OPEN: &str = "open";
/// Число коммитов `git_log` по умолчанию.
pub const DEFAULT_LOG_LIMIT: usize = 20;
/// Максимальное число коммитов `git_log`.
pub const MAX_LOG_LIMIT: usize = 200;

static SLUG_SEGMENT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9_.-]+$").expect("slug segment regex"));

const REPOSITORY_COLUMNS: &str = "id, project_id, provider, api_base_url, url, default_branch, \
                                  encrypted_token, token_mask, webhook_secret_encrypted, \
                                  webhook_secret_mask, created_at, updated_at";

const PULL_REQUEST_COLUMNS: &str = "id, project_id, session_id, turn_id, task_id, provider, \
                                    repository, number, url, title, head_branch, base_branch, \
                                    status, ci_status, review_summary, created_at, updated_at";

/// Возвращает базовый API URL провайдера по умолчанию.
pub fn default_api_base_url(provider: &str) -> &'static str {
    match provider {
        GIT_PROVIDER_GITLAB => DEFAULT_GITLAB_API_URL,
        GIT_PROVIDER_GITEA => DEFAULT_GITEA_API_URL,
        _ => DEFAULT_GITHUB_API_URL,
    }
}

/// Строка таблицы `project_repositories` (зашифрованные поля скрыты из `Debug` и `Serialize`).
#[derive(Clone, Serialize, Deserialize, sqlx::FromRow)]
pub struct ProjectRepository {
    pub id: Uuid,
    pub project_id: Uuid,
    pub provider: String,
    pub api_base_url: Option<String>,
    pub url: String,
    pub default_branch: String,
    #[serde(skip_serializing)]
    pub encrypted_token: Option<String>,
    pub token_mask: Option<String>,
    #[serde(skip_serializing)]
    pub webhook_secret_encrypted: Option<String>,
    pub webhook_secret_mask: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl std::fmt::Debug for ProjectRepository {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ProjectRepository")
            .field("id", &self.id)
            .field("project_id", &self.project_id)
            .field("provider", &self.provider)
            .field("api_base_url", &self.api_base_url)
            .field("url", &self.url)
            .field("default_branch", &self.default_branch)
            .field("has_token", &self.encrypted_token.is_some())
            .field("token_mask", &self.token_mask)
            .field(
                "has_webhook_secret",
                &self.webhook_secret_encrypted.is_some(),
            )
            .field("webhook_secret_mask", &self.webhook_secret_mask)
            .finish()
    }
}

/// Безопасная проекция настроек репозитория для ответов HTTP API (только маски секретов).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RepositorySettings {
    pub id: Uuid,
    pub project_id: Uuid,
    pub provider: String,
    pub url: String,
    pub api_base_url: Option<String>,
    pub default_branch: String,
    pub token_mask: Option<String>,
    pub webhook_secret_mask: Option<String>,
    pub updated_at: DateTime<Utc>,
}

impl From<&ProjectRepository> for RepositorySettings {
    fn from(row: &ProjectRepository) -> Self {
        Self {
            id: row.id,
            project_id: row.project_id,
            provider: row.provider.clone(),
            url: row.url.clone(),
            api_base_url: row.api_base_url.clone(),
            default_branch: row.default_branch.clone(),
            token_mask: row.token_mask.clone(),
            webhook_secret_mask: row.webhook_secret_mask.clone(),
            updated_at: row.updated_at,
        }
    }
}

/// Входные данные для создания или обновления настроек репозитория проекта.
#[derive(Clone, Default)]
pub struct SaveRepositoryInput {
    pub provider: String,
    pub url: String,
    pub api_base_url: Option<String>,
    pub default_branch: String,
    pub token: Option<String>,
    pub clear_token: bool,
    pub webhook_secret: Option<String>,
    pub clear_webhook_secret: bool,
}

impl std::fmt::Debug for SaveRepositoryInput {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SaveRepositoryInput")
            .field("provider", &self.provider)
            .field("url", &self.url)
            .field("api_base_url", &self.api_base_url)
            .field("default_branch", &self.default_branch)
            .field("has_token", &self.token.is_some())
            .field("clear_token", &self.clear_token)
            .field("has_webhook_secret", &self.webhook_secret.is_some())
            .finish()
    }
}

/// Строка таблицы `pull_requests`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct PullRequest {
    pub id: Uuid,
    pub project_id: Uuid,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub task_id: Option<Uuid>,
    pub provider: String,
    pub repository: String,
    pub number: Option<i32>,
    pub url: Option<String>,
    pub title: String,
    pub head_branch: String,
    pub base_branch: String,
    pub status: String,
    pub ci_status: Option<String>,
    pub review_summary: Option<Value>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Результат создания или обновления PR в удалённом провайдере.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PullRequestRef {
    pub repository: String,
    pub number: Option<i32>,
    pub url: Option<String>,
    pub title: String,
    pub head_branch: String,
    pub base_branch: String,
    pub created: bool,
    pub status: String,
    pub ci_status: Option<String>,
    pub review_summary: Option<Value>,
    pub draft: bool,
}

/// Результат проверки доступа к репозиторию.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RepositoryCheckResult {
    pub ok: bool,
    pub provider: String,
    pub repository: Option<String>,
    pub default_branch: Option<String>,
    pub permissions: BTreeMap<String, bool>,
    pub error_code: Option<String>,
    pub message: Option<String>,
}

/// Синхронизированный статус PR, CI и ревью.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PullRequestStatusSync {
    pub status: String,
    pub ci_status: Option<String>,
    pub review_summary: Option<Value>,
}

/// Входные данные идемпотентной записи PR в БД.
#[derive(Debug, Clone)]
pub struct UpsertPullRequestInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub provider: String,
    pub repository: String,
    pub head_branch: String,
    pub base_branch: String,
    pub title: String,
    pub number: Option<i32>,
    pub url: Option<String>,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub task_id: Option<Uuid>,
    pub status: String,
    pub ci_status: Option<String>,
    pub review_summary: Option<Value>,
}

/// Итог фоновой синхронизации открытых PR.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct PullRequestSyncSummary {
    pub checked: usize,
    pub updated: usize,
    pub failed: usize,
}

// --- Валидация URL, slug, CI-статусов и вебхуков ---

fn check_http_host_ssrf(url: &str, allow_private: bool, is_production: bool) -> Result<()> {
    let Ok(parsed) = Url::parse(url) else {
        return Ok(());
    };
    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Ok(());
    }
    if is_production && scheme != "https" {
        return Err(AppError::validation(
            "В production разрешены только HTTPS-адреса репозиториев",
        ));
    }
    let host = parsed
        .host_str()
        .map(|h| {
            h.trim()
                .trim_start_matches('[')
                .trim_end_matches(']')
                .to_ascii_lowercase()
        })
        .unwrap_or_default();
    if host.is_empty() {
        return Err(AppError::validation(
            "Адрес репозитория должен содержать хост",
        ));
    }
    if allow_private {
        return Ok(());
    }
    if host == "localhost" || host == "localhost.localdomain" || host.ends_with(".localhost") {
        return Err(AppError::validation(
            "Адрес репозитория указывает на локальный хост (SSRF)",
        ));
    }
    if let Ok(ip) = host.parse::<IpAddr>()
        && !is_public_ip(ip)
    {
        return Err(AppError::validation(
            "Адрес репозитория указывает на непубличный IP (SSRF)",
        ));
    }
    Ok(())
}

/// Возвращает `true` для SCP-подобного SSH-синтаксиса (`user@host:path` или `host:path` без `://`).
fn is_scp_ssh_url(raw: &str) -> bool {
    if raw.contains("://") {
        return false;
    }
    let Some((before_colon, after_colon)) = raw.split_once(':') else {
        return false;
    };
    if before_colon.is_empty() || after_colon.is_empty() {
        return false;
    }
    // Путь файловой системы до двоеточия (например `/tmp/a:b`) не является SCP-URL.
    if before_colon.contains('/') {
        return false;
    }
    // В git SCP-синтаксис имеет вид `[user@]host:path` (исключаем одиночную букву диска).
    before_colon.len() > 1
}

/// Проверяет адрес репозитория против CLI-инъекций, опасных схем (`git://`, `ssh://`, `ext::`, SCP),
/// встроенных кредов, локальных путей и SSRF.
///
/// Допускается только `https://` (а также `http://` при `allow_private || allow_local_repos` вне prod,
/// либо локальный путь / `file://` только при `allow_local_repos == true` вне production).
pub fn validate_repository_url(
    url: &str,
    allow_local_repos: bool,
    is_production: bool,
    allow_private: bool,
) -> Result<()> {
    let trimmed = url.trim();
    if has_dangerous_git_url_syntax(trimmed) {
        return Err(AppError::validation(
            "Адрес репозитория содержит недопустимый синтаксис git",
        ));
    }
    if has_embedded_credentials(trimmed) {
        return Err(AppError::validation(
            "Адрес репозитория не должен содержать встроенные креденшелы",
        ));
    }
    if is_scp_ssh_url(trimmed) {
        return Err(AppError::validation(
            "SCP-подобные SSH-адреса репозиториев запрещены: используйте https://",
        ));
    }

    if !trimmed.contains("://") {
        if !allow_local_repos || is_production {
            return Err(AppError::validation(
                "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS",
            ));
        }
        return Ok(());
    }

    let parsed = Url::parse(trimmed)
        .map_err(|_| AppError::validation("Некорректный формат адреса репозитория"))?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    match scheme.as_str() {
        "https" => check_http_host_ssrf(trimmed, allow_private, is_production),
        "http" => {
            if is_production {
                return Err(AppError::validation(
                    "В production разрешены только HTTPS-адреса репозиториев",
                ));
            }
            if !allow_private && !allow_local_repos {
                return Err(AppError::validation(
                    "Для адресов репозиториев требуется схема HTTPS (http:// разрешён только в локальной разработке)",
                ));
            }
            check_http_host_ssrf(trimmed, allow_private || allow_local_repos, is_production)
        }
        "file" => {
            if !allow_local_repos || is_production {
                return Err(AppError::validation(
                    "Локальные репозитории запрещены настройкой BERRY_GIT_ALLOW_LOCAL_REPOS",
                ));
            }
            Ok(())
        }
        "git" | "ssh" => Err(AppError::validation(format!(
            "Схема репозитория '{scheme}://' запрещена: используйте https://"
        ))),
        _ => Err(AppError::validation(format!(
            "Неподдерживаемая схема репозитория '{scheme}://': разрешён только https://"
        ))),
    }
}

/// Синтаксически и через реальный DNS (`validate_and_resolve_provider_url`) проверяет URL репозитория
/// против SSRF и опасных схем перед выполнением хостовых команд `git`.
pub async fn validate_repository_url_dns(url: &str, settings: &Settings) -> Result<()> {
    let trimmed = url.trim();
    validate_repository_url(
        trimmed,
        settings.git_allow_local_repos,
        settings.is_production(),
        settings.agent_allow_private_provider_urls,
    )?;
    if is_local_url(trimmed) {
        return Ok(());
    }
    let _ = validate_and_resolve_provider_url(trimmed, settings.agent_allow_private_provider_urls)
        .await?;
    Ok(())
}

/// Проверяет `api_base_url` git-провайдера на корректность схемы, отсутствие кредов и SSRF.
pub fn validate_api_base_url(
    api_base_url: Option<&str>,
    allow_private: bool,
    is_production: bool,
) -> Result<Option<String>> {
    let Some(raw) = api_base_url else {
        return Ok(None);
    };
    let cleaned = raw.trim().trim_end_matches('/');
    if cleaned.is_empty() {
        return Ok(None);
    }
    let parsed = Url::parse(cleaned).map_err(|_| {
        AppError::validation("api_base_url должен начинаться с http:// или https://")
    })?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if (scheme != "http" && scheme != "https") || parsed.host_str().is_none() {
        return Err(AppError::validation(
            "api_base_url должен начинаться с http:// или https://",
        ));
    }
    if has_embedded_credentials(cleaned) {
        return Err(AppError::validation(
            "api_base_url не должен содержать встроенные креденшелы",
        ));
    }
    check_http_host_ssrf(cleaned, allow_private, is_production)?;
    Ok(Some(cleaned.to_string()))
}

fn is_scp_like(url: &str) -> bool {
    if let Some((_, tail)) = url.rsplit_once(':') {
        url.contains('@') && tail.contains('/')
    } else {
        false
    }
}

fn bad_gateway(code: &str, msg: impl Into<String>) -> AppError {
    AppError::new(reqwest::StatusCode::BAD_GATEWAY, code, msg)
}

fn forbidden_code(code: &str, msg: impl Into<String>) -> AppError {
    AppError::new(reqwest::StatusCode::FORBIDDEN, code, msg)
}

/// Извлекает имя репозитория (`owner/repo` или `group/sub/repo`) с защитой от path traversal.
pub fn repository_slug(url: &str) -> Result<String> {
    if url
        .chars()
        .any(|c| matches!(c, '\0' | '\r' | '\n' | '?' | '#'))
    {
        return Err(bad_gateway(
            "provider_error",
            "Недопустимые символы в адресе репозитория",
        ));
    }
    let parsed_opt = Url::parse(url).ok();
    let is_remote_scheme = parsed_opt
        .as_ref()
        .is_some_and(|u| matches!(u.scheme(), "http" | "https" | "ssh" | "git"))
        || is_scp_like(url);

    // Извлекаем сырой путь ДО нормализации dot-сегментов `url::Url::parse` (защита от `..`).
    let raw_path_slice: &str = if let Some(after_scheme) = url
        .split_once("://")
        .filter(|(s, _)| {
            matches!(
                s.to_ascii_lowercase().as_str(),
                "http" | "https" | "ssh" | "git" | "file"
            )
        })
        .map(|(_, rest)| rest)
    {
        if url.to_ascii_lowercase().starts_with("file://") {
            after_scheme
        } else {
            after_scheme
                .find('/')
                .map(|idx| &after_scheme[idx..])
                .unwrap_or("")
        }
    } else if is_scp_like(url) {
        url.rsplit_once(':').map(|(_, t)| t).unwrap_or("")
    } else {
        url
    };

    let raw_parts: Vec<&str> = raw_path_slice
        .split('/')
        .filter(|p| !p.is_empty())
        .collect();

    if raw_parts.is_empty() {
        return Err(bad_gateway(
            "provider_error",
            "Не удалось определить репозиторий по адресу",
        ));
    }
    let mut cleaned = Vec::with_capacity(raw_parts.len());
    for (idx, raw) in raw_parts.iter().enumerate() {
        let part = if idx == raw_parts.len() - 1 {
            raw.strip_suffix(".git").unwrap_or(raw)
        } else {
            raw
        };
        if part.is_empty() || part == "." || part == ".." || !SLUG_SEGMENT_RE.is_match(part) {
            return Err(bad_gateway(
                "provider_error",
                "Недопустимый сегмент пути в имени репозитория",
            ));
        }
        cleaned.push(part.to_string());
    }
    if cleaned.len() >= 2 {
        if is_remote_scheme {
            return Ok(cleaned.join("/"));
        }
        return Ok(format!(
            "{}/{}",
            cleaned[cleaned.len() - 2],
            cleaned[cleaned.len() - 1]
        ));
    }
    Ok(cleaned[0].clone())
}

/// Проверяет URL PR от провайдера: допускает только `http:`/`https:` (защита от XSS-схем).
pub fn validate_safe_https_url(url: Option<&str>) -> Option<String> {
    let trimmed = url?.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parsed = Url::parse(trimmed).ok()?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if (scheme != "http" && scheme != "https") || parsed.host_str().is_none() {
        return None;
    }
    Some(trimmed.to_string())
}

/// Нормализует состояние CI-проверок провайдеров в единый набор (`passed`/`failed`/`running`/`pending`/`unknown`).
pub fn normalize_ci_state(raw: Option<&str>) -> Option<String> {
    let low = raw?.trim().to_ascii_lowercase();
    if low.is_empty() {
        return None;
    }
    let mapped = match low.as_str() {
        "success" | "passed" | "neutral" | "skipped" => "passed",
        "failure" | "failed" | "error" | "timed_out" | "action_required" | "canceled"
        | "cancelled" => "failed",
        "running" | "in_progress" | "queued" => "running",
        "pending" | "waiting" | "created" | "manual" => "pending",
        _ => "unknown",
    };
    Some(mapped.to_string())
}

/// Проверяет подпись входящего вебхука git-провайдера (constant-time).
///
/// - `github`: заголовок `X-Hub-Signature-256: sha256=<hex>` (HMAC-SHA256 по телу);
/// - `gitea`: заголовок `X-Gitea-Signature: <hex>` (HMAC-SHA256 по телу);
/// - `gitlab`: заголовок `X-Gitlab-Token: <secret>` (constant-time сравнение).
pub fn verify_webhook_signature(
    provider: &str,
    secret: &str,
    body: &[u8],
    signature_header: &str,
) -> bool {
    if secret.is_empty() || signature_header.is_empty() {
        return false;
    }
    match provider {
        GIT_PROVIDER_GITHUB => {
            let Some(hex_sig) = signature_header.trim().strip_prefix("sha256=") else {
                return false;
            };
            verify_hmac_sha256_hex(secret.as_bytes(), body, hex_sig)
        }
        GIT_PROVIDER_GITEA => {
            verify_hmac_sha256_hex(secret.as_bytes(), body, signature_header.trim())
        }
        GIT_PROVIDER_GITLAB => {
            constant_time_eq(secret.as_bytes(), signature_header.trim().as_bytes())
        }
        _ => false,
    }
}

fn verify_hmac_sha256_hex(secret: &[u8], body: &[u8], hex_sig: &str) -> bool {
    let Ok(expected_bytes) = hex::decode(hex_sig) else {
        return false;
    };
    let Ok(mut mac) = HmacSha256::new_from_slice(secret) else {
        return false;
    };
    mac.update(body);
    mac.verify_slice(&expected_bytes).is_ok()
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    a.ct_eq(b).into()
}

/// Percent-кодирует путь проекта для GitLab REST v4 (`group/sub/repo` -> `group%2Fsub%2Frepo`).
fn encode_gitlab_project(repo: &str) -> String {
    let mut out = String::with_capacity(repo.len() + 8);
    for byte in repo.as_bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*byte as char);
            }
            _ => {
                out.push('%');
                out.push_str(&format!("{byte:02X}"));
            }
        }
    }
    out
}

// --- CRUD `project_repositories` и `pull_requests` ---

/// Возвращает строку настроек репозитория проекта (если настроена).
pub async fn get_repository(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Option<ProjectRepository>> {
    let sql =
        format!("SELECT {REPOSITORY_COLUMNS} FROM project_repositories WHERE project_id = $1");
    let row = sqlx::query_as::<_, ProjectRepository>(&sql)
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает безопасную проекцию настроек репозитория проекта для API.
pub async fn get_repository_settings(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Option<RepositorySettings>> {
    Ok(get_repository(conn, project_id)
        .await?
        .as_ref()
        .map(RepositorySettings::from))
}

/// Расшифровывает токен репозитория в `HostRepositoryConfig` с проверкой AAD `project_repository:<id>`.
pub fn decrypt_repository_config(
    row: &ProjectRepository,
    keyring: &CryptoKeyring,
) -> Result<HostRepositoryConfig> {
    let token = match row.encrypted_token.as_deref() {
        Some(enc) if !enc.is_empty() => {
            Some(keyring.decrypt(enc, &repository_aad(row.id), None)?)
        }
        _ => None,
    };
    let webhook_secret = decrypt_webhook_secret(row, keyring)?;
    Ok(HostRepositoryConfig {
        id: row.id,
        project_id: row.project_id,
        url: row.url.clone(),
        default_branch: row.default_branch.clone(),
        token,
        provider: row.provider.clone(),
        api_base_url: row.api_base_url.clone(),
        webhook_secret,
    })
}

/// Расшифровывает секрет вебхука репозитория с AAD `project_repository:<id>:webhook_secret`.
pub fn decrypt_webhook_secret(
    row: &ProjectRepository,
    keyring: &CryptoKeyring,
) -> Result<Option<String>> {
    match row.webhook_secret_encrypted.as_deref() {
        Some(enc) if !enc.is_empty() => Ok(Some(keyring.decrypt(
            enc,
            &webhook_secret_aad(row.id),
            None,
        )?)),
        _ => Ok(None),
    }
}

/// Создаёт или обновляет настройки репозитория проекта с шифрованием секретов и публикацией события.
pub async fn save_repository(
    conn: &mut PgConnection,
    settings: &Settings,
    keyring: &CryptoKeyring,
    workspace_id: Uuid,
    project_id: Uuid,
    input: SaveRepositoryInput,
) -> Result<RepositorySettings> {
    let provider = if input.provider.trim().is_empty() {
        GIT_PROVIDER_GITHUB.to_string()
    } else {
        input.provider.trim().to_ascii_lowercase()
    };
    if !GIT_PROVIDERS.contains(&provider.as_str()) {
        return Err(AppError::validation(format!(
            "Неподдерживаемый провайдер git '{provider}': допустимы {}",
            GIT_PROVIDERS.join(", ")
        )));
    }
    let allow_private =
        settings.agent_allow_private_provider_urls || settings.git_allow_local_repos;
    validate_repository_url(
        &input.url,
        settings.git_allow_local_repos,
        settings.is_production(),
        allow_private,
    )?;
    let checked_api_url = validate_api_base_url(
        input.api_base_url.as_deref(),
        allow_private,
        settings.is_production(),
    )?;
    let checked_branch = validate_branch_name(&input.default_branch)?;

    let existing = get_repository(conn, project_id).await?;
    let now = Utc::now();

    let Some(current) = existing else {
        let id = Uuid::new_v4();
        let (enc_token, token_mask) = match input.token.as_deref().filter(|s| !s.is_empty()) {
            Some(tok) => (
                Some(keyring.encrypt(tok, &repository_aad(id))?),
                Some(mask_secret(tok)),
            ),
            None => (None, None),
        };
        let (enc_wh, wh_mask) = match input.webhook_secret.as_deref().filter(|s| !s.is_empty()) {
            Some(sec) => (
                Some(keyring.encrypt(sec, &webhook_secret_aad(id))?),
                Some(mask_secret(sec)),
            ),
            None => (None, None),
        };
        let sql = format!(
            "INSERT INTO project_repositories \
             (id, project_id, provider, api_base_url, url, default_branch, \
              encrypted_token, token_mask, webhook_secret_encrypted, webhook_secret_mask, \
              created_at, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) \
             RETURNING {REPOSITORY_COLUMNS}"
        );
        let row = sqlx::query_as::<_, ProjectRepository>(&sql)
            .bind(id)
            .bind(project_id)
            .bind(&provider)
            .bind(&checked_api_url)
            .bind(&input.url)
            .bind(&checked_branch)
            .bind(&enc_token)
            .bind(&token_mask)
            .bind(&enc_wh)
            .bind(&wh_mask)
            .bind(now)
            .bind(now)
            .fetch_one(&mut *conn)
            .await?;

        let _ = publish_event(
            conn,
            &PublishInput::new(
                EVENT_REPOSITORY_CONFIGURED,
                format!("repository:{}:configured", row.id),
                json!({
                    "entity_id": row.id.to_string(),
                    "project_id": project_id.to_string(),
                    "provider": row.provider,
                    "url": row.url,
                    "default_branch": row.default_branch,
                }),
            )
            .with_workspace_id(workspace_id)
            .with_project_id(project_id),
        )
        .await?;
        return Ok(RepositorySettings::from(&row));
    };

    let mut changed: Vec<&'static str> = Vec::new();
    if current.provider != provider {
        changed.push("provider");
    }
    if current.url != input.url {
        changed.push("url");
    }
    let next_api_url = if input.api_base_url.is_some() {
        if current.api_base_url != checked_api_url {
            changed.push("api_base_url");
        }
        checked_api_url
    } else {
        current.api_base_url.clone()
    };
    if current.default_branch != checked_branch {
        changed.push("default_branch");
    }

    let (next_enc_token, next_token_mask) = if input.clear_token {
        if current.encrypted_token.is_some() {
            changed.push("token");
        }
        (None, None)
    } else if let Some(tok) = input.token.as_deref().filter(|s| !s.is_empty()) {
        changed.push("token");
        (
            Some(keyring.encrypt(tok, &repository_aad(current.id))?),
            Some(mask_secret(tok)),
        )
    } else {
        (current.encrypted_token.clone(), current.token_mask.clone())
    };

    let (next_enc_wh, next_wh_mask) = if input.clear_webhook_secret {
        if current.webhook_secret_encrypted.is_some() {
            changed.push("webhook_secret");
        }
        (None, None)
    } else if let Some(sec) = input.webhook_secret.as_deref().filter(|s| !s.is_empty()) {
        changed.push("webhook_secret");
        (
            Some(keyring.encrypt(sec, &webhook_secret_aad(current.id))?),
            Some(mask_secret(sec)),
        )
    } else {
        (
            current.webhook_secret_encrypted.clone(),
            current.webhook_secret_mask.clone(),
        )
    };

    let sql = format!(
        "UPDATE project_repositories \
         SET provider = $1, api_base_url = $2, url = $3, default_branch = $4, \
             encrypted_token = $5, token_mask = $6, webhook_secret_encrypted = $7, \
             webhook_secret_mask = $8, updated_at = $9 \
         WHERE id = $10 \
         RETURNING {REPOSITORY_COLUMNS}"
    );
    let row = sqlx::query_as::<_, ProjectRepository>(&sql)
        .bind(&provider)
        .bind(&next_api_url)
        .bind(&input.url)
        .bind(&checked_branch)
        .bind(&next_enc_token)
        .bind(&next_token_mask)
        .bind(&next_enc_wh)
        .bind(&next_wh_mask)
        .bind(now)
        .bind(current.id)
        .fetch_one(&mut *conn)
        .await?;

    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_REPOSITORY_UPDATED,
            format!("repository:{}:updated:{}", row.id, Uuid::new_v4()),
            json!({
                "entity_id": row.id.to_string(),
                "project_id": project_id.to_string(),
                "provider": row.provider,
                "url": row.url,
                "default_branch": row.default_branch,
                "changed_fields": changed,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id),
    )
    .await?;

    Ok(RepositorySettings::from(&row))
}

/// Удаляет настройки репозитория проекта и публикует `repository.removed`.
pub async fn delete_repository(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<bool> {
    let Some(row) = get_repository(conn, project_id).await? else {
        return Ok(false);
    };
    sqlx::query("DELETE FROM project_repositories WHERE id = $1")
        .bind(row.id)
        .execute(&mut *conn)
        .await?;
    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_REPOSITORY_REMOVED,
            format!("repository:{}:removed", row.id),
            json!({
                "entity_id": row.id.to_string(),
                "project_id": project_id.to_string(),
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id),
    )
    .await?;
    Ok(true)
}

/// Список pull request'ов проекта (новые первыми).
pub async fn list_pull_requests(
    conn: &mut PgConnection,
    project_id: Uuid,
    limit: i64,
) -> Result<Vec<PullRequest>> {
    let sql = format!(
        "SELECT {PULL_REQUEST_COLUMNS} FROM pull_requests \
         WHERE project_id = $1 \
         ORDER BY created_at DESC, id DESC \
         LIMIT $2"
    );
    let rows = sqlx::query_as::<_, PullRequest>(&sql)
        .bind(project_id)
        .bind(limit.clamp(1, 500))
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Ищет открытый PR проекта по ветке `head_branch` (и опционально `base_branch`).
pub async fn find_open_pull_request(
    conn: &mut PgConnection,
    project_id: Uuid,
    head_branch: &str,
    base_branch: Option<&str>,
) -> Result<Option<PullRequest>> {
    let row = if let Some(base) = base_branch {
        let sql = format!(
            "SELECT {PULL_REQUEST_COLUMNS} FROM pull_requests \
             WHERE project_id = $1 AND head_branch = $2 AND base_branch = $3 AND status = $4 \
             ORDER BY created_at DESC LIMIT 1"
        );
        sqlx::query_as::<_, PullRequest>(&sql)
            .bind(project_id)
            .bind(head_branch)
            .bind(base)
            .bind(PULL_REQUEST_OPEN)
            .fetch_optional(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {PULL_REQUEST_COLUMNS} FROM pull_requests \
             WHERE project_id = $1 AND head_branch = $2 AND status = $3 \
             ORDER BY created_at DESC LIMIT 1"
        );
        sqlx::query_as::<_, PullRequest>(&sql)
            .bind(project_id)
            .bind(head_branch)
            .bind(PULL_REQUEST_OPEN)
            .fetch_optional(&mut *conn)
            .await?
    };
    Ok(row)
}

/// Идемпотентно создаёт или обновляет запись `pull_requests`, публикует событие аудита
/// и уведомляет `TaskGitHook` при открытии нового PR.
pub async fn upsert_pull_request_record(
    conn: &mut PgConnection,
    input: UpsertPullRequestInput,
    task_git_hook: Option<&dyn TaskGitHook>,
) -> Result<PullRequest> {
    let mut resolved_task_id = input.task_id;
    if resolved_task_id.is_none()
        && let Some(sid) = input.session_id
        && let Some(sess) = get_session_by_id(conn, sid).await?
    {
        resolved_task_id = sess.task_id;
    }

    let now = Utc::now();
    if let Some(existing) = find_open_pull_request(
        conn,
        input.project_id,
        &input.head_branch,
        Some(&input.base_branch),
    )
    .await?
    {
        let next_number = input.number.or(existing.number);
        let next_url = input.url.or(existing.url);
        let next_title = if input.title.trim().is_empty() {
            existing.title
        } else {
            input.title
        };
        let next_ci = input.ci_status.or(existing.ci_status);
        let next_review = input.review_summary.or(existing.review_summary);
        let next_task_id = existing.task_id.or(resolved_task_id);
        let next_turn_id = input.turn_id.or(existing.turn_id);

        let sql = format!(
            "UPDATE pull_requests \
             SET provider = $1, repository = $2, number = $3, url = $4, title = $5, \
                 status = $6, ci_status = $7, review_summary = $8, task_id = $9, \
                 turn_id = $10, updated_at = $11 \
             WHERE id = $12 \
             RETURNING {PULL_REQUEST_COLUMNS}"
        );
        let updated = sqlx::query_as::<_, PullRequest>(&sql)
            .bind(&input.provider)
            .bind(&input.repository)
            .bind(next_number)
            .bind(&next_url)
            .bind(&next_title)
            .bind(&input.status)
            .bind(&next_ci)
            .bind(&next_review)
            .bind(next_task_id)
            .bind(next_turn_id)
            .bind(now)
            .bind(existing.id)
            .fetch_one(&mut *conn)
            .await?;

        let _ = publish_event(
            conn,
            &PublishInput::new(
                EVENT_GIT_PULL_REQUEST_UPDATED,
                format!("pull_request:{}:updated:{}", updated.id, Uuid::new_v4()),
                json!({
                    "entity_id": updated.id.to_string(),
                    "project_id": updated.project_id.to_string(),
                    "provider": updated.provider,
                    "repository": updated.repository,
                    "number": updated.number,
                    "url": updated.url,
                    "head_branch": updated.head_branch,
                    "base_branch": updated.base_branch,
                    "status": updated.status,
                    "ci_status": updated.ci_status,
                }),
            )
            .with_workspace_id(input.workspace_id)
            .with_project_id(updated.project_id),
        )
        .await?;
        return Ok(updated);
    }

    let id = Uuid::new_v4();
    let sql = format!(
        "INSERT INTO pull_requests \
         (id, project_id, session_id, turn_id, task_id, provider, repository, number, url, \
          title, head_branch, base_branch, status, ci_status, review_summary, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17) \
         RETURNING {PULL_REQUEST_COLUMNS}"
    );
    let created = sqlx::query_as::<_, PullRequest>(&sql)
        .bind(id)
        .bind(input.project_id)
        .bind(input.session_id)
        .bind(input.turn_id)
        .bind(resolved_task_id)
        .bind(&input.provider)
        .bind(&input.repository)
        .bind(input.number)
        .bind(&input.url)
        .bind(&input.title)
        .bind(&input.head_branch)
        .bind(&input.base_branch)
        .bind(&input.status)
        .bind(&input.ci_status)
        .bind(&input.review_summary)
        .bind(now)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let _ = publish_event(
        conn,
        &PublishInput::new(
            EVENT_GIT_PULL_REQUEST_OPENED,
            format!("pull_request:{}:opened", created.id),
            json!({
                "entity_id": created.id.to_string(),
                "project_id": created.project_id.to_string(),
                "session_id": created.session_id.map(|u| u.to_string()),
                "turn_id": created.turn_id.map(|u| u.to_string()),
                "provider": created.provider,
                "repository": created.repository,
                "number": created.number,
                "url": created.url,
                "title_length": created.title.chars().count(),
                "head_branch": created.head_branch,
                "base_branch": created.base_branch,
            }),
        )
        .with_workspace_id(input.workspace_id)
        .with_project_id(created.project_id),
    )
    .await?;

    if created.session_id.is_some()
        && let Some(hook) = task_git_hook
    {
        hook.on_pull_request_recorded(conn, &created).await?;
    }

    Ok(created)
}

/// Обновляет статус PR / CI / ревью из вебхука или периодического синка и публикует событие.
pub async fn update_pull_request_sync(
    conn: &mut PgConnection,
    pr: &PullRequest,
    workspace_id: Uuid,
    status: Option<&str>,
    ci_status: Option<&str>,
    review_summary: Option<Value>,
    actor: Option<Actor>,
) -> Result<bool> {
    let next_status = status.unwrap_or(&pr.status);
    let next_ci = ci_status
        .map(ToString::to_string)
        .or_else(|| pr.ci_status.clone());
    let next_review = review_summary.or_else(|| pr.review_summary.clone());

    let changed =
        next_status != pr.status || next_ci != pr.ci_status || next_review != pr.review_summary;
    if !changed {
        return Ok(false);
    }

    sqlx::query(
        "UPDATE pull_requests \
         SET status = $1, ci_status = $2, review_summary = $3, updated_at = $4 \
         WHERE id = $5",
    )
    .bind(next_status)
    .bind(&next_ci)
    .bind(&next_review)
    .bind(Utc::now())
    .bind(pr.id)
    .execute(&mut *conn)
    .await?;

    let mut ev = PublishInput::new(
        EVENT_GIT_PULL_REQUEST_UPDATED,
        format!("pull_request:{}:sync:{}", pr.id, Uuid::new_v4()),
        json!({
            "entity_id": pr.id.to_string(),
            "project_id": pr.project_id.to_string(),
            "provider": pr.provider,
            "repository": pr.repository,
            "number": pr.number,
            "url": pr.url,
            "head_branch": pr.head_branch,
            "base_branch": pr.base_branch,
            "status": next_status,
            "ci_status": next_ci,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(pr.project_id);
    if let Some(a) = actor {
        ev = ev.with_actor(a);
    }
    if berry_core::current_context().is_none() {
        ev = ev.with_correlation_id(format!("pr-sync:{}", Uuid::new_v4()));
    }
    let _ = publish_event(conn, &ev).await?;
    Ok(true)
}

#[derive(sqlx::FromRow)]
struct OpenPrSyncCandidate {
    #[sqlx(flatten)]
    pr: PullRequest,
    workspace_id: Uuid,
}

/// 3-фазная фоновая синхронизация открытых PR с удалёнными git-провайдерами (без длинных транзакций БД).
pub async fn sync_open_pull_requests(
    pool: &PgPool,
    settings: &Settings,
    keyring: &CryptoKeyring,
    limit: i64,
) -> Result<PullRequestSyncSummary> {
    // Фаза 1: короткое чтение открытых PR и настроек их репозиториев.
    let candidates: Vec<(OpenPrSyncCandidate, ProjectRepository)> = {
        let mut conn = pool.acquire().await?;
        let sql = "SELECT pr.id, pr.project_id, pr.session_id, pr.turn_id, pr.task_id, pr.provider, \
                    pr.repository, pr.number, pr.url, pr.title, pr.head_branch, pr.base_branch, \
                    pr.status, pr.ci_status, pr.review_summary, pr.created_at, pr.updated_at, \
                    p.workspace_id \
             FROM pull_requests pr \
             JOIN projects p ON p.id = pr.project_id \
             WHERE pr.status = $1 AND pr.number IS NOT NULL \
             ORDER BY pr.updated_at ASC \
             LIMIT $2";
        let rows = sqlx::query_as::<_, OpenPrSyncCandidate>(sql)
            .bind(PULL_REQUEST_OPEN)
            .bind(limit.clamp(1, 200))
            .fetch_all(&mut *conn)
            .await?;

        let mut items = Vec::with_capacity(rows.len());
        for cand in rows {
            if let Some(repo) = get_repository(&mut conn, cand.pr.project_id).await? {
                items.push((cand, repo));
            }
        }
        items
    };

    // Фаза 2: сетевые запросы к провайдерам вне транзакции БД.
    let mut summary = PullRequestSyncSummary::default();
    let mut updates: Vec<(OpenPrSyncCandidate, PullRequestStatusSync)> = Vec::new();
    for (cand, repo_row) in candidates {
        let Some(number) = cand.pr.number else {
            continue;
        };
        summary.checked += 1;
        let repo_cfg = match decrypt_repository_config(&repo_row, keyring) {
            Ok(cfg) => cfg,
            Err(_) => {
                summary.failed += 1;
                continue;
            }
        };
        let provider = build_git_provider(
            &repo_cfg.provider,
            repo_cfg.api_base_url.as_deref(),
            settings,
        );
        match provider
            .fetch_pull_request_status(&cand.pr.repository, number, repo_cfg.token.as_deref())
            .await
        {
            Ok(sync) => updates.push((cand, sync)),
            Err(err) => {
                summary.failed += 1;
                tracing::warn!(
                    pr_id = %cand.pr.id,
                    provider = %cand.pr.provider,
                    code = %err.code,
                    "git.pull_request_sync_failed"
                );
            }
        }
    }

    // Фаза 3: короткая фиксация изменений в БД.
    for (cand, sync) in updates {
        let mut tx = pool.begin().await?;
        let changed = update_pull_request_sync(
            &mut tx,
            &cand.pr,
            cand.workspace_id,
            Some(&sync.status),
            sync.ci_status.as_deref(),
            sync.review_summary,
            Some(Actor::system("pr_sync_worker")),
        )
        .await?;
        tx.commit().await?;
        if changed {
            summary.updated += 1;
        }
    }

    Ok(summary)
}

/// Проверяет доступность репозитория и права токена вне транзакции БД.
pub async fn check_repository_connection(
    config: &HostRepositoryConfig,
    settings: &Settings,
) -> RepositoryCheckResult {
    let slug = match repository_slug(&config.url) {
        Ok(s) => s,
        Err(err) => {
            return RepositoryCheckResult {
                ok: false,
                provider: config.provider.clone(),
                repository: None,
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("invalid_repository_url".to_string()),
                message: Some(err.message),
            };
        }
    };
    let provider = build_git_provider(&config.provider, config.api_base_url.as_deref(), settings);
    provider.check_access(&slug, config.token.as_deref()).await
}

// --- Провайдеры git (`GitHubProvider`, `GitLabProvider`, `GiteaProvider`) ---

/// Асинхронный контракт git-провайдера (GitHub, GitLab, Gitea) с DNS-pinned HTTP-клиентом.
#[async_trait]
pub trait GitProvider: Send + Sync {
    /// Идемпотентно создаёт или обновляет открытый PR для `head -> base`.
    #[allow(clippy::too_many_arguments)]
    async fn upsert_pull_request(
        &self,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
        token: &str,
        draft: bool,
    ) -> Result<PullRequestRef>;

    /// Проверяет доступность репозитория и права токена.
    async fn check_access(&self, repository: &str, token: Option<&str>) -> RepositoryCheckResult;

    /// Читает актуальный статус PR, проверок CI и сводку ревью.
    async fn fetch_pull_request_status(
        &self,
        repository: &str,
        number: i32,
        token: Option<&str>,
    ) -> Result<PullRequestStatusSync>;
}

async fn make_pinned_git_client(
    base_url: &str,
    allow_private: bool,
    timeout_seconds: u64,
) -> Result<reqwest::Client> {
    let validated = validate_and_resolve_provider_url(base_url, allow_private).await?;
    let timeouts = ProviderHttpTimeouts {
        connect: Duration::from_secs(timeout_seconds.min(15)),
        read: Duration::from_secs(timeout_seconds),
        write: Duration::from_secs(timeout_seconds),
    };
    build_pinned_http_client(&validated.host, &validated.addrs, None, timeouts).await
}

fn provider_err(msg: impl Into<String>) -> AppError {
    bad_gateway("provider_error", msg)
}

fn header_value(val: &str) -> Result<HeaderValue> {
    HeaderValue::from_str(val).map_err(|_| {
        AppError::validation("Заголовок авторизации провайдера содержит недопустимые символы")
    })
}

/// Провайдер GitHub REST API (включая GitHub Enterprise через `api_base_url`).
#[derive(Debug, Clone)]
pub struct GitHubProvider {
    base_url: String,
    allow_private: bool,
    timeout_seconds: u64,
}

impl GitHubProvider {
    /// Создаёт клиент GitHub REST API.
    pub fn new(base_url: impl Into<String>, allow_private: bool) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            allow_private,
            timeout_seconds: PROVIDER_TIMEOUT_SECONDS,
        }
    }

    fn headers(&self, token: Option<&str>) -> Result<HeaderMap> {
        let mut h = HeaderMap::new();
        h.insert(
            HeaderName::from_static("x-github-api-version"),
            HeaderValue::from_static(GITHUB_API_VERSION),
        );
        h.insert(
            ACCEPT,
            HeaderValue::from_static("application/vnd.github+json"),
        );
        h.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        h.insert(
            reqwest::header::USER_AGENT,
            HeaderValue::from_static("berry-git/2.0"),
        );
        if let Some(tok) = token.filter(|t| !t.is_empty()) {
            h.insert(AUTHORIZATION, header_value(&format!("Bearer {tok}"))?);
        }
        Ok(h)
    }

    #[allow(clippy::too_many_arguments)]
    fn parse_pr(
        &self,
        data: &Value,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef {
        let number = data.get("number").and_then(Value::as_i64).map(|n| n as i32);
        let url = validate_safe_https_url(data.get("html_url").and_then(Value::as_str));
        let pr_title = data
            .get("title")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(title)
            .to_string();
        let head_branch = data
            .get("head")
            .and_then(|h| h.get("ref"))
            .and_then(Value::as_str)
            .unwrap_or(head)
            .to_string();
        let base_branch = data
            .get("base")
            .and_then(|b| b.get("ref"))
            .and_then(Value::as_str)
            .unwrap_or(base)
            .to_string();
        let status = if data.get("merged").and_then(Value::as_bool).unwrap_or(false) {
            "merged".to_string()
        } else {
            data.get("state")
                .and_then(Value::as_str)
                .unwrap_or("open")
                .to_string()
        };
        let is_draft = data.get("draft").and_then(Value::as_bool).unwrap_or(draft);
        PullRequestRef {
            repository: repository.to_string(),
            number,
            url,
            title: pr_title,
            head_branch,
            base_branch,
            created,
            status,
            ci_status: None,
            review_summary: None,
            draft: is_draft,
        }
    }
}

#[async_trait]
impl GitProvider for GitHubProvider {
    async fn upsert_pull_request(
        &self,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
        token: &str,
        draft: bool,
    ) -> Result<PullRequestRef> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(Some(token))?;
        let owner = repository.split('/').next().unwrap_or(repository);
        let list_url = format!("{}/repos/{repository}/pulls", self.base_url);

        let existing_resp = client
            .get(&list_url)
            .headers(headers.clone())
            .query(&[
                ("state", "open"),
                ("head", &format!("{owner}:{head}")),
                ("base", base),
            ])
            .send()
            .await
            .map_err(|_| provider_err("Провайдер git недоступен"))?;

        if existing_resp.status().is_success()
            && let Ok(Value::Array(list)) = existing_resp.json::<Value>().await
            && let Some(first) = list.first()
            && let Some(pr_num) = first.get("number").and_then(Value::as_i64)
        {
            let patch_resp = client
                .patch(format!("{list_url}/{pr_num}"))
                .headers(headers.clone())
                .json(&json!({ "title": title, "body": body, "base": base }))
                .send()
                .await
                .map_err(|_| provider_err("Провайдер git недоступен"))?;
            if patch_resp.status().is_success() {
                let data = patch_resp
                    .json::<Value>()
                    .await
                    .map_err(|_| provider_err("Провайдер git вернул некорректный ответ"))?;
                return Ok(self.parse_pr(&data, repository, head, base, title, false, draft));
            }
        }

        let mut payload = json!({
            "title": title,
            "head": head,
            "base": base,
            "body": body,
        });
        if draft && let Some(obj) = payload.as_object_mut() {
            obj.insert("draft".to_string(), Value::Bool(true));
        }

        let resp = client
            .post(&list_url)
            .headers(headers)
            .json(&payload)
            .send()
            .await
            .map_err(|_| provider_err("Провайдер git недоступен"))?;

        let status = resp.status();
        if !status.is_success() {
            tracing::warn!(
                provider = GIT_PROVIDER_GITHUB,
                status = status.as_u16(),
                repository,
                head,
                base,
                "git.provider_rejected"
            );
            return Err(provider_err(format!(
                "Провайдер git отклонил запрос: код {}",
                status.as_u16()
            )));
        }
        let data = resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("Провайдер git вернул некорректный ответ"))?;
        if !data.is_object() {
            return Err(provider_err("Провайдер git вернул некорректный ответ"));
        }
        Ok(self.parse_pr(&data, repository, head, base, title, true, draft))
    }

    async fn check_access(&self, repository: &str, token: Option<&str>) -> RepositoryCheckResult {
        let client =
            match make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await
            {
                Ok(c) => c,
                Err(err) => {
                    return RepositoryCheckResult {
                        ok: false,
                        provider: GIT_PROVIDER_GITHUB.to_string(),
                        repository: Some(repository.to_string()),
                        default_branch: None,
                        permissions: BTreeMap::new(),
                        error_code: Some(err.code),
                        message: Some(err.message),
                    };
                }
            };
        let headers = match self.headers(token) {
            Ok(h) => h,
            Err(err) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITHUB.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some(err.code),
                    message: Some(err.message),
                };
            }
        };
        let url = format!("{}/repos/{repository}", self.base_url);
        let resp = match client.get(&url).headers(headers).send().await {
            Ok(r) => r,
            Err(_) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITHUB.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some("provider_unreachable".to_string()),
                    message: Some("Не удалось подключиться к GitHub".to_string()),
                };
            }
        };
        let code = resp.status().as_u16();
        if code == 401 || code == 403 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITHUB.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("auth_failed".to_string()),
                message: Some(format!("Токен отклонён GitHub (HTTP {code})")),
            };
        }
        if code == 404 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITHUB.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("repository_not_found".to_string()),
                message: Some("Репозиторий не найден или нет прав доступа".to_string()),
            };
        }
        if code >= 400 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITHUB.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("provider_error".to_string()),
                message: Some(format!("GitHub вернул ошибку HTTP {code}")),
            };
        }
        let data = resp.json::<Value>().await.unwrap_or(Value::Null);
        let permissions = data
            .get("permissions")
            .and_then(Value::as_object)
            .map(|obj| {
                obj.iter()
                    .map(|(k, v)| (k.clone(), v.as_bool().unwrap_or(false)))
                    .collect()
            })
            .unwrap_or_default();
        let default_branch = data
            .get("default_branch")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        RepositoryCheckResult {
            ok: true,
            provider: GIT_PROVIDER_GITHUB.to_string(),
            repository: Some(repository.to_string()),
            default_branch,
            permissions,
            error_code: None,
            message: None,
        }
    }

    async fn fetch_pull_request_status(
        &self,
        repository: &str,
        number: i32,
        token: Option<&str>,
    ) -> Result<PullRequestStatusSync> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(token)?;
        let pr_url = format!("{}/repos/{repository}/pulls/{number}", self.base_url);
        let pr_resp = client
            .get(&pr_url)
            .headers(headers.clone())
            .send()
            .await
            .map_err(|_| provider_err("Провайдер GitHub недоступен"))?;
        if !pr_resp.status().is_success() {
            return Err(provider_err(format!(
                "GitHub не вернул статус PR #{number}: HTTP {}",
                pr_resp.status().as_u16()
            )));
        }
        let pr_data = pr_resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("GitHub вернул некорректный JSON"))?;
        let status = if pr_data
            .get("merged")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            "merged".to_string()
        } else {
            pr_data
                .get("state")
                .and_then(Value::as_str)
                .unwrap_or("open")
                .to_string()
        };

        let mut ci_status = None;
        if let Some(sha) = pr_data
            .get("head")
            .and_then(|h| h.get("sha"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            && let Ok(st_resp) = client
                .get(format!(
                    "{}/repos/{repository}/commits/{sha}/status",
                    self.base_url
                ))
                .headers(headers.clone())
                .send()
                .await
            && st_resp.status().is_success()
            && let Ok(st_data) = st_resp.json::<Value>().await
        {
            ci_status = normalize_ci_state(st_data.get("state").and_then(Value::as_str));
        }

        let mut review_summary = None;
        if let Ok(rev_resp) = client
            .get(format!("{pr_url}/reviews"))
            .headers(headers)
            .send()
            .await
            && rev_resp.status().is_success()
            && let Ok(Value::Array(reviews)) = rev_resp.json::<Value>().await
        {
            let approved = reviews
                .iter()
                .filter(|r| r.get("state").and_then(Value::as_str) == Some("APPROVED"))
                .count();
            let changes = reviews
                .iter()
                .filter(|r| r.get("state").and_then(Value::as_str) == Some("CHANGES_REQUESTED"))
                .count();
            let tail_start = reviews.len().saturating_sub(5);
            let comments: Vec<Value> = reviews[tail_start..]
                .iter()
                .filter_map(|r| {
                    let body = r.get("body").and_then(Value::as_str)?;
                    if body.is_empty() {
                        return None;
                    }
                    let author = r
                        .get("user")
                        .and_then(|u| u.get("login"))
                        .and_then(Value::as_str);
                    let snippet: String = body.chars().take(500).collect();
                    Some(json!({
                        "author": author,
                        "state": r.get("state").and_then(Value::as_str),
                        "body": snippet,
                    }))
                })
                .collect();
            review_summary = Some(json!({
                "approved": approved,
                "changes_requested": changes,
                "comments": comments,
            }));
        }

        Ok(PullRequestStatusSync {
            status,
            ci_status,
            review_summary,
        })
    }
}

/// Провайдер GitLab REST API v4 (`gitlab.com` и self-hosted через `api_base_url`).
#[derive(Debug, Clone)]
pub struct GitLabProvider {
    base_url: String,
    allow_private: bool,
    timeout_seconds: u64,
}

impl GitLabProvider {
    /// Создаёт клиент GitLab REST API v4.
    pub fn new(base_url: impl Into<String>, allow_private: bool) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            allow_private,
            timeout_seconds: PROVIDER_TIMEOUT_SECONDS,
        }
    }

    fn headers(&self, token: Option<&str>) -> Result<HeaderMap> {
        let mut h = HeaderMap::new();
        h.insert(ACCEPT, HeaderValue::from_static("application/json"));
        h.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        if let Some(tok) = token.filter(|t| !t.is_empty()) {
            h.insert(HeaderName::from_static("private-token"), header_value(tok)?);
        }
        Ok(h)
    }

    #[allow(clippy::too_many_arguments)]
    fn parse_mr(
        &self,
        data: &Value,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef {
        let number = data.get("iid").and_then(Value::as_i64).map(|n| n as i32);
        let raw_state = data
            .get("state")
            .and_then(Value::as_str)
            .unwrap_or("opened");
        let status = if raw_state == "opened" {
            "open".to_string()
        } else {
            raw_state.to_string()
        };
        let ci_status = normalize_ci_state(
            data.get("head_pipeline")
                .and_then(|p| p.get("status"))
                .and_then(Value::as_str),
        );
        PullRequestRef {
            repository: repository.to_string(),
            number,
            url: validate_safe_https_url(data.get("web_url").and_then(Value::as_str)),
            title: data
                .get("title")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(title)
                .to_string(),
            head_branch: data
                .get("source_branch")
                .and_then(Value::as_str)
                .unwrap_or(head)
                .to_string(),
            base_branch: data
                .get("target_branch")
                .and_then(Value::as_str)
                .unwrap_or(base)
                .to_string(),
            created,
            status,
            ci_status,
            review_summary: None,
            draft: data.get("draft").and_then(Value::as_bool).unwrap_or(draft),
        }
    }
}

#[async_trait]
impl GitProvider for GitLabProvider {
    async fn upsert_pull_request(
        &self,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
        token: &str,
        draft: bool,
    ) -> Result<PullRequestRef> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(Some(token))?;
        let encoded = encode_gitlab_project(repository);
        let mr_url = format!("{}/projects/{encoded}/merge_requests", self.base_url);
        let mr_title = if draft && !title.to_ascii_lowercase().starts_with("draft:") {
            format!("Draft: {title}")
        } else {
            title.to_string()
        };

        let existing_resp = client
            .get(&mr_url)
            .headers(headers.clone())
            .query(&[
                ("state", "opened"),
                ("source_branch", head),
                ("target_branch", base),
            ])
            .send()
            .await
            .map_err(|_| provider_err("Провайдер GitLab недоступен"))?;

        if existing_resp.status().is_success()
            && let Ok(Value::Array(list)) = existing_resp.json::<Value>().await
            && let Some(first) = list.first()
            && let Some(iid) = first.get("iid").and_then(Value::as_i64)
        {
            let upd = client
                .put(format!("{mr_url}/{iid}"))
                .headers(headers.clone())
                .json(&json!({
                    "title": mr_title,
                    "description": body,
                    "target_branch": base,
                }))
                .send()
                .await
                .map_err(|_| provider_err("Провайдер GitLab недоступен"))?;
            if upd.status().is_success() {
                let data = upd
                    .json::<Value>()
                    .await
                    .map_err(|_| provider_err("GitLab вернул некорректный ответ"))?;
                return Ok(self.parse_mr(&data, repository, head, base, &mr_title, false, draft));
            }
        }

        let resp = client
            .post(&mr_url)
            .headers(headers)
            .json(&json!({
                "source_branch": head,
                "target_branch": base,
                "title": mr_title,
                "description": body,
            }))
            .send()
            .await
            .map_err(|_| provider_err("Провайдер GitLab недоступен"))?;

        if !resp.status().is_success() {
            return Err(provider_err(format!(
                "GitLab отклонил запрос: код {}",
                resp.status().as_u16()
            )));
        }
        let data = resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("GitLab вернул некорректный ответ"))?;
        if !data.is_object() {
            return Err(provider_err("GitLab вернул некорректный ответ"));
        }
        Ok(self.parse_mr(&data, repository, head, base, &mr_title, true, draft))
    }

    async fn check_access(&self, repository: &str, token: Option<&str>) -> RepositoryCheckResult {
        let client =
            match make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await
            {
                Ok(c) => c,
                Err(err) => {
                    return RepositoryCheckResult {
                        ok: false,
                        provider: GIT_PROVIDER_GITLAB.to_string(),
                        repository: Some(repository.to_string()),
                        default_branch: None,
                        permissions: BTreeMap::new(),
                        error_code: Some(err.code),
                        message: Some(err.message),
                    };
                }
            };
        let headers = match self.headers(token) {
            Ok(h) => h,
            Err(err) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITLAB.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some(err.code),
                    message: Some(err.message),
                };
            }
        };
        let encoded = encode_gitlab_project(repository);
        let url = format!("{}/projects/{encoded}", self.base_url);
        let resp = match client.get(&url).headers(headers).send().await {
            Ok(r) => r,
            Err(_) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITLAB.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some("provider_unreachable".to_string()),
                    message: Some("Не удалось подключиться к GitLab".to_string()),
                };
            }
        };
        let code = resp.status().as_u16();
        if code == 401 || code == 403 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITLAB.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("auth_failed".to_string()),
                message: Some(format!("Токен отклонён GitLab (HTTP {code})")),
            };
        }
        if code >= 400 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITLAB.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("provider_error".to_string()),
                message: Some(format!("GitLab вернул ошибку HTTP {code}")),
            };
        }
        let data = resp.json::<Value>().await.unwrap_or(Value::Null);
        let mut permissions = BTreeMap::new();
        permissions.insert("pull".to_string(), true);
        permissions.insert("push".to_string(), true);
        RepositoryCheckResult {
            ok: true,
            provider: GIT_PROVIDER_GITLAB.to_string(),
            repository: Some(repository.to_string()),
            default_branch: data
                .get("default_branch")
                .and_then(Value::as_str)
                .map(ToString::to_string),
            permissions,
            error_code: None,
            message: None,
        }
    }

    async fn fetch_pull_request_status(
        &self,
        repository: &str,
        number: i32,
        token: Option<&str>,
    ) -> Result<PullRequestStatusSync> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(token)?;
        let encoded = encode_gitlab_project(repository);
        let url = format!(
            "{}/projects/{encoded}/merge_requests/{number}",
            self.base_url
        );
        let resp = client
            .get(&url)
            .headers(headers)
            .send()
            .await
            .map_err(|_| provider_err("Провайдер GitLab недоступен"))?;
        if !resp.status().is_success() {
            return Err(provider_err(format!(
                "GitLab не вернул статус MR !{number}: HTTP {}",
                resp.status().as_u16()
            )));
        }
        let data = resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("GitLab вернул некорректный JSON"))?;
        let raw_state = data
            .get("state")
            .and_then(Value::as_str)
            .unwrap_or("opened");
        let status = if raw_state == "opened" {
            "open".to_string()
        } else {
            raw_state.to_string()
        };
        let ci_status = normalize_ci_state(
            data.get("head_pipeline")
                .and_then(|p| p.get("status"))
                .and_then(Value::as_str),
        );
        Ok(PullRequestStatusSync {
            status,
            ci_status,
            review_summary: None,
        })
    }
}

/// Провайдер Gitea / Forgejo REST API v1 (с per-repo `api_base_url`).
#[derive(Debug, Clone)]
pub struct GiteaProvider {
    base_url: String,
    allow_private: bool,
    timeout_seconds: u64,
}

impl GiteaProvider {
    /// Создаёт клиент Gitea / Forgejo REST API v1.
    pub fn new(base_url: impl Into<String>, allow_private: bool) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            allow_private,
            timeout_seconds: PROVIDER_TIMEOUT_SECONDS,
        }
    }

    fn headers(&self, token: Option<&str>) -> Result<HeaderMap> {
        let mut h = HeaderMap::new();
        h.insert(ACCEPT, HeaderValue::from_static("application/json"));
        h.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        if let Some(tok) = token.filter(|t| !t.is_empty()) {
            h.insert(AUTHORIZATION, header_value(&format!("token {tok}"))?);
        }
        Ok(h)
    }

    #[allow(clippy::too_many_arguments)]
    fn parse_pr(
        &self,
        data: &Value,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef {
        let number = data.get("number").and_then(Value::as_i64).map(|n| n as i32);
        let status = if data.get("merged").and_then(Value::as_bool).unwrap_or(false) {
            "merged".to_string()
        } else {
            data.get("state")
                .and_then(Value::as_str)
                .unwrap_or("open")
                .to_string()
        };
        PullRequestRef {
            repository: repository.to_string(),
            number,
            url: validate_safe_https_url(data.get("html_url").and_then(Value::as_str)),
            title: data
                .get("title")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(title)
                .to_string(),
            head_branch: data
                .get("head")
                .and_then(|h| h.get("ref"))
                .and_then(Value::as_str)
                .unwrap_or(head)
                .to_string(),
            base_branch: data
                .get("base")
                .and_then(|b| b.get("ref"))
                .and_then(Value::as_str)
                .unwrap_or(base)
                .to_string(),
            created,
            status,
            ci_status: None,
            review_summary: None,
            draft,
        }
    }
}

#[async_trait]
impl GitProvider for GiteaProvider {
    async fn upsert_pull_request(
        &self,
        repository: &str,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
        token: &str,
        draft: bool,
    ) -> Result<PullRequestRef> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(Some(token))?;
        let pr_url = format!("{}/repos/{repository}/pulls", self.base_url);
        let pr_title = if draft && !title.to_ascii_uppercase().starts_with("WIP:") {
            format!("WIP: {title}")
        } else {
            title.to_string()
        };

        let existing_resp = client
            .get(&pr_url)
            .headers(headers.clone())
            .query(&[("state", "open")])
            .send()
            .await
            .map_err(|_| provider_err("Провайдер Gitea недоступен"))?;

        if existing_resp.status().is_success()
            && let Ok(Value::Array(list)) = existing_resp.json::<Value>().await
        {
            for item in list {
                let h_ref = item
                    .get("head")
                    .and_then(|h| h.get("ref"))
                    .and_then(Value::as_str);
                let b_ref = item
                    .get("base")
                    .and_then(|b| b.get("ref"))
                    .and_then(Value::as_str);
                if h_ref == Some(head)
                    && b_ref == Some(base)
                    && let Some(pr_num) = item.get("number").and_then(Value::as_i64)
                {
                    let upd = client
                        .patch(format!("{pr_url}/{pr_num}"))
                        .headers(headers.clone())
                        .json(&json!({ "title": pr_title, "body": body, "base": base }))
                        .send()
                        .await
                        .map_err(|_| provider_err("Провайдер Gitea недоступен"))?;
                    if upd.status().is_success() {
                        let data = upd
                            .json::<Value>()
                            .await
                            .map_err(|_| provider_err("Gitea вернул некорректный ответ"))?;
                        return Ok(
                            self.parse_pr(&data, repository, head, base, &pr_title, false, draft)
                        );
                    }
                }
            }
        }

        let resp = client
            .post(&pr_url)
            .headers(headers)
            .json(&json!({
                "title": pr_title,
                "head": head,
                "base": base,
                "body": body,
            }))
            .send()
            .await
            .map_err(|_| provider_err("Провайдер Gitea недоступен"))?;
        if !resp.status().is_success() {
            return Err(provider_err(format!(
                "Gitea отклонил запрос: код {}",
                resp.status().as_u16()
            )));
        }
        let data = resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("Gitea вернул некорректный ответ"))?;
        if !data.is_object() {
            return Err(provider_err("Gitea вернул некорректный ответ"));
        }
        Ok(self.parse_pr(&data, repository, head, base, &pr_title, true, draft))
    }

    async fn check_access(&self, repository: &str, token: Option<&str>) -> RepositoryCheckResult {
        let client =
            match make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await
            {
                Ok(c) => c,
                Err(err) => {
                    return RepositoryCheckResult {
                        ok: false,
                        provider: GIT_PROVIDER_GITEA.to_string(),
                        repository: Some(repository.to_string()),
                        default_branch: None,
                        permissions: BTreeMap::new(),
                        error_code: Some(err.code),
                        message: Some(err.message),
                    };
                }
            };
        let headers = match self.headers(token) {
            Ok(h) => h,
            Err(err) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITEA.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some(err.code),
                    message: Some(err.message),
                };
            }
        };
        let url = format!("{}/repos/{repository}", self.base_url);
        let resp = match client.get(&url).headers(headers).send().await {
            Ok(r) => r,
            Err(_) => {
                return RepositoryCheckResult {
                    ok: false,
                    provider: GIT_PROVIDER_GITEA.to_string(),
                    repository: Some(repository.to_string()),
                    default_branch: None,
                    permissions: BTreeMap::new(),
                    error_code: Some("provider_unreachable".to_string()),
                    message: Some("Не удалось подключиться к Gitea".to_string()),
                };
            }
        };
        let code = resp.status().as_u16();
        if code == 401 || code == 403 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITEA.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("auth_failed".to_string()),
                message: Some(format!("Токен отклонён Gitea (HTTP {code})")),
            };
        }
        if code >= 400 {
            return RepositoryCheckResult {
                ok: false,
                provider: GIT_PROVIDER_GITEA.to_string(),
                repository: Some(repository.to_string()),
                default_branch: None,
                permissions: BTreeMap::new(),
                error_code: Some("provider_error".to_string()),
                message: Some(format!("Gitea вернул ошибку HTTP {code}")),
            };
        }
        let data = resp.json::<Value>().await.unwrap_or(Value::Null);
        let permissions = data
            .get("permissions")
            .and_then(Value::as_object)
            .map(|obj| {
                obj.iter()
                    .map(|(k, v)| (k.clone(), v.as_bool().unwrap_or(false)))
                    .collect()
            })
            .unwrap_or_default();
        RepositoryCheckResult {
            ok: true,
            provider: GIT_PROVIDER_GITEA.to_string(),
            repository: Some(repository.to_string()),
            default_branch: data
                .get("default_branch")
                .and_then(Value::as_str)
                .map(ToString::to_string),
            permissions,
            error_code: None,
            message: None,
        }
    }

    async fn fetch_pull_request_status(
        &self,
        repository: &str,
        number: i32,
        token: Option<&str>,
    ) -> Result<PullRequestStatusSync> {
        let client =
            make_pinned_git_client(&self.base_url, self.allow_private, self.timeout_seconds)
                .await?;
        let headers = self.headers(token)?;
        let url = format!("{}/repos/{repository}/pulls/{number}", self.base_url);
        let resp = client
            .get(&url)
            .headers(headers)
            .send()
            .await
            .map_err(|_| provider_err("Провайдер Gitea недоступен"))?;
        if !resp.status().is_success() {
            return Err(provider_err(format!(
                "Gitea не вернул статус PR #{number}: HTTP {}",
                resp.status().as_u16()
            )));
        }
        let data = resp
            .json::<Value>()
            .await
            .map_err(|_| provider_err("Gitea вернул некорректный JSON"))?;
        let status = if data.get("merged").and_then(Value::as_bool).unwrap_or(false) {
            "merged".to_string()
        } else {
            data.get("state")
                .and_then(Value::as_str)
                .unwrap_or("open")
                .to_string()
        };
        Ok(PullRequestStatusSync {
            status,
            ci_status: None,
            review_summary: None,
        })
    }
}

/// Создаёт экземпляр `GitProvider` по типу провайдера и per-repo `api_base_url`.
pub fn build_git_provider(
    provider: &str,
    api_base_url: Option<&str>,
    settings: &Settings,
) -> Arc<dyn GitProvider> {
    let allow_private =
        settings.agent_allow_private_provider_urls || settings.git_allow_local_repos;
    match provider {
        GIT_PROVIDER_GITLAB => {
            let base = api_base_url.unwrap_or(DEFAULT_GITLAB_API_URL);
            Arc::new(GitLabProvider::new(base, allow_private))
        }
        GIT_PROVIDER_GITEA => {
            let base = api_base_url.unwrap_or(DEFAULT_GITEA_API_URL);
            Arc::new(GiteaProvider::new(base, allow_private))
        }
        _ => {
            let configured_base = if settings.git_api_base_url.trim().is_empty() {
                None
            } else {
                Some(settings.git_api_base_url.as_str())
            };
            let base = api_base_url
                .or(configured_base)
                .unwrap_or(DEFAULT_GITHUB_API_URL);
            Arc::new(GitHubProvider::new(base, allow_private))
        }
    }
}

// --- `GitToolService` для git-тулзов хода ---

struct WorktreeContext {
    config: HostRepositoryConfig,
    workspace_path: PathBuf,
    mirror_path: PathBuf,
    branch: String,
    base_commit: String,
    mount_mode: String,
    sandbox: Arc<SandboxManagerImpl>,
}

/// Сервис git-тулзов хода: status, diff, log, commit, push и upsert PR.
pub struct GitToolService {
    pool: PgPool,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    git: Arc<HostGitService>,
    provider_override: Option<Arc<dyn GitProvider>>,
}

impl std::fmt::Debug for GitToolService {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GitToolService")
            .field("has_provider_override", &self.provider_override.is_some())
            .finish()
    }
}

impl GitToolService {
    /// Создаёт сервис git-тулзов.
    pub fn new(
        pool: PgPool,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        git: Arc<HostGitService>,
    ) -> Self {
        Self {
            pool,
            settings,
            keyring,
            git,
            provider_override: None,
        }
    }

    /// Подменяет `GitProvider` (удобно для модульных и контрактных тестов).
    pub fn with_provider_override(mut self, provider: Arc<dyn GitProvider>) -> Self {
        self.provider_override = Some(provider);
        self
    }

    /// `git status --porcelain --branch` внутри контейнера песочницы через `SandboxAgentClient`.
    pub async fn status(&self, ctx: &ToolExecContext) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        let agent = wt.sandbox.agent_client(ctx).await?;
        let res = agent.git_status().await?;
        let raw = if !res.output.trim().is_empty() {
            res.output.trim().to_string()
        } else if res.clean {
            String::new()
        } else {
            let mut lines = Vec::new();
            if !res.branch.is_empty() {
                lines.push(format!("## {}", res.branch));
            }
            for f in &res.staged {
                lines.push(format!("M  {f}"));
            }
            for f in &res.unstaged {
                lines.push(format!(" M {f}"));
            }
            for f in &res.untracked {
                lines.push(format!("?? {f}"));
            }
            lines.join("\n")
        };
        let text = if raw.is_empty() {
            "Рабочая копия чистая".to_string()
        } else {
            self.redact_git_text(&wt.config, &raw)
        };
        Ok(ToolExecResult::ok(text))
    }

    /// `git diff` внутри контейнера песочницы через `SandboxAgentClient`.
    pub async fn diff(
        &self,
        ctx: &ToolExecContext,
        path: Option<&str>,
        cached: bool,
    ) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        let agent = wt.sandbox.agent_client(ctx).await?;
        let res = agent
            .git_diff(cached, path.filter(|s| !s.is_empty()))
            .await?;
        let trimmed = res.diff.trim();
        let text = if trimmed.is_empty() {
            "Изменений нет".to_string()
        } else {
            self.redact_git_text(&wt.config, trimmed)
        };
        Ok(ToolExecResult::ok(text))
    }

    /// `git log` внутри контейнера песочницы через `SandboxAgentClient`.
    pub async fn log(&self, ctx: &ToolExecContext, limit: usize) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        let count = limit.clamp(1, MAX_LOG_LIMIT);
        let agent = wt.sandbox.agent_client(ctx).await?;
        let res = agent.git_log(Some(count)).await?;
        let raw = if !res.output.trim().is_empty() {
            res.output.trim().to_string()
        } else {
            res.commits
                .iter()
                .map(|c| format!("{} {} {} {}", c.short_sha, c.date, c.author, c.subject))
                .collect::<Vec<_>>()
                .join("\n")
        };
        let text = if raw.trim().is_empty() {
            "Журнал коммитов пуст".to_string()
        } else {
            self.redact_git_text(&wt.config, raw.trim())
        };
        Ok(ToolExecResult::ok(text))
    }

    /// Создаёт коммит в ветке песочницы через `SandboxAgentClient` и обновляет метаданные задачи.
    pub async fn commit(
        &self,
        ctx: &ToolExecContext,
        message: &str,
        paths: Option<&[String]>,
    ) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        if wt.mount_mode == "bind" {
            self.git
                .verify_git_file(&wt.workspace_path, &wt.mirror_path)?;
        }
        let agent = wt.sandbox.agent_client(ctx).await?;
        let res = agent
            .git_commit(
                message,
                paths,
                Some(&self.settings.git_author_name),
                Some(&self.settings.git_author_email),
            )
            .await?;
        let sha = res.commit_sha;
        if let Some(hook) = ctx.services.task_git_hook.as_deref() {
            let mut tx = self.pool.begin().await?;
            hook.on_commit_recorded(&mut tx, ctx.session_id, &wt.branch, &sha)
                .await?;
            tx.commit().await?;
        }
        Ok(ToolExecResult::ok(format!("Коммит создан: {sha}")))
    }

    /// Публикует ветку агента в удалённый репозиторий (защищённые ветки строго заблокированы).
    pub async fn push(
        &self,
        ctx: &ToolExecContext,
        branch: Option<&str>,
    ) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        let target = branch.unwrap_or(&wt.branch);
        Self::require_sandbox_branch(target, Some(&wt.config.default_branch))?;
        if wt.mount_mode == "volume" {
            let _ = wt.sandbox.sync_volume_to_mirror().await?;
        } else {
            self.git
                .verify_git_file(&wt.workspace_path, &wt.mirror_path)?;
        }
        self.git
            .publish_branch(&wt.mirror_path, target, &wt.base_commit, &wt.config)
            .await?;
        Ok(ToolExecResult::ok(format!("Ветка опубликована: {target}")))
    }

    /// Публикует ветку и идемпотентно открывает/обновляет PR через провайдера.
    pub async fn open_pr(
        &self,
        ctx: &ToolExecContext,
        title: &str,
        body: &str,
        base: Option<&str>,
        draft: bool,
    ) -> Result<ToolExecResult> {
        let wt = self.worktree(ctx).await?;
        let base_branch = base.unwrap_or(&wt.config.default_branch);
        let token = wt
            .config
            .token
            .as_deref()
            .filter(|t| !t.is_empty())
            .ok_or_else(|| AppError::validation("Токен репозитория не настроен"))?;
        Self::require_sandbox_branch(&wt.branch, Some(&wt.config.default_branch))?;
        if wt.mount_mode == "volume" {
            let _ = wt.sandbox.sync_volume_to_mirror().await?;
        } else {
            self.git
                .verify_git_file(&wt.workspace_path, &wt.mirror_path)?;
        }
        self.require_branch(&wt.mirror_path, base_branch).await?;
        self.git
            .publish_branch(&wt.mirror_path, &wt.branch, &wt.base_commit, &wt.config)
            .await?;

        let repository = repository_slug(&wt.config.url)?;
        let provider = self.resolve_provider(&wt.config);
        let pr_ref = match provider
            .upsert_pull_request(
                &repository,
                &wt.branch,
                base_branch,
                title,
                body,
                token,
                draft,
            )
            .await
        {
            Ok(r) => r,
            Err(err) => {
                metrics().inc_counter("git_pull_requests_total", &[("result", "error")]);
                return Err(err);
            }
        };

        {
            let mut tx = self.pool.begin().await?;
            let _ = upsert_pull_request_record(
                &mut tx,
                UpsertPullRequestInput {
                    workspace_id: ctx.workspace_id,
                    project_id: ctx.project_id,
                    provider: wt.config.provider.clone(),
                    repository: repository.clone(),
                    head_branch: pr_ref.head_branch.clone(),
                    base_branch: pr_ref.base_branch.clone(),
                    title: pr_ref.title.clone(),
                    number: pr_ref.number,
                    url: pr_ref.url.clone(),
                    session_id: Some(ctx.session_id),
                    turn_id: Some(ctx.turn_id),
                    task_id: None,
                    status: pr_ref.status.clone(),
                    ci_status: pr_ref.ci_status.clone(),
                    review_summary: pr_ref.review_summary.clone(),
                },
                ctx.services.task_git_hook.as_deref(),
            )
            .await?;
            tx.commit().await?;
        }
        metrics().inc_counter("git_pull_requests_total", &[("result", "success")]);

        let location = if let Some(url) = &pr_ref.url {
            url.clone()
        } else if let Some(num) = pr_ref.number {
            format!("#{num}")
        } else {
            repository
        };
        let verb = if pr_ref.created {
            "открыт"
        } else {
            "обновлён"
        };
        Ok(ToolExecResult::ok(format!(
            "Pull request {verb}: {location} (ветка {} -> {})",
            pr_ref.head_branch, pr_ref.base_branch
        )))
    }

    fn resolve_provider(&self, cfg: &HostRepositoryConfig) -> Arc<dyn GitProvider> {
        if let Some(p) = &self.provider_override {
            return Arc::clone(p);
        }
        build_git_provider(&cfg.provider, cfg.api_base_url.as_deref(), &self.settings)
    }

    async fn worktree(&self, ctx: &ToolExecContext) -> Result<WorktreeContext> {
        let row = {
            let mut conn = self.pool.acquire().await?;
            get_repository(&mut conn, ctx.project_id).await?
        }
        .ok_or_else(|| AppError::validation("Репозиторий проекта не настроен"))?;
        let config = decrypt_repository_config(&row, &self.keyring)?;
        let sandbox = Arc::clone(ctx.services.sandbox.as_ref().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "Песочница недоступна: нет рабочей копии",
            )
        })?);
        let info = sandbox.ensure(ctx).await?;
        let branch = info
            .branch
            .unwrap_or_else(|| session_branch(ctx.session_id));
        let base_commit = info.base_commit.unwrap_or_default();
        let mirror_path = self.git.mirror_path(ctx.project_id);
        if info.mount_mode == "bind" {
            self.git
                .verify_git_file(&info.workspace_path, &mirror_path)?;
        }
        Ok(WorktreeContext {
            config,
            workspace_path: info.workspace_path,
            mirror_path,
            branch,
            base_commit,
            mount_mode: info.mount_mode,
            sandbox,
        })
    }

    fn require_sandbox_branch(branch: &str, default_branch: Option<&str>) -> Result<()> {
        if is_protected_branch(branch, default_branch) || !is_agent_owned_branch(branch) {
            return Err(forbidden_code(
                "git_push_rejected",
                "Публикуются только ветки агента (berry/*, agent/*); защищённые ветки заблокированы",
            ));
        }
        Ok(())
    }

    async fn require_branch(&self, mirror_path: &std::path::Path, branch: &str) -> Result<()> {
        let ref_name = format!("refs/heads/{branch}");
        let res = self
            .git
            .run_git(
                &[
                    "-C",
                    &mirror_path.to_string_lossy(),
                    "show-ref",
                    "--verify",
                    "--quiet",
                    "--",
                    &ref_name,
                ],
                mirror_path,
                None,
            )
            .await?;
        if !res.success() {
            return Err(forbidden_code(
                "git_push_rejected",
                format!("Ветка-приёмник не найдена в зеркале: {branch}"),
            ));
        }
        Ok(())
    }

    fn redact_git_text(&self, cfg: &HostRepositoryConfig, raw: &str) -> String {
        if let Some(tok) = cfg.token.as_deref().filter(|t| !t.is_empty()) {
            redact_str_with_secrets(raw, &[tok.to_string()])
        } else {
            redact_str(raw)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repository_slug_extracts_and_blocks_traversal() {
        assert_eq!(
            repository_slug("https://github.com/acme/berry.git").unwrap(),
            "acme/berry"
        );
        assert_eq!(
            repository_slug("https://gitlab.example.com/group/sub/repo.git").unwrap(),
            "group/sub/repo"
        );
        assert_eq!(
            repository_slug("git@github.com:acme/berry.git").unwrap(),
            "acme/berry"
        );
        assert!(repository_slug("https://github.com/acme/../secret").is_err());
        assert!(repository_slug("https://github.com/acme/repo?foo=bar").is_err());
        assert!(repository_slug("https://github.com/acme/repo\nX").is_err());
    }

    #[test]
    fn ssrf_validation_for_repository_and_api_urls() {
        assert!(
            validate_repository_url("https://github.com/acme/berry.git", false, true, false)
                .is_ok()
        );
        assert!(
            validate_repository_url("http://github.com/acme/berry.git", false, true, false)
                .is_err()
        );
        assert!(
            validate_repository_url("https://localhost/acme/berry.git", false, false, false)
                .is_err()
        );
        assert!(
            validate_repository_url("https://169.254.169.254/latest", false, false, false).is_err()
        );
        assert!(
            validate_repository_url(
                "https://user:pass@github.com/acme/berry",
                false,
                false,
                false
            )
            .is_err()
        );
        assert!(validate_repository_url("ext::sh -c id", false, false, false).is_err());
        assert!(validate_repository_url("git://127.0.0.1/a/b", false, false, false).is_err());
        assert!(validate_repository_url("git://127.0.0.1/a/b", true, false, true).is_err());
        assert!(validate_repository_url("ssh://169.254.169.254/a/b", false, false, false).is_err());
        assert!(validate_repository_url("ssh://169.254.169.254/a/b", true, false, true).is_err());
        assert!(
            validate_repository_url("git@169.254.169.254:org/repo", false, false, false).is_err()
        );
        assert!(
            validate_repository_url("git@169.254.169.254:org/repo", true, false, true).is_err()
        );
        assert!(
            validate_repository_url("git@github.com:org/repo.git", false, false, false).is_err()
        );
        assert!(
            validate_repository_url("http://github.com/acme/berry.git", false, false, false)
                .is_err()
        );
        assert!(
            validate_repository_url("http://127.0.0.1:3000/acme/berry.git", false, false, true)
                .is_ok()
        );
        assert!(validate_repository_url("/tmp/local-repo", true, false, false).is_ok());
        assert!(validate_repository_url("/tmp/local-repo", true, true, false).is_err());
        assert!(validate_api_base_url(Some("https://10.0.0.1/api"), false, false).is_err());
        assert_eq!(
            validate_api_base_url(Some("https://git.example.com/api/v1/"), false, true)
                .unwrap()
                .as_deref(),
            Some("https://git.example.com/api/v1")
        );
    }

    #[tokio::test]
    async fn validate_repository_url_dns_rejects_dangerous_schemes_and_private_ips() {
        let settings = Settings {
            agent_allow_private_provider_urls: false,
            git_allow_local_repos: false,
            ..Default::default()
        };

        assert!(
            validate_repository_url_dns("git://127.0.0.1/a/b", &settings)
                .await
                .is_err()
        );
        assert!(
            validate_repository_url_dns("ssh://169.254.169.254/a/b", &settings)
                .await
                .is_err()
        );
        assert!(
            validate_repository_url_dns("git@169.254.169.254:org/repo", &settings)
                .await
                .is_err()
        );
        assert!(
            validate_repository_url_dns("https://169.254.169.254/org/repo", &settings)
                .await
                .is_err()
        );
        assert!(
            validate_repository_url_dns("https://127.0.0.1/org/repo", &settings)
                .await
                .is_err()
        );
    }

    #[test]
    fn safe_https_url_blocks_xss_schemes() {
        assert_eq!(
            validate_safe_https_url(Some("https://github.com/a/b/pull/1")).as_deref(),
            Some("https://github.com/a/b/pull/1")
        );
        assert_eq!(validate_safe_https_url(Some("javascript:alert(1)")), None);
        assert_eq!(validate_safe_https_url(Some("data:text/html,hi")), None);
    }

    #[test]
    fn ci_status_normalization_matches_providers() {
        assert_eq!(
            normalize_ci_state(Some("success")).as_deref(),
            Some("passed")
        );
        assert_eq!(
            normalize_ci_state(Some("FAILED")).as_deref(),
            Some("failed")
        );
        assert_eq!(
            normalize_ci_state(Some("in_progress")).as_deref(),
            Some("running")
        );
        assert_eq!(
            normalize_ci_state(Some("pending")).as_deref(),
            Some("pending")
        );
        assert_eq!(
            normalize_ci_state(Some("mystery")).as_deref(),
            Some("unknown")
        );
        assert_eq!(normalize_ci_state(None), None);
    }

    #[test]
    fn webhook_signature_verification_for_github_gitea_gitlab() {
        let secret = "whsec_super_secret";
        let body = br#"{"action":"opened"}"#;
        let mut mac = HmacSha256::new_from_slice(secret.as_bytes()).unwrap();
        mac.update(body);
        let hex_sig = hex::encode(mac.finalize().into_bytes());

        assert!(verify_webhook_signature(
            GIT_PROVIDER_GITHUB,
            secret,
            body,
            &format!("sha256={hex_sig}")
        ));
        assert!(!verify_webhook_signature(
            GIT_PROVIDER_GITHUB,
            secret,
            body,
            &hex_sig
        ));
        assert!(verify_webhook_signature(
            GIT_PROVIDER_GITEA,
            secret,
            body,
            &hex_sig
        ));
        assert!(verify_webhook_signature(
            GIT_PROVIDER_GITLAB,
            secret,
            body,
            secret
        ));
        assert!(!verify_webhook_signature(
            GIT_PROVIDER_GITLAB,
            secret,
            body,
            "wrong"
        ));
    }

    #[test]
    fn encode_gitlab_project_escapes_slashes() {
        assert_eq!(
            encode_gitlab_project("group/sub/repo-1.2"),
            "group%2Fsub%2Frepo-1.2"
        );
    }
}
