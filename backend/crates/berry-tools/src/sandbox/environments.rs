//! Среды выполнения проектов (`project_environments`): CRUD, Phase 1 сборка/прогрев
//! строго из `default_branch` через Berry Egress Proxy (только при `approved_by IS NOT NULL`)
//! и Phase 2 sidecar-контейнеры в изолированной `--internal` сети.

use std::collections::{BTreeMap, HashSet};
use std::io::Cursor;
use std::path::{Component, Path, PathBuf};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, CryptoKeyring, Result, Settings, redact_str};
use berry_events::{PublishInput, publish_event};
use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::contracts::{
    ENV_BUILD_BUILDING, ENV_BUILD_FAILED, ENV_BUILD_IDLE, ENV_BUILD_READY, EVENT_ENVIRONMENT_BUILT,
    EVENT_ENVIRONMENT_CONFIGURED,
};
use crate::egress_proxy::{proxy_env_with_domains, resolve_egress_policy_secret};
use crate::git::{decrypt_repository_config, get_repository};
use crate::sandbox::daemon::{
    DAEMON_TIMEOUT_SECS, DockerCli, MANAGED_LABEL, NETWORK_PREFIX, RESOURCE_KIND_ENV_IMAGE,
    RESOURCE_KIND_LABEL, RESOURCE_KIND_SIDECAR, RUN_ID_LABEL,
};
use crate::sandbox::git_mirror::HostGitService;

/// Максимальная длина сохраняемого лога сборки среды (32 КиБ).
pub const MAX_BUILD_LOG_CHARS: usize = 32_768;
/// Таймаут ожидания готовности одного sidecar-контейнера.
pub const SIDECAR_READY_TIMEOUT_SECS: u64 = 30;
const BUILD_TIMEOUT_SECS: u64 = 600;

static IMAGE_REF_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}$").expect("image ref regex")
});
static SIDECAR_NAME_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9-]{0,31}$").expect("sidecar name regex"));
static CPU_LIMIT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[0-9]+(\.[0-9]+)?$").expect("cpu limit regex"));
static ENV_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*$").expect("env key regex"));

/// Конфигурация sidecar-сервиса для `--internal` сети песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SidecarConfig {
    pub name: String,
    pub image: String,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub command: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ready_cmd: Option<String>,
}

/// Строка таблицы `project_environments`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ProjectEnvironment {
    pub id: Uuid,
    pub project_id: Uuid,
    pub base_image: String,
    pub dockerfile_path: Option<String>,
    pub build_context: Option<String>,
    #[sqlx(json)]
    pub setup_commands: Vec<String>,
    #[sqlx(json)]
    pub cache_paths: Vec<String>,
    #[sqlx(json)]
    pub sidecars: Vec<SidecarConfig>,
    pub cpu_limit: String,
    pub memory_mb: i32,
    pub disk_quota_mb: i32,
    pub pids_limit: i32,
    #[sqlx(json)]
    pub allowed_domains: Vec<String>,
    pub built_image_tag: Option<String>,
    pub built_commit_sha: Option<String>,
    pub build_status: String,
    pub build_log: Option<String>,
    pub approved_by: Option<Uuid>,
    pub approved_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Входные данные для создания или обновления среды выполнения проекта.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UpsertEnvironmentInput {
    pub base_image: String,
    pub dockerfile_path: Option<String>,
    pub build_context: Option<String>,
    #[serde(default)]
    pub setup_commands: Vec<String>,
    #[serde(default)]
    pub cache_paths: Vec<String>,
    #[serde(default)]
    pub sidecars: Vec<SidecarConfig>,
    pub cpu_limit: String,
    pub memory_mb: i32,
    pub disk_quota_mb: i32,
    pub pids_limit: i32,
    #[serde(default)]
    pub allowed_domains: Vec<String>,
}

impl Default for UpsertEnvironmentInput {
    fn default() -> Self {
        Self {
            base_image: "alpine:3.20".to_string(),
            dockerfile_path: None,
            build_context: None,
            setup_commands: Vec::new(),
            cache_paths: Vec::new(),
            sidecars: Vec::new(),
            cpu_limit: "1.0".to_string(),
            memory_mb: 1024,
            disk_quota_mb: 4096,
            pids_limit: 256,
            allowed_domains: Vec::new(),
        }
    }
}

