//! JSON-lines RPC-клиент статического in-sandbox агента `berry-sandbox-agent`
//! и доставка бинарника агента через daemon-local том `berry-agent-<sha>-<arch>`.

use std::collections::HashSet;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::{Duration, Instant};

use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::contracts::OutputChunkSink;
use crate::sandbox::daemon::{
    DAEMON_TIMEOUT_SECS, DockerCli, HOST_TIMEOUT_GRACE_SECS, MANAGED_LABEL,
    RESOURCE_KIND_AGENT_BINARY, RESOURCE_KIND_AGENT_LOADER, RESOURCE_KIND_LABEL, is_daemon_error,
    normalize_docker_arch, safe_daemon_error_message,
};

/// Имя статического бинарника агента.
pub const AGENT_BINARY_NAME: &str = "berry-sandbox-agent";
/// Путь к бинарнику агента внутри контейнера песочницы.
pub const AGENT_CONTAINER_PATH: &str = "/opt/berry/berry-sandbox-agent";
/// Корневая директория рабочей копии внутри контейнера.
pub const AGENT_DEFAULT_WORKSPACE_ROOT: &str = "/workspace";
/// Префикс имени именованного тома бинарника агента.
pub const AGENT_VOLUME_PREFIX: &str = "berry-agent";
/// Вспомогательный образ для распаковки бинарника в daemon-local том.
pub const AGENT_HELPER_IMAGE: &str = "alpine:3.20";

/// Минимальный таймаут команды `shell_exec` (сек).
pub const MIN_SHELL_TIMEOUT_SECS: u64 = 1;
/// Максимальный таймаут команды `shell_exec` (сек).
pub const MAX_SHELL_TIMEOUT_SECS: u64 = 600;
/// Таймаут команды `shell_exec` по умолчанию (сек).
pub const DEFAULT_SHELL_TIMEOUT_SECS: u64 = 120;
/// Максимальный размер вывода команды `shell_exec` по умолчанию (64 КиБ).
pub const DEFAULT_SHELL_MAX_OUTPUT_BYTES: usize = 65_536;

static READY_AGENT_VOLUMES: LazyLock<Mutex<HashSet<String>>> =
    LazyLock::new(|| Mutex::new(HashSet::new()));

/// Результат `read_file` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentReadFileResult {
    pub path: String,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub total_lines: usize,
    #[serde(default)]
    pub start_line: usize,
    #[serde(default)]
    pub end_line: usize,
    #[serde(default)]
    pub truncated: bool,
}

/// Результат `edit_file` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentEditFileResult {
    pub path: String,
    #[serde(default)]
    pub replacements: usize,
    #[serde(default)]
    pub bytes_written: usize,
}

/// Результат `apply_patch` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentApplyPatchResult {
    #[serde(default)]
    pub files: Vec<String>,
    #[serde(default)]
    pub created: Vec<String>,
    #[serde(default)]
    pub modified: Vec<String>,
    #[serde(default)]
    pub deleted: Vec<String>,
}

/// Результат `write_file` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentWriteFileResult {
    pub path: String,
    #[serde(default)]
    pub bytes_written: usize,
}

/// Результат `delete_file` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentDeleteFileResult {
    pub path: String,
    #[serde(default)]
    pub deleted: bool,
}

/// Результат `move_file` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentMoveFileResult {
    pub src: String,
    pub dst: String,
    #[serde(default)]
    pub moved: bool,
}

/// Результат `glob_files` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGlobFilesResult {
    #[serde(default)]
    pub files: Vec<String>,
    #[serde(default)]
    pub total_matched: usize,
    #[serde(default)]
    pub truncated: bool,
}

/// Одно совпадение `grep_search`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGrepMatch {
    pub path: String,
    pub line: usize,
    pub text: String,
}

/// Результат `grep_search` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGrepSearchResult {
    #[serde(default)]
    pub matches: Vec<AgentGrepMatch>,
    #[serde(default)]
    pub total_matches: usize,
    #[serde(default)]
    pub truncated: bool,
}

/// Результат `git_status` внутри песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGitStatusResult {
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub clean: bool,
    #[serde(default)]
    pub staged: Vec<String>,
    #[serde(default)]
    pub unstaged: Vec<String>,
    #[serde(default)]
    pub untracked: Vec<String>,
    #[serde(default)]
    pub output: String,
}

/// Результат `git_diff` внутри песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGitDiffResult {
    #[serde(default)]
    pub diff: String,
    #[serde(default)]
    pub truncated: bool,
}