/// Итог Phase 1 сборки/прогрева среды выполнения проекта.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EnvironmentBuildResult {
    pub ok: bool,
    pub build_status: String,
    pub built_image_tag: Option<String>,
    pub built_commit_sha: Option<String>,
    pub build_log: String,
}

const ENV_COLUMNS: &str = "id, project_id, base_image, dockerfile_path, build_context, \
                           setup_commands, cache_paths, sidecars, cpu_limit, memory_mb, \
                           disk_quota_mb, pids_limit, allowed_domains, built_image_tag, \
                           built_commit_sha, build_status, build_log, approved_by, approved_at, \
                           created_at, updated_at";

fn validate_image_ref(raw: &str, field: &str) -> Result<String> {
    let cleaned = raw.trim();
    if cleaned.is_empty() || cleaned.starts_with('-') || !IMAGE_REF_RE.is_match(cleaned) {
        return Err(AppError::validation(format!(
            "Некорректное имя OCI-образа в поле {field}"
        )));
    }
    Ok(cleaned.to_string())
}

fn validate_relative_path(raw: Option<&str>, field: &str) -> Result<Option<String>> {
    let Some(s) = raw.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    if s.starts_with('/') || s.starts_with('-') || s.starts_with('~') {
        return Err(AppError::validation(format!(
            "Поле {field} должно быть относительным путём внутри репозитория"
        )));
    }
    for comp in Path::new(s).components() {
        if matches!(
            comp,
            Component::ParentDir | Component::RootDir | Component::Prefix(_)
        ) {
            return Err(AppError::validation(format!(
                "Поле {field} должно быть относительным путём внутри репозитория"
            )));
        }
    }
    Ok(Some(s.to_string()))
}

fn validate_sidecars(raw: &[SidecarConfig]) -> Result<Vec<SidecarConfig>> {
    if raw.len() > 8 {
        return Err(AppError::validation(
            "Допускается не более 8 sidecar-сервисов на проект",
        ));
    }
    let mut seen = HashSet::new();
    let mut out = Vec::with_capacity(raw.len());
    for item in raw {
        let name = item.name.trim().to_ascii_lowercase();
        if !SIDECAR_NAME_RE.is_match(&name) {
            return Err(AppError::validation(format!(
                "Недопустимое DNS-имя sidecar-сервиса: '{name}'"
            )));
        }
        if !seen.insert(name.clone()) {
            return Err(AppError::validation(format!(
                "Повторяющееся имя sidecar-сервиса: {name}"
            )));
        }
        let image = validate_image_ref(&item.image, &format!("sidecars[{name}].image"))?;
        let mut env_clean = BTreeMap::new();
        for (k, v) in &item.env {
            if !ENV_KEY_RE.is_match(k) {
                return Err(AppError::validation(format!(
                    "Недопустимое имя переменной env у sidecar {name}: '{k}'"
                )));
            }
            env_clean.insert(k.clone(), v.clone());
        }
        let ready_cmd = item
            .ready_cmd
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let command = item.command.clone().filter(|c| !c.is_empty());
        out.push(SidecarConfig {
            name,
            image,
            env: env_clean,
            command,
            ready_cmd,
        });
    }
    Ok(out)
}