/// Запись коммита из `git_log`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGitCommitEntry {
    pub sha: String,
    pub short_sha: String,
    pub author: String,
    pub date: String,
    pub subject: String,
}

/// Результат `git_log` внутри песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGitLogResult {
    #[serde(default)]
    pub commits: Vec<AgentGitCommitEntry>,
    #[serde(default)]
    pub output: String,
}

/// Результат `git_commit` внутри песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentGitCommitResult {
    #[serde(default)]
    pub commit_sha: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub paths: Vec<String>,
}

/// Результат `shell_exec` от агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentShellExecResult {
    #[serde(default)]
    pub exit_code: i32,
    #[serde(default)]
    pub stdout: String,
    #[serde(default)]
    pub stderr: String,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default)]
    pub omitted_bytes: usize,
    #[serde(default)]
    pub timed_out: bool,
    #[serde(default)]
    pub duration_ms: i32,
}

/// Валидирует относительный путь внутри `/workspace` (отклоняет NUL, `..`, побег и `.git`).
pub fn validate_workspace_relative_path(
    raw_path: &str,
    workspace_root: &str,
    allow_root: bool,
) -> Result<String> {
    if raw_path.contains('\0') {
        return Err(AppError::validation_code(
            "path_outside_workspace",
            "Путь не должен содержать NUL-байт",
        ));
    }
    if raw_path.is_empty() {
        if allow_root {
            return Ok(".".to_string());
        }
        return Err(AppError::validation_code(
            "invalid_arguments",
            "Путь не должен быть пустым",
        ));
    }

    let root_norm = normalize_posix(workspace_root);
    let rel_raw = if raw_path.starts_with('/') {
        let abs_norm = normalize_posix(raw_path);
        if abs_norm == root_norm {
            if allow_root {
                return Ok(".".to_string());
            }
            return Err(AppError::validation_code(
                "not_a_regular_file",
                "Путь указывает на корневой каталог рабочей копии",
            ));
        }
        let prefix = format!("{}/", root_norm.trim_end_matches('/'));
        match abs_norm.strip_prefix(&prefix) {
            Some(stripped) => stripped.to_string(),
            None => {
                return Err(AppError::validation_code(
                    "path_outside_workspace",
                    format!("Путь за пределами рабочей копии: {raw_path}"),
                ));
            }
        }
    } else {
        raw_path.to_string()
    };

    for seg in rel_raw.split('/') {
        if seg.eq_ignore_ascii_case(".git") {
            return Err(AppError::validation_code(
                "path_outside_workspace",
                "Доступ к .git запрещён",
            ));
        }
    }

    let cleaned = normalize_posix(&rel_raw);
    if cleaned == ".." || cleaned.starts_with("../") {
        return Err(AppError::validation_code(
            "path_outside_workspace",
            format!("Путь выходит за пределы рабочей копии: {raw_path}"),
        ));
    }
    if cleaned == "." || cleaned.is_empty() {
        if allow_root {
            return Ok(".".to_string());
        }
        return Err(AppError::validation_code(
            "not_a_regular_file",
            "Путь указывает на корневой каталог рабочей копии",
        ));
    }

    let parts: Vec<&str> = cleaned
        .split('/')
        .filter(|s| !s.is_empty() && *s != ".")
        .collect();
    for seg in &parts {
        if *seg == ".." || seg.eq_ignore_ascii_case(".git") {
            return Err(AppError::validation_code(
                "path_outside_workspace",
                format!("Запрещённый путь в рабочей копии: {raw_path}"),
            ));
        }
    }

    Ok(parts.join("/"))
}

fn normalize_posix(path: &str) -> String {
    let absolute = path.starts_with('/');
    let mut stack: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                if let Some(&last) = stack.last() {
                    if last != ".." {
                        stack.pop();
                    } else if !absolute {
                        stack.push("..");
                    }
                } else if !absolute {
                    stack.push("..");
                }
            }
            other => stack.push(other),
        }
    }
    if absolute {
        format!("/{}", stack.join("/"))
    } else if stack.is_empty() {
        ".".to_string()
    } else {
        stack.join("/")
    }
}