/// Возвращает конфигурацию среды выполнения проекта (если настроена).
pub async fn get_environment(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Option<ProjectEnvironment>> {
    let sql = format!("SELECT {ENV_COLUMNS} FROM project_environments WHERE project_id = $1");
    let row = sqlx::query_as(&sql)
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает список настроенных сред выполнения всех проектов workspace.
pub async fn list_project_environments(
    conn: &mut PgConnection,
    workspace_id: Uuid,
) -> Result<Vec<ProjectEnvironment>> {
    let sql = "SELECT e.id, e.project_id, e.base_image, e.dockerfile_path, e.build_context, \
                e.setup_commands, e.cache_paths, e.sidecars, e.cpu_limit, e.memory_mb, \
                e.disk_quota_mb, e.pids_limit, e.allowed_domains, e.built_image_tag, \
                e.built_commit_sha, e.build_status, e.build_log, e.approved_by, e.approved_at, \
                e.created_at, e.updated_at \
         FROM project_environments e \
         JOIN projects p ON p.id = e.project_id \
         WHERE p.workspace_id = $1 \
         ORDER BY e.updated_at DESC";
    let rows = sqlx::query_as(sql)
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Создаёт или обновляет одобренную администратором среду выполнения проекта
/// и публикует аудиторское событие `environment.configured`.
pub async fn upsert_environment(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    approved_by: Option<Uuid>,
    input: &UpsertEnvironmentInput,
) -> Result<ProjectEnvironment> {
    let base_image = validate_image_ref(&input.base_image, "base_image")?;
    let dockerfile_path =
        validate_relative_path(input.dockerfile_path.as_deref(), "dockerfile_path")?;
    let build_context = validate_relative_path(input.build_context.as_deref(), "build_context")?;

    let cpu_limit = input.cpu_limit.trim().to_string();
    let cpu_val = cpu_limit.parse::<f64>().unwrap_or(0.0);
    if !CPU_LIMIT_RE.is_match(&cpu_limit) || cpu_val <= 0.0 || cpu_val > 32.0 {
        return Err(AppError::validation(
            "cpu_limit должен быть числом в диапазоне (0, 32]",
        ));
    }
    if !(128..=65_536).contains(&input.memory_mb) {
        return Err(AppError::validation(
            "memory_mb должен быть в диапазоне 128..65536",
        ));
    }
    if !(256..=102_400).contains(&input.disk_quota_mb) {
        return Err(AppError::validation(
            "disk_quota_mb должен быть в диапазоне 256..102400",
        ));
    }
    if !(32..=8_192).contains(&input.pids_limit) {
        return Err(AppError::validation(
            "pids_limit должен быть в диапазоне 32..8192",
        ));
    }

    let sidecars = validate_sidecars(&input.sidecars)?;
    let setup_commands: Vec<String> = input
        .setup_commands
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect();
    let cache_paths: Vec<String> = input
        .cache_paths
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect();
    let allowed_domains: Vec<String> = input
        .allowed_domains
        .iter()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();

    let now = Utc::now();
    let existing = get_environment(conn, project_id).await?;
    let row: ProjectEnvironment = if let Some(prev) = existing {
        let next_approved_by = approved_by.or(prev.approved_by);
        let next_approved_at = if approved_by.is_some() {
            Some(now)
        } else {
            prev.approved_at
        };
        let sql = format!(
            "UPDATE project_environments \
             SET base_image = $2, dockerfile_path = $3, build_context = $4, \
                 setup_commands = $5, cache_paths = $6, sidecars = $7, \
                 cpu_limit = $8, memory_mb = $9, disk_quota_mb = $10, pids_limit = $11, \
                 allowed_domains = $12, approved_by = $13, approved_at = $14, updated_at = $15 \
             WHERE id = $1 \
             RETURNING {ENV_COLUMNS}"
        );
        sqlx::query_as(&sql)
            .bind(prev.id)
            .bind(&base_image)
            .bind(&dockerfile_path)
            .bind(&build_context)
            .bind(sqlx::types::Json(&setup_commands))
            .bind(sqlx::types::Json(&cache_paths))
            .bind(sqlx::types::Json(&sidecars))
            .bind(&cpu_limit)
            .bind(input.memory_mb)
            .bind(input.disk_quota_mb)
            .bind(input.pids_limit)
            .bind(sqlx::types::Json(&allowed_domains))
            .bind(next_approved_by)
            .bind(next_approved_at)
            .bind(now)
            .fetch_one(&mut *conn)
            .await?
    } else {
        let id = Uuid::new_v4();
        let approved_at = approved_by.map(|_| now);
        let sql = format!(
            "INSERT INTO project_environments ( \
                 id, project_id, base_image, dockerfile_path, build_context, \
                 setup_commands, cache_paths, sidecars, cpu_limit, memory_mb, \
                 disk_quota_mb, pids_limit, allowed_domains, build_status, \
                 approved_by, approved_at, created_at, updated_at \
             ) VALUES ( \
                 $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $17 \
             ) RETURNING {ENV_COLUMNS}"
        );
        sqlx::query_as(&sql)
            .bind(id)
            .bind(project_id)
            .bind(&base_image)
            .bind(&dockerfile_path)
            .bind(&build_context)
            .bind(sqlx::types::Json(&setup_commands))
            .bind(sqlx::types::Json(&cache_paths))
            .bind(sqlx::types::Json(&sidecars))
            .bind(&cpu_limit)
            .bind(input.memory_mb)
            .bind(input.disk_quota_mb)
            .bind(input.pids_limit)
            .bind(sqlx::types::Json(&allowed_domains))
            .bind(ENV_BUILD_IDLE)
            .bind(approved_by)
            .bind(approved_at)
            .bind(now)
            .fetch_one(&mut *conn)
            .await?
    };

    let ev = PublishInput::new(
        EVENT_ENVIRONMENT_CONFIGURED,
        format!("environment:{}:configured:{}", row.id, Uuid::new_v4()),
        json!({
            "entity_type": "project_environment",
            "entity_id": row.id.to_string(),
            "project_id": project_id.to_string(),
            "base_image": row.base_image,
            "sidecars_count": row.sidecars.len(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(row)
}

/// Phase 1 Build/Warm: собирает OCI-образ среды выполнения строго из `default_branch`
/// (исключительно при `approved_by IS NOT NULL`) через сеть Berry Egress Proxy.
///
/// Весь Docker/Git I/O выполняется полностью вне транзакции БД.
pub async fn build_environment(
    pool: &PgPool,
    settings: &Settings,
    keyring: &CryptoKeyring,
    docker: &DockerCli,
    git_service: Option<&HostGitService>,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<EnvironmentBuildResult> {
    // Фаза 1 (короткая tx): проверяем одобрение и ставим build_status = 'building'.
    let mut tx = pool.begin().await?;
    let env_row = get_environment(&mut tx, project_id)
        .await?
        .ok_or_else(|| AppError::not_found("Среда выполнения проекта не настроена"))?;
    if env_row.approved_by.is_none() {
        return Err(AppError::conflict(
            "Сборка среды запрещена: конфигурация не одобрена администратором",
        ));
    }
    let repo_row = get_repository(&mut tx, project_id).await?;
    let repo_cfg = match repo_row {
        Some(ref r) => Some(decrypt_repository_config(r, keyring)?),
        None => None,
    };

    sqlx::query("UPDATE project_environments SET build_status = $2, updated_at = $3 WHERE id = $1")
        .bind(env_row.id)
        .bind(ENV_BUILD_BUILDING)
        .bind(Utc::now())
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;

    // Фаза 2 (вне транзакции БД): чекаут строго `default_branch` и docker build через egress proxy.
    let mut image_tag = format!(
        "berry-env-{}:latest",
        &project_id.simple().to_string()[..12]
    );
    let mut commit_sha: Option<String> = None;
    let mut logs_parts: Vec<String> = Vec::new();
    let policy_secret = resolve_egress_policy_secret(settings);
    let proxy_vars = match settings
        .sandbox_egress_proxy_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(url) => {
            proxy_env_with_domains(url, "", &env_row.allowed_domains, policy_secret.as_deref())?
        }
        None => std::collections::HashMap::new(),
    };

    let build_network = if proxy_vars.is_empty() {
        "none".to_string()
    } else {
        settings.sandbox_egress_network.clone()
    };

    let build_outcome: Result<()> = async {
        let tmpdir = tempfile::Builder::new()
            .prefix("berry-env-build-")
            .tempdir()
            .map_err(|err| {
                AppError::internal(format!("Не удалось создать tmpdir сборки: {err}"))
            })?;
        let build_root = tmpdir.path();

        if let (Some(cfg), Some(git)) = (repo_cfg.as_ref(), git_service) {
            // СТРОГО default_branch: ветки агента никогда не участвуют в Phase 1 сборке.
            let mirror = git.ensure_mirror(cfg).await?;
            let sha = git.rev_parse(&mirror, &cfg.default_branch).await?;
            commit_sha = Some(sha);

            let mirror_str = mirror.to_string_lossy().into_owned();
            let arch = git
                .run_git(
                    &[
                        "-C",
                        &mirror_str,
                        "archive",
                        "--format=tar",
                        &cfg.default_branch,
                    ],
                    &mirror,
                    None,
                )
                .await?;
            if !arch.success() {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    "Не удалось извлечь исходный код default_branch для сборки среды",
                ));
            }
            extract_tar_safely(&arch.stdout, build_root)?;
        }

        if let Some(df_rel) = env_row.dockerfile_path.as_deref() {
            let ctx_rel = env_row.build_context.as_deref().unwrap_or(".");
            let (df_full, ctx_full) = resolve_build_paths(build_root, df_rel, ctx_rel)?;
            let mut build_args = vec![
                "build".to_string(),
                "-t".to_string(),
                image_tag.clone(),
                "-f".to_string(),
                df_full.to_string_lossy().into_owned(),
                "--label".to_string(),
                format!("{MANAGED_LABEL}=true"),
                "--label".to_string(),
                format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_ENV_IMAGE}"),
                "--network".to_string(),
                build_network.clone(),
            ];
            for (k, v) in &proxy_vars {
                build_args.extend(["--build-arg".to_string(), format!("{k}={v}")]);
            }
            build_args.push(ctx_full.to_string_lossy().into_owned());
            let res = docker
                .run_docker(&build_args, None, Duration::from_secs(BUILD_TIMEOUT_SECS))
                .await?;
            logs_parts.push(res.stdout_lossy());
            logs_parts.push(res.stderr_lossy());
            if !res.success() {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    "Сборка Dockerfile завершилась с ошибкой",
                ));
            }
        } else if !env_row.setup_commands.is_empty() {
            let mut lines = vec![
                format!("FROM {}", env_row.base_image),
                "WORKDIR /workspace".to_string(),
            ];
            for k in proxy_vars.keys() {
                lines.push(format!("ARG {k}"));
            }
            if repo_cfg.is_some() {
                lines.push("COPY . /workspace".to_string());
            }
            for cmd in &env_row.setup_commands {
                lines.push(format!("RUN {cmd}"));
            }
            let gen_df = build_root.join(".berry.Dockerfile");
            std::fs::write(&gen_df, format!("{}\n", lines.join("\n"))).map_err(|err| {
                AppError::internal(format!("Не удалось записать .berry.Dockerfile: {err}"))
            })?;
            let mut build_args = vec![
                "build".to_string(),
                "-t".to_string(),
                image_tag.clone(),
                "-f".to_string(),
                gen_df.to_string_lossy().into_owned(),
                "--label".to_string(),
                format!("{MANAGED_LABEL}=true"),
                "--label".to_string(),
                format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_ENV_IMAGE}"),
                "--network".to_string(),
                build_network.clone(),
            ];
            for (k, v) in &proxy_vars {
                build_args.extend(["--build-arg".to_string(), format!("{k}={v}")]);
            }
            build_args.push(build_root.to_string_lossy().into_owned());
            let res = docker
                .run_docker(&build_args, None, Duration::from_secs(BUILD_TIMEOUT_SECS))
                .await?;
            logs_parts.push(res.stdout_lossy());
            logs_parts.push(res.stderr_lossy());
            if !res.success() {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    "Прогрев кэша среды завершился с ошибкой",
                ));
            }
        } else {
            image_tag = env_row.base_image.clone();
            let res = docker
                .run_docker(
                    &["image".into(), "inspect".into(), env_row.base_image.clone()],
                    None,
                    Duration::from_secs(DAEMON_TIMEOUT_SECS),
                )
                .await?;
            if !res.success() {
                logs_parts.push(res.stderr_lossy());
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!("Базовый образ недоступен: {}", env_row.base_image),
                ));
            }
        }
        Ok(())
    }
    .await;

    let ok = match build_outcome {
        Ok(()) => true,
        Err(err) => {
            logs_parts.push(format!("Ошибка сборки: {}", err.message));
            false
        }
    };

    let final_status = if ok {
        ENV_BUILD_READY
    } else {
        ENV_BUILD_FAILED
    };
    let joined_log = logs_parts
        .into_iter()
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join("\n");
    let proxy_secrets: Vec<String> = proxy_vars
        .values()
        .filter(|v| !v.is_empty())
        .cloned()
        .collect();
    let redacted = redact_str(&redact_str_with_secrets(&joined_log, &proxy_secrets));
    let redacted_log = tail_chars(&redacted, MAX_BUILD_LOG_CHARS);
    let stored_tag = if ok {
        Some(image_tag.clone())
    } else {
        env_row.built_image_tag
    };
    let stored_sha = if ok {
        commit_sha.clone()
    } else {
        env_row.built_commit_sha
    };

    // Фаза 3 (короткая tx): сохраняем результат и публикуем событие `environment.built`.
    let mut tx2 = pool.begin().await?;
    sqlx::query(
        "UPDATE project_environments \
         SET build_status = $2, built_image_tag = $3, built_commit_sha = $4, \
             build_log = $5, updated_at = $6 \
         WHERE id = $1",
    )
    .bind(env_row.id)
    .bind(final_status)
    .bind(&stored_tag)
    .bind(&stored_sha)
    .bind(&redacted_log)
    .bind(Utc::now())
    .execute(&mut *tx2)
    .await?;

    let ev = PublishInput::new(
        EVENT_ENVIRONMENT_BUILT,
        format!("environment:{}:built:{}", env_row.id, Uuid::new_v4()),
        json!({
            "entity_type": "project_environment",
            "entity_id": env_row.id.to_string(),
            "project_id": project_id.to_string(),
            "build_status": final_status,
            "built_image_tag": stored_tag,
            "built_commit_sha": stored_sha,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(&mut tx2, &ev).await?;
    tx2.commit().await?;

    Ok(EnvironmentBuildResult {
        ok,
        build_status: final_status.to_string(),
        built_image_tag: if ok { Some(image_tag) } else { None },
        built_commit_sha: commit_sha,
        build_log: redacted_log,
    })
}

/// Phase 2: создаёт `--internal` сеть и поднимает sidecar-контейнеры для запуска песочницы.
pub async fn start_environment_sidecars(
    docker: &DockerCli,
    sidecars: &[SidecarConfig],
    run_id: Uuid,
    ready_timeout: Duration,
) -> Result<(String, Vec<String>)> {
    if sidecars.is_empty() {
        return Ok(("none".to_string(), Vec::new()));
    }
    let run_hex = run_id.simple().to_string();
    let net_name = format!("{NETWORK_PREFIX}-{run_hex}");
    docker
        .create_internal_network(&net_name, Some(&run_hex))
        .await?;

    let mut started = Vec::new();
    let launch_res: Result<()> = async {
        for item in sidecars {
            let cname = format!("berry-sidecar-{}-{}", &run_hex[..12], item.name);
            let args = build_sidecar_run_args(item, &cname, &net_name, &run_hex);
            let out = docker
                .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
                .await?;
            if !out.success() {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!("Не удалось запустить sidecar {}", item.name),
                ));
            }
            started.push(cname.clone());
            if let Some(ready_cmd) = item.ready_cmd.as_deref() {
                wait_sidecar_ready(docker, &cname, ready_cmd, ready_timeout).await?;
            }
        }
        Ok(())
    }
    .await;

    if let Err(err) = launch_res {
        for cname in &started {
            let _ = docker.stop_container(cname).await;
        }
        let _ = docker.remove_network(&net_name).await;
        return Err(err);
    }

    Ok((net_name, started))
}