/// Усекает байтовый вывод с сохранением первых 40% и последних 60% по границам UTF-8.
///
/// Возвращает `(текст, был_ли_усечён, пропущено_байт)`.
pub fn truncate_head_tail(data: &[u8], max_bytes: usize) -> (String, bool, usize) {
    let total = data.len();
    if max_bytes == 0 {
        return (String::new(), total > 0, total);
    }
    if total <= max_bytes {
        return (String::from_utf8_lossy(data).into_owned(), false, 0);
    }

    let head_cap = max_bytes * 40 / 100;
    let tail_cap = max_bytes.saturating_sub(head_cap);
    let head_bytes = trim_incomplete_utf8_suffix(&data[..head_cap]);
    let tail_bytes = if tail_cap > 0 {
        trim_incomplete_utf8_prefix(&data[total - tail_cap..])
    } else {
        &[]
    };
    let omitted = total.saturating_sub(head_bytes.len() + tail_bytes.len());
    let marker = format!("\n[... omitted {omitted} bytes ...]\n");
    let mut out = String::with_capacity(head_bytes.len() + marker.len() + tail_bytes.len());
    out.push_str(&String::from_utf8_lossy(head_bytes));
    out.push_str(&marker);
    out.push_str(&String::from_utf8_lossy(tail_bytes));
    (out, true, omitted)
}

fn trim_incomplete_utf8_suffix(data: &[u8]) -> &[u8] {
    if data.is_empty() {
        return data;
    }
    let mut start = data.len() - 1;
    let limit = data.len().saturating_sub(4);
    while start > limit && (data[start] & 0xc0) == 0x80 {
        start -= 1;
    }
    let lead = data[start];
    let expected = if lead < 0x80 {
        1
    } else if (lead & 0xe0) == 0xc0 {
        2
    } else if (lead & 0xf0) == 0xe0 {
        3
    } else if (lead & 0xf8) == 0xf0 {
        4
    } else {
        return data;
    };
    if data.len() - start < expected {
        &data[..start]
    } else {
        data
    }
}

fn trim_incomplete_utf8_prefix(data: &[u8]) -> &[u8] {
    let mut idx = 0;
    while idx < data.len() && idx < 3 && (data[idx] & 0xc0) == 0x80 {
        idx += 1;
    }
    &data[idx..]
}

/// Вычисляет детерминированное имя тома агента `berry-agent-<sha256[:12]>-<arch>`.
pub fn agent_volume_name(binary_path: &Path, arch: &str) -> Result<String> {
    let norm_arch = normalize_docker_arch(arch);
    let data = std::fs::read(binary_path).map_err(|err| {
        AppError::service_unavailable(
            "sandbox_unavailable",
            format!("Не удалось прочитать бинарник агента песочницы: {err}"),
        )
    })?;
    if data.is_empty() {
        return Err(AppError::service_unavailable(
            "sandbox_unavailable",
            "Бинарник агента песочницы пуст",
        ));
    }
    let digest = hex::encode(Sha256::digest(&data));
    Ok(format!(
        "{AGENT_VOLUME_PREFIX}-{}-{norm_arch}",
        &digest[..12]
    ))
}

/// Упаковывает бинарник агента в детерминированный tar-архив с правами `0555`.
pub fn build_agent_tar(binary_path: &Path) -> Result<Vec<u8>> {
    let data = std::fs::read(binary_path).map_err(|err| {
        AppError::service_unavailable(
            "sandbox_unavailable",
            format!("Не удалось прочитать бинарник агента песочницы: {err}"),
        )
    })?;
    let mut builder = tar::Builder::new(Vec::new());
    let mut header = tar::Header::new_ustar();
    header
        .set_path(AGENT_BINARY_NAME)
        .map_err(|err| AppError::internal(format!("Ошибка tar-заголовка агента: {err}")))?;
    header.set_size(data.len() as u64);
    header.set_mode(0o555);
    header.set_uid(0);
    header.set_gid(0);
    header.set_mtime(0);
    header.set_cksum();
    builder
        .append(&header, Cursor::new(data))
        .map_err(|err| AppError::internal(format!("Ошибка упаковки tar агента: {err}")))?;
    builder
        .into_inner()
        .map_err(|err| AppError::internal(format!("Ошибка финализации tar агента: {err}")))
}

/// Ищет предсобранный бинарник `berry-sandbox-agent-linux-<arch>` в каталоге `bin_dir`.
pub fn find_agent_binary(arch: &str, bin_dir: Option<&str>) -> Option<PathBuf> {
    let norm_arch = normalize_docker_arch(arch);
    let filename = format!("{AGENT_BINARY_NAME}-linux-{norm_arch}");
    let dir = bin_dir.map(PathBuf::from).or_else(|| {
        std::env::var("BERRY_SANDBOX_AGENT_BIN_DIR")
            .ok()
            .map(PathBuf::from)
    })?;
    let candidate = dir.join(filename);
    if candidate.is_file() && candidate.metadata().is_ok_and(|m| m.len() > 0) {
        Some(candidate)
    } else {
        None
    }
}

/// Идемпотентно создаёт и наполняет daemon-local том `berry-agent-<sha>-<arch>`.
pub async fn ensure_agent_volume(
    docker: &DockerCli,
    arch: &str,
    binary_path: &Path,
) -> Result<String> {
    let norm_arch = normalize_docker_arch(arch);
    let vol_name = agent_volume_name(binary_path, &norm_arch)?;
    let expected_size = std::fs::metadata(binary_path)
        .map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!("Не удалось проверить размер бинарника агента: {err}"),
            )
        })?
        .len();

    let cache_key = format!("{}:{vol_name}", docker.mode());
    if READY_AGENT_VOLUMES
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .contains(&cache_key)
    {
        return Ok(vol_name);
    }

    let inspect = docker
        .run_docker(
            &["volume".into(), "inspect".into(), vol_name.clone()],
            None,
            Duration::from_secs(DAEMON_TIMEOUT_SECS),
        )
        .await?;

    let existed = inspect.success();
    if !existed {
        if is_daemon_error(&inspect) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&inspect),
            ));
        }
        let create = docker
            .run_docker(
                &[
                    "volume".into(),
                    "create".into(),
                    "--label".into(),
                    format!("{MANAGED_LABEL}=true"),
                    "--label".into(),
                    format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_BINARY}"),
                    "--label".into(),
                    "berry.agent_bin=true".into(),
                    "--label".into(),
                    "berry.ephemeral=false".into(),
                    "--label".into(),
                    format!("berry.agent_arch={norm_arch}"),
                    vol_name.clone(),
                ],
                None,
                Duration::from_secs(DAEMON_TIMEOUT_SECS),
            )
            .await?;
        if !create.success() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&create),
            ));
        }
    } else {
        let verify_cmd = format!(
            "test -s /agent/{AGENT_BINARY_NAME} && test -x /agent/{AGENT_BINARY_NAME} \
             && test \"$(wc -c < /agent/{AGENT_BINARY_NAME} | tr -d ' ')\" = \"{expected_size}\""
        );
        let verify = docker
            .run_docker(
                &[
                    "run".into(),
                    "--rm".into(),
                    "--network".into(),
                    "none".into(),
                    "--label".into(),
                    format!("{MANAGED_LABEL}=true"),
                    "--label".into(),
                    format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_LOADER}"),
                    "-v".into(),
                    format!("{vol_name}:/agent:ro"),
                    AGENT_HELPER_IMAGE.into(),
                    "sh".into(),
                    "-c".into(),
                    verify_cmd,
                ],
                None,
                Duration::from_secs(DAEMON_TIMEOUT_SECS),
            )
            .await?;
        if verify.success() {
            READY_AGENT_VOLUMES
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .insert(cache_key);
            return Ok(vol_name);
        }
    }

    let tar_bytes = build_agent_tar(binary_path)?;
    let stage = format!(
        "/agent/.stage-{}",
        &Uuid::new_v4().simple().to_string()[..8]
    );
    let load_cmd = format!(
        "set -e; mkdir -p {stage}; tar -xf - -C {stage}; chmod 0555 {stage}/{AGENT_BINARY_NAME}; \
         mv -f {stage}/{AGENT_BINARY_NAME} /agent/{AGENT_BINARY_NAME}; rmdir {stage} 2>/dev/null || true; \
         test -s /agent/{AGENT_BINARY_NAME}; test -x /agent/{AGENT_BINARY_NAME}; \
         test \"$(wc -c < /agent/{AGENT_BINARY_NAME} | tr -d ' ')\" = \"{expected_size}\""
    );
    let load = docker
        .run_docker(
            &[
                "run".into(),
                "--rm".into(),
                "-i".into(),
                "--network".into(),
                "none".into(),
                "--label".into(),
                format!("{MANAGED_LABEL}=true"),
                "--label".into(),
                format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_AGENT_LOADER}"),
                "-v".into(),
                format!("{vol_name}:/agent"),
                AGENT_HELPER_IMAGE.into(),
                "sh".into(),
                "-c".into(),
                load_cmd,
            ],
            Some(&tar_bytes),
            Duration::from_secs(DAEMON_TIMEOUT_SECS),
        )
        .await?;
    if !load.success() {
        return Err(AppError::service_unavailable(
            "sandbox_unavailable",
            format!(
                "Не удалось загрузить бинарник агента в том {vol_name}: {}",
                safe_daemon_error_message(&load)
            ),
        ));
    }

    READY_AGENT_VOLUMES
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .insert(cache_key);
    Ok(vol_name)
}