async fn wait_sidecar_ready(
    docker: &DockerCli,
    container_name: &str,
    ready_cmd: &str,
    timeout: Duration,
) -> Result<()> {
    let deadline = Instant::now() + timeout;
    loop {
        let out = docker
            .run_docker(
                &[
                    "exec".into(),
                    container_name.into(),
                    "sh".into(),
                    "-c".into(),
                    ready_cmd.into(),
                ],
                None,
                Duration::from_secs(5),
            )
            .await;
        if let Ok(o) = out
            && o.success()
        {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                format!(
                    "Sidecar-контейнер {container_name} не стал готов за {} с",
                    timeout.as_secs()
                ),
            ));
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
}

fn extract_tar_safely(tar_bytes: &[u8], dest_root: &Path) -> Result<()> {
    let root_real = std::fs::canonicalize(dest_root).unwrap_or_else(|_| dest_root.to_path_buf());
    let mut archive = tar::Archive::new(Cursor::new(tar_bytes));
    let entries = archive.entries().map_err(|err| {
        AppError::internal(format!("Не удалось разобрать tar-архив репозитория: {err}"))
    })?;
    for entry_res in entries {
        let mut entry = match entry_res {
            Ok(e) => e,
            Err(_) => continue,
        };
        let et = entry.header().entry_type();
        if et.is_symlink() || et.is_hard_link() {
            continue;
        }
        let Ok(rel) = entry.path() else {
            continue;
        };
        if rel.is_absolute()
            || rel.components().any(|c| {
                matches!(
                    c,
                    Component::ParentDir | Component::RootDir | Component::Prefix(_)
                )
            })
        {
            continue;
        }
        let dest = root_real.join(&rel);
        if et.is_dir() {
            let _ = std::fs::create_dir_all(&dest);
        } else if et.is_file() {
            if let Some(parent) = dest.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let _ = entry.unpack(&dest);
        }
    }
    Ok(())
}