/// RPC-клиент `berry-sandbox-agent` поверх `docker exec -i ... --cancel-on-eof`.
#[derive(Clone)]
pub struct SandboxAgentClient {
    docker: Arc<DockerCli>,
    container_name: String,
    user: Option<String>,
    agent_path: String,
    workspace_root: String,
    default_timeout_secs: u64,
    secrets: Vec<String>,
}

impl std::fmt::Debug for SandboxAgentClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SandboxAgentClient")
            .field("container_name", &self.container_name)
            .field("user", &self.user)
            .field("workspace_root", &self.workspace_root)
            .finish()
    }
}

impl SandboxAgentClient {
    /// Создаёт новый клиент RPC-агента для запущенного контейнера песочницы.
    pub fn new(
        docker: Arc<DockerCli>,
        container_name: impl Into<String>,
        user: Option<String>,
        default_timeout_secs: u64,
        secrets: Vec<String>,
    ) -> Self {
        Self {
            docker,
            container_name: container_name.into(),
            user,
            agent_path: AGENT_CONTAINER_PATH.to_string(),
            workspace_root: AGENT_DEFAULT_WORKSPACE_ROOT.to_string(),
            default_timeout_secs: default_timeout_secs.max(1),
            secrets,
        }
    }

    /// Формирует аргументы `docker exec -i [--user uid:gid] <container> /opt/berry/berry-sandbox-agent --root /workspace [--cancel-on-eof]`.
    pub fn build_exec_args(&self, cancel_on_eof: bool) -> Vec<String> {
        let mut args = vec!["exec".to_string(), "-i".to_string()];
        if let Some(u) = &self.user {
            args.extend(["--user".to_string(), u.clone()]);
        }
        args.extend([
            self.container_name.clone(),
            self.agent_path.clone(),
            "--root".to_string(),
            self.workspace_root.clone(),
        ]);
        if cancel_on_eof {
            args.push("--cancel-on-eof".to_string());
        }
        args
    }

    fn sanitize(&self, text: &str) -> String {
        redact_str_with_secrets(text, &self.secrets)
    }