fn resolve_build_paths(
    build_root: &Path,
    dockerfile_path: &str,
    build_context: &str,
) -> Result<(PathBuf, PathBuf)> {
    let root = std::fs::canonicalize(build_root).unwrap_or_else(|_| build_root.to_path_buf());
    let df_full = std::fs::canonicalize(root.join(dockerfile_path)).map_err(|_| {
        AppError::validation(format!(
            "Dockerfile не найден в default_branch: {dockerfile_path}"
        ))
    })?;
    if !df_full.starts_with(&root) || !df_full.is_file() {
        return Err(AppError::validation(format!(
            "Dockerfile не найден в default_branch: {dockerfile_path}"
        )));
    }
    let ctx_full = std::fs::canonicalize(root.join(build_context))
        .map_err(|_| AppError::validation("Контекст сборки выходит за пределы репозитория"))?;
    if !ctx_full.starts_with(&root) {
        return Err(AppError::validation(
            "Контекст сборки выходит за пределы репозитория",
        ));
    }
    Ok((df_full, ctx_full))
}

/// Формирует аргументы `docker run` для sidecar-контейнера с `--cap-drop ALL`
/// и `--ulimit nofile=1024:1024`.
pub fn build_sidecar_run_args(
    item: &SidecarConfig,
    cname: &str,
    net_name: &str,
    run_hex: &str,
) -> Vec<String> {
    let mut args = vec![
        "run".to_string(),
        "-d".to_string(),
        "--name".to_string(),
        cname.to_string(),
        "--network".to_string(),
        net_name.to_string(),
        "--network-alias".to_string(),
        item.name.clone(),
        "--cap-drop".to_string(),
        "ALL".to_string(),
        "--security-opt".to_string(),
        "no-new-privileges".to_string(),
        "--ipc".to_string(),
        "private".to_string(),
        "--ulimit".to_string(),
        "nofile=1024:1024".to_string(),
        "--memory".to_string(),
        "512m".to_string(),
        "--cpus".to_string(),
        "1".to_string(),
        "--pids-limit".to_string(),
        "256".to_string(),
        "--label".to_string(),
        format!("{MANAGED_LABEL}=true"),
        "--label".to_string(),
        format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_SIDECAR}"),
        "--label".to_string(),
        format!("{RUN_ID_LABEL}={run_hex}"),
    ];
    for (k, v) in &item.env {
        args.extend(["-e".to_string(), format!("{k}={v}")]);
    }
    args.push(item.image.clone());
    if let Some(cmd) = &item.command {
        args.extend(cmd.iter().cloned());
    }
    args
}