    /// Выполняет одиночный RPC-запрос `op` с параметрами `params`.
    async fn call_op(&self, op: &str, params: Value, timeout_secs: Option<u64>) -> Result<Value> {
        let req_id = Uuid::new_v4().simple().to_string();
        let req_line = format!(
            "{}\n",
            serde_json::to_string(&json!({
                "id": &req_id[..12],
                "op": op,
                "params": params,
            }))?
        );
        let timeout = Duration::from_secs(
            timeout_secs
                .unwrap_or(self.default_timeout_secs)
                .saturating_add(HOST_TIMEOUT_GRACE_SECS),
        );
        let args = self.build_exec_args(true);
        let output = self
            .docker
            .run_docker(&args, Some(req_line.as_bytes()), timeout)
            .await?;

        if is_daemon_error(&output) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&output),
            ));
        }

        let stdout_text = output.stdout_lossy();
        let final_line = stdout_text.lines().map(str::trim).rfind(|l| !l.is_empty());

        let Some(line) = final_line else {
            if !output.success() {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!(
                        "Агент песочницы завершился с кодом {}: {}",
                        output.status_code,
                        safe_daemon_error_message(&output)
                    ),
                ));
            }
            return Err(AppError::validation_code(
                "invalid_agent_response",
                format!("Агент песочницы вернул пустой ответ на операцию {op}"),
            ));
        };

        let envelope: Value = serde_json::from_str(line).map_err(|err| {
            AppError::validation_code(
                "invalid_agent_response",
                format!("Невалидный JSON в ответе агента на операцию {op}: {err}"),
            )
        })?;
        parse_rpc_envelope(envelope)
    }

    /// Читает файл или диапазон строк внутри `/workspace`.
    pub async fn read_file(
        &self,
        path: &str,
        offset_line: Option<usize>,
        limit_lines: Option<usize>,
        max_bytes: Option<usize>,
    ) -> Result<AgentReadFileResult> {
        let mut params = serde_json::Map::new();
        params.insert("path".into(), json!(path));
        if let Some(o) = offset_line {
            params.insert("offset_line".into(), json!(o));
        }
        if let Some(l) = limit_lines {
            params.insert("limit_lines".into(), json!(l));
        }
        if let Some(m) = max_bytes {
            params.insert("max_bytes".into(), json!(m));
        }
        let val = self
            .call_op("read_file", Value::Object(params), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Точечно заменяет `old_text` на `new_text` в файле рабочей копии.
    pub async fn edit_file(
        &self,
        path: &str,
        old_text: &str,
        new_text: &str,
        replace_all: bool,
    ) -> Result<AgentEditFileResult> {
        let val = self
            .call_op(
                "edit_file",
                json!({
                    "path": path,
                    "old_text": old_text,
                    "new_text": new_text,
                    "replace_all": replace_all,
                }),
                None,
            )
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Применяет unified diff внутри `/workspace`.
    pub async fn apply_patch(&self, patch: &str) -> Result<AgentApplyPatchResult> {
        let val = self
            .call_op("apply_patch", json!({ "patch": patch }), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Создаёт или перезаписывает файл внутри `/workspace`.
    pub async fn write_file(&self, path: &str, content: &str) -> Result<AgentWriteFileResult> {
        let val = self
            .call_op(
                "write_file",
                json!({ "path": path, "content": content }),
                None,
            )
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Удаляет файл внутри `/workspace`.
    pub async fn delete_file(&self, path: &str) -> Result<AgentDeleteFileResult> {
        let val = self
            .call_op("delete_file", json!({ "path": path }), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Перемещает файл внутри `/workspace`.
    pub async fn move_file(&self, src: &str, dst: &str) -> Result<AgentMoveFileResult> {
        let val = self
            .call_op("move_file", json!({ "src": src, "dst": dst }), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Ищет файлы по glob-шаблону.
    pub async fn glob_files(
        &self,
        pattern: &str,
        path: Option<&str>,
        max_results: Option<usize>,
    ) -> Result<AgentGlobFilesResult> {
        let mut params = serde_json::Map::new();
        params.insert("pattern".into(), json!(pattern));
        if let Some(p) = path {
            params.insert("path".into(), json!(p));
        }
        if let Some(m) = max_results {
            params.insert("max_results".into(), json!(m));
        }
        let val = self
            .call_op("glob_files", Value::Object(params), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Ищет совпадения по регулярному выражению.
    pub async fn grep_search(
        &self,
        pattern: &str,
        path: Option<&str>,
        glob: Option<&str>,
        case_insensitive: bool,
        max_results: Option<usize>,
    ) -> Result<AgentGrepSearchResult> {
        let mut params = serde_json::Map::new();
        params.insert("pattern".into(), json!(pattern));
        params.insert("case_insensitive".into(), json!(case_insensitive));
        if let Some(p) = path {
            params.insert("path".into(), json!(p));
        }
        if let Some(g) = glob {
            params.insert("glob".into(), json!(g));
        }
        if let Some(m) = max_results {
            params.insert("max_results".into(), json!(m));
        }
        let val = self
            .call_op("grep_search", Value::Object(params), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Выполняет `git_status` внутри `/workspace`.
    pub async fn git_status(&self) -> Result<AgentGitStatusResult> {
        let val = self.call_op("git_status", json!({}), None).await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Выполняет `git_diff` внутри `/workspace`.
    pub async fn git_diff(&self, staged: bool, path: Option<&str>) -> Result<AgentGitDiffResult> {
        let mut params = serde_json::Map::new();
        params.insert("staged".into(), json!(staged));
        if let Some(p) = path {
            params.insert("path".into(), json!(p));
        }
        let val = self
            .call_op("git_diff", Value::Object(params), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Выполняет `git_log` внутри `/workspace`.
    pub async fn git_log(&self, limit: Option<usize>) -> Result<AgentGitLogResult> {
        let mut params = serde_json::Map::new();
        if let Some(l) = limit {
            params.insert("limit".into(), json!(l));
        }
        let val = self.call_op("git_log", Value::Object(params), None).await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Выполняет `git_commit` внутри `/workspace`.
    pub async fn git_commit(
        &self,
        message: &str,
        paths: Option<&[String]>,
        author_name: Option<&str>,
        author_email: Option<&str>,
    ) -> Result<AgentGitCommitResult> {
        let mut params = serde_json::Map::new();
        params.insert("message".into(), json!(message));
        if let Some(p) = paths {
            params.insert("paths".into(), json!(p));
        }
        if let Some(n) = author_name {
            params.insert("author_name".into(), json!(n));
        }
        if let Some(e) = author_email {
            params.insert("author_email".into(), json!(e));
        }
        let val = self
            .call_op("git_commit", Value::Object(params), None)
            .await?;
        serde_json::from_value(val).map_err(Into::into)
    }

    /// Потоковое выполнение `shell_exec` с доставкой `tool_output_chunk` и отменой `{"op":"cancel"}`.
    pub async fn shell_exec(
        &self,
        command: &str,
        cwd: Option<&str>,
        timeout_secs: u64,
        max_output_bytes: usize,
        on_chunk: Option<OutputChunkSink>,
        cancel: CancellationToken,
    ) -> Result<AgentShellExecResult> {
        if command.trim().is_empty() {
            return Err(AppError::validation_code(
                "invalid_arguments",
                "Команда не должна быть пустой",
            ));
        }
        if !(MIN_SHELL_TIMEOUT_SECS..=MAX_SHELL_TIMEOUT_SECS).contains(&timeout_secs) {
            return Err(AppError::validation_code(
                "invalid_arguments",
                format!(
                    "timeout_seconds должен быть в диапазоне {MIN_SHELL_TIMEOUT_SECS}..{MAX_SHELL_TIMEOUT_SECS}"
                ),
            ));
        }

        let req_id = Uuid::new_v4().simple().to_string();
        let mut params = serde_json::Map::new();
        params.insert("command".into(), json!(command));
        params.insert("timeout_seconds".into(), json!(timeout_secs));
        params.insert("max_output_bytes".into(), json!(max_output_bytes));
        params.insert("stream".into(), json!(on_chunk.is_some()));
        if let Some(dir) = cwd {
            params.insert("cwd".into(), json!(dir));
        }
        let payload = format!(
            "{}\n",
            serde_json::to_string(&json!({
                "id": &req_id[..12],
                "op": "shell_exec",
                "params": Value::Object(params),
            }))?
        );

        let args = self.build_exec_args(true);
        let mut child = self.docker.spawn_docker(&args)?;
        let mut stdin = child.stdin.take().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "stdin агента песочницы недоступен",
            )
        })?;
        let stdout = child.stdout.take().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "stdout агента песочницы недоступен",
            )
        })?;

        stdin.write_all(payload.as_bytes()).await.map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!("Ошибка отправки запроса агенту песочницы: {err}"),
            )
        })?;
        stdin.flush().await.map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!("Ошибка сброса stdin агента песочницы: {err}"),
            )
        })?;

        let mut reader = BufReader::new(stdout);
        let deadline = Instant::now()
            + Duration::from_secs(timeout_secs.saturating_add(HOST_TIMEOUT_GRACE_SECS));
        let mut line_buf = String::new();
        let mut final_envelope: Option<Value> = None;

        loop {
            line_buf.clear();
            let now = Instant::now();
            if now >= deadline {
                let _ = send_cancel_and_kill(&mut stdin, &mut child).await;
                return Err(AppError::service_unavailable(
                    "sandbox_exec_timeout",
                    "Команда в песочнице не завершилась за отведённое время",
                ));
            }
            let remaining = deadline - now;

            let read_outcome = tokio::select! {
                biased;
                _ = cancel.cancelled() => {
                    let _ = send_cancel_and_kill(&mut stdin, &mut child).await;
                    return Err(AppError::conflict_code("tool_cancelled", "Вызов тулза отменён"));
                }
                res = tokio::time::timeout(remaining, reader.read_line(&mut line_buf)) => res,
            };

            let bytes_read = match read_outcome {
                Ok(Ok(n)) => n,
                Ok(Err(err)) => {
                    let _ = send_cancel_and_kill(&mut stdin, &mut child).await;
                    return Err(AppError::service_unavailable(
                        "sandbox_unavailable",
                        format!("Ошибка чтения потока агента песочницы: {err}"),
                    ));
                }
                Err(_) => {
                    let _ = send_cancel_and_kill(&mut stdin, &mut child).await;
                    return Err(AppError::service_unavailable(
                        "sandbox_exec_timeout",
                        "Команда в песочнице не завершилась за отведённое время",
                    ));
                }
            };

            if bytes_read == 0 {
                break;
            }
            let trimmed = line_buf.trim();
            if trimmed.is_empty() {
                continue;
            }
            let event: Value = serde_json::from_str(trimmed).map_err(|err| {
                AppError::validation_code(
                    "invalid_agent_response",
                    format!("Невалидный JSON в потоке агента: {err}"),
                )
            })?;
            let event_type = event.get("type").and_then(Value::as_str).unwrap_or("");
            if event_type == "chunk" {
                if let Some(sink) = &on_chunk {
                    let stream_name = event
                        .get("stream")
                        .and_then(Value::as_str)
                        .unwrap_or("stdout")
                        .to_string();
                    let raw_data = event.get("data").and_then(Value::as_str).unwrap_or("");
                    let sanitized = self.sanitize(raw_data);
                    if !sanitized.is_empty() {
                        (sink)(stream_name, sanitized).await;
                    }
                }
                continue;
            }
            if event_type == "result" || event.get("ok").is_some() {
                final_envelope = Some(event);
                break;
            }
        }

        drop(stdin);
        let _ = tokio::time::timeout(Duration::from_secs(5), child.wait()).await;

        let envelope = final_envelope.ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "Агент песочницы завершился без итогового результата",
            )
        })?;
        let result_val = parse_rpc_envelope(envelope)?;
        let mut parsed: AgentShellExecResult = serde_json::from_value(result_val)?;
        parsed.stdout = self.sanitize(&parsed.stdout);
        parsed.stderr = self.sanitize(&parsed.stderr);
        Ok(parsed)
    }
}

async fn send_cancel_and_kill(
    stdin: &mut tokio::process::ChildStdin,
    child: &mut tokio::process::Child,
) {
    let _ = stdin.write_all(b"{\"op\":\"cancel\"}\n").await;
    let _ = stdin.flush().await;
    let _ = stdin.shutdown().await;
    let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
    let _ = child.kill().await;
    let _ = child.wait().await;
}

fn parse_rpc_envelope(envelope: Value) -> Result<Value> {
    let ok = envelope.get("ok").and_then(Value::as_bool).unwrap_or(false);
    if !ok {
        let code = envelope
            .get("error_code")
            .and_then(Value::as_str)
            .unwrap_or("sandbox_agent_error");
        let message = envelope
            .get("error")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(code);
        return Err(match code {
            "file_not_found" => AppError::not_found(message),
            "path_outside_workspace"
            | "file_too_large"
            | "not_a_regular_file"
            | "invalid_arguments"
            | "edit_not_found"
            | "edit_ambiguous"
            | "patch_failed" => AppError::validation_code(code, message),
            _ => AppError::validation_code(code, message),
        });
    }
    envelope.get("result").cloned().ok_or_else(|| {
        AppError::validation_code(
            "invalid_agent_response",
            "Ответ агента песочницы не содержит поле result",
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workspace_relative_path_confinement_blocks_escape_and_dot_git() {
        assert_eq!(
            validate_workspace_relative_path("src/main.rs", "/workspace", false).unwrap(),
            "src/main.rs"
        );
        assert_eq!(
            validate_workspace_relative_path("/workspace/src/lib.rs", "/workspace", false).unwrap(),
            "src/lib.rs"
        );
        assert_eq!(
            validate_workspace_relative_path(".", "/workspace", true).unwrap(),
            "."
        );

        assert!(validate_workspace_relative_path("../etc/passwd", "/workspace", false).is_err());
        assert!(validate_workspace_relative_path("/etc/passwd", "/workspace", false).is_err());
        assert!(validate_workspace_relative_path(".git/config", "/workspace", false).is_err());
        assert!(validate_workspace_relative_path("sub/.GIT/hooks", "/workspace", false).is_err());
        assert!(validate_workspace_relative_path("a\0b", "/workspace", false).is_err());
    }

    #[test]
    fn truncate_head_tail_preserves_40_60_and_valid_utf8() {
        let text = format!("{}{}{}", "А".repeat(200), "Б".repeat(300), "В".repeat(200));
        let (cut, truncated, omitted) = truncate_head_tail(text.as_bytes(), 120);
        assert!(truncated);
        assert!(omitted > 0);
        assert!(cut.contains("[... omitted "));
        assert!(cut.starts_with('А'));
        assert!(cut.ends_with('В'));

        let short = "hello world";
        let (same, trunc2, om2) = truncate_head_tail(short.as_bytes(), 100);
        assert_eq!(same, short);
        assert!(!trunc2);
        assert_eq!(om2, 0);
    }
}