fn tail_chars(s: &str, max_chars: usize) -> String {
    let count = s.chars().count();
    if count <= max_chars {
        s.to_string()
    } else {
        s.chars().skip(count - max_chars).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sidecar_run_args_enforce_cap_drop_all_and_nofile_ulimit() {
        let cfg = SidecarConfig {
            name: "postgres".to_string(),
            image: "postgres:16-alpine".to_string(),
            env: BTreeMap::from([("POSTGRES_PASSWORD".to_string(), "test".to_string())]),
            command: None,
            ready_cmd: None,
        };
        let args = build_sidecar_run_args(&cfg, "berry-sidecar-1-postgres", "berry-net-1", "abcd");
        let cap_idx = args
            .iter()
            .position(|a| a == "--cap-drop")
            .expect("--cap-drop missing");
        assert_eq!(args.get(cap_idx + 1).map(String::as_str), Some("ALL"));
        let ulimit_idx = args
            .iter()
            .position(|a| a == "--ulimit")
            .expect("--ulimit missing");
        assert_eq!(
            args.get(ulimit_idx + 1).map(String::as_str),
            Some("nofile=1024:1024")
        );
    }

    #[test]
    fn phase1_proxy_env_embeds_policy_credentials_for_allowed_domains() {
        let domains = vec!["registry.npmjs.org".to_string(), "pypi.org".to_string()];
        let env =
            proxy_env_with_domains("http://proxy:3128", "", &domains, Some("secret-key")).unwrap();
        let http_proxy = env.get("HTTP_PROXY").expect("HTTP_PROXY must be set");
        assert!(http_proxy.starts_with("http://berry-policy."));
        assert!(http_proxy.ends_with("@proxy:3128"));
    }
}
