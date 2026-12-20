//! Хостовые операции над bare-зеркалом git (`<sandbox_root>/repos/<project_id>.git`):
//! блокировка `pg_advisory_lock(hashtext('berry:git:<project_id>'))`, потоковый обмен
//! `git bundle` с `fsckObjects`, WIP-снимки, `git merge-tree` для узла `merge` workflow
//! и безопасная публикация веток `berry/*` с защитой защищённых веток.

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Duration;

use base64::{Engine, engine::general_purpose::STANDARD as B64_STANDARD};
use berry_agent::validate_and_resolve_provider_url;
use berry_core::{AppError, Result, Settings};
use flate2::Compression;
use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use regex::Regex;
use sqlx::{PgPool, Postgres, pool::PoolConnection};
use tokio::process::Command;
use tokio::sync::{Mutex as AsyncMutex, OwnedMutexGuard};
use url::Url;
use uuid::Uuid;

use crate::contracts::{GIT_PROVIDER_GITEA, GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB};
use crate::egress_proxy::{build_policy_proxy_url, resolve_egress_policy_secret};
use crate::sandbox::daemon::CommandOutput;

/// Таймаут команд `git` на хосте (секунды).
pub const GIT_TIMEOUT_SECS: u64 = 120;
/// Максимальный размер tar.gz WIP-снимка без git-репозитория (32 МиБ).
pub const WIP_MAX_TARBALL_BYTES: usize = 32 * 1024 * 1024;
/// Максимальный суммарный распакованный объём tar.gz WIP-снимка (128 МиБ).
pub const WIP_MAX_UNCOMPRESSED_BYTES: u64 = 128 * 1024 * 1024;
/// Максимальное число записей в tar.gz WIP-снимке.
pub const WIP_MAX_ENTRIES: usize = 10_000;
/// Максимальный размер `git bundle` по умолчанию (256 МиБ).
pub const DEFAULT_GIT_MAX_BUNDLE_BYTES: usize = 256 * 1024 * 1024;

/// Префикс detached git-ссылок WIP-снимков.
pub const WIP_REF_PREFIX: &str = "refs/berry/wip/";
/// Префикс архивных WIP-снимков для проектов без git.
pub const WIP_TARBALL_PREFIX: &str = "tarball:";

/// Защищённые ветки, публикация в которые системно заблокирована.
pub const PROTECTED_BRANCH_EXACT: &[&str] = &["trunk", "main", "master"];
/// Префиксы защищённых веток.
pub const PROTECTED_BRANCH_PREFIXES: &[&str] = &["release/"];

const GITHUB_AUTH_USER: &str = "x-access-token";
const GITLAB_AUTH_USER: &str = "oauth2";
const DEFAULT_AUTH_USER: &str = "git";

static NODE_KEY_UNSAFE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[^A-Za-z0-9._-]+").expect("valid node key regex"));
static BRANCH_FORBIDDEN_CHARS_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[\x00-\x1f\x7f ~^:?*\[\\]").expect("valid branch chars regex"));
static PROJECT_MIRROR_LOCKS: LazyLock<Mutex<HashMap<Uuid, Arc<AsyncMutex<()>>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// Конфигурация репозитория проекта для хостовых git-операций (расшифрованная в памяти).
#[derive(Clone)]
pub struct HostRepositoryConfig {
    pub id: Uuid,
    pub project_id: Uuid,
    pub provider: String,
    pub url: String,
    pub default_branch: String,
    pub token: Option<String>,
    pub api_base_url: Option<String>,
    pub webhook_secret: Option<String>,
}

impl std::fmt::Debug for HostRepositoryConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HostRepositoryConfig")
            .field("id", &self.id)
            .field("project_id", &self.project_id)
            .field("provider", &self.provider)
            .field("url", &self.url)
            .field("default_branch", &self.default_branch)
            .field("has_token", &self.token.is_some())
            .finish()
    }
}

/// Подготовленная рабочая копия worktree песочницы.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorktreeInfo {
    pub workspace_path: PathBuf,
    pub mirror_path: PathBuf,
    pub branch: String,
    pub base_commit: String,
}

/// Итог бескоммитного слияния веток через `git merge-tree --write-tree` (узел `merge` workflow).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MergeTreeOutcome {
    /// Все ветки успешно слиты в новый коммит `merged_sha` и обновлена `refs/heads/<target_branch>`.
    Merged { merged_sha: String },
    /// Обнаружен конфликт слияния с перечнем конфликтующих путей.
    Conflict { conflicting_files: Vec<String> },
}

/// AAD для шифрования токена репозитория (`project_repository:<id>`).
pub fn repository_aad(repository_id: Uuid) -> String {
    format!("project_repository:{repository_id}")
}

/// AAD для шифрования секрета вебхука репозитория (`project_repository:<id>:webhook_secret`).
pub fn webhook_secret_aad(repository_id: Uuid) -> String {
    format!("project_repository:{repository_id}:webhook_secret")
}

/// Персистентное имя ветки задачи `berry/task-<short8>` (или подветка узла DAG).
pub fn task_branch(task_id: Uuid, node_key: Option<&str>) -> String {
    let hex = task_id.simple().to_string();
    let base = format!("berry/task-{}", &hex[..8]);
    let Some(raw_node) = node_key.map(str::trim).filter(|s| !s.is_empty()) else {
        return base;
    };
    let replaced = NODE_KEY_UNSAFE_RE.replace_all(raw_node, "-");
    let trimmed = replaced.trim_matches(['.', '-', '/']);
    let safe_node: String = trimmed.chars().take(48).collect();
    if safe_node.is_empty() {
        base
    } else {
        format!("{base}/{safe_node}")
    }
}

/// Персистентное имя ветки интерактивной сессии `berry/session-<short8>`.
pub fn session_branch(session_id: Uuid) -> String {
    let hex = session_id.simple().to_string();
    format!("berry/session-{}", &hex[..8])
}

/// Имя detached-ссылки WIP-снимка хода в bare-зеркале (`refs/berry/wip/<turn_hex>`).
pub fn wip_ref_name(turn_id: Uuid) -> String {
    format!("{WIP_REF_PREFIX}{}", turn_id.simple())
}

/// Путь архива WIP-снимка при отсутствии git-репозитория.
pub fn wip_tarball_path(sandbox_root: &Path, turn_id: Uuid) -> PathBuf {
    sandbox_root
        .join("wip")
        .join(format!("{}.tar.gz", turn_id.simple()))
}

/// Возвращает `true`, если ветка является защищённой и публикация в неё системно запрещена.
pub fn is_protected_branch(branch: &str, default_branch: Option<&str>) -> bool {
    let normalized = branch.trim();
    if normalized.is_empty() {
        return true;
    }
    if let Some(def) = default_branch
        && normalized == def.trim()
    {
        return true;
    }
    if PROTECTED_BRANCH_EXACT.contains(&normalized) {
        return true;
    }
    PROTECTED_BRANCH_PREFIXES
        .iter()
        .any(|prefix| normalized.starts_with(prefix))
}

/// Возвращает `true`, если ветка принадлежит агенту (`berry/*` или legacy `agent/*`).
pub fn is_agent_owned_branch(branch: &str) -> bool {
    branch.starts_with("berry/") || branch.starts_with("agent/")
}

/// Проверяет имя ветки git против CLI-инъекций и нарушений `git check-ref-format`.
pub fn validate_branch_name(branch: &str) -> Result<String> {
    let cleaned = branch.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation("Имя ветки не может быть пустым"));
    }
    if cleaned.starts_with('-') || cleaned.starts_with('/') || cleaned.ends_with('/') {
        return Err(AppError::validation(
            "Имя ветки не может начинаться с '-' или '/'",
        ));
    }
    if cleaned.ends_with('.') || cleaned.ends_with(".lock") || cleaned == "@" {
        return Err(AppError::validation("Недопустимое окончание имени ветки"));
    }
    if cleaned.contains("..") || cleaned.contains("//") || cleaned.contains("@{") {
        return Err(AppError::validation(
            "Недопустимая последовательность символов в имени ветки",
        ));
    }
    if BRANCH_FORBIDDEN_CHARS_RE.is_match(cleaned) {
        return Err(AppError::validation(
            "Имя ветки содержит недопустимые символы",
        ));
    }
    for part in cleaned.split('/') {
        if part.is_empty() || part.starts_with('.') || part.ends_with(".lock") {
            return Err(AppError::validation("Недопустимый сегмент в имени ветки"));
        }
    }
    Ok(cleaned.to_string())
}

/// Возвращает `true`, если URL содержит встроенные учётные данные (`https://user:pass@host`).
pub fn has_embedded_credentials(raw_url: &str) -> bool {
    if !raw_url.contains("://") {
        return false;
    }
    Url::parse(raw_url).is_ok_and(|u| u.password().is_some())
}

/// Возвращает `true` для опасного синтаксиса URL git (`-`, `--upload-pack`, `ext::`, управляющие символы).
pub fn has_dangerous_git_url_syntax(raw_url: &str) -> bool {
    let stripped = raw_url.trim();
    if stripped.is_empty() || stripped.starts_with('-') {
        return true;
    }
    if stripped.bytes().any(|b| b < 0x20 || b == 0x7f) {
        return true;
    }
    let lower = stripped.to_ascii_lowercase();
    if lower.starts_with("ext::") {
        return true;
    }
    let first_seg = lower.split('/').next().unwrap_or("");
    first_seg.contains("::")
}

/// Возвращает `true`, если URL указывает на локальный путь или `file://` (scp-подобный ssh — нет).
pub fn is_local_url(raw_url: &str) -> bool {
    if let Ok(parsed) = Url::parse(raw_url) {
        return match parsed.scheme() {
            "http" | "https" | "ssh" | "git" => false,
            "file" => true,
            _ => true,
        };
    }
    // SCP-подобный ssh (`git@github.com:org/repo.git`) — не локальный.
    if let Some((_, tail)) = raw_url.split_once('@')
        && tail.contains(':')
    {
        return false;
    }
    true
}

/// Выделяет origin (`https://host[:port]`) для скоупинга `http.<origin>.extraHeader`.
pub fn http_origin(raw_url: &str) -> Option<String> {
    let parsed = Url::parse(raw_url).ok()?;
    let scheme = parsed.scheme();
    if scheme != "http" && scheme != "https" {
        return None;
    }
    let host = parsed.host_str()?;
    let formatted_host = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host.to_string()
    };
    match parsed.port() {
        Some(port) => Some(format!("{scheme}://{formatted_host}:{port}")),
        None => Some(format!("{scheme}://{formatted_host}")),
    }
}

fn auth_username(provider: &str) -> &'static str {
    match provider {
        GIT_PROVIDER_GITHUB => GITHUB_AUTH_USER,
        GIT_PROVIDER_GITLAB => GITLAB_AUTH_USER,
        GIT_PROVIDER_GITEA => DEFAULT_AUTH_USER,
        _ => DEFAULT_AUTH_USER,
    }
}

/// Сохраняет файлы рабочей копии без git в ограниченный `.tar.gz` (`<= 32 MiB`).
pub fn snapshot_wip_tarball(
    workspace: &Path,
    sandbox_root: &Path,
    turn_id: Uuid,
    max_bytes: usize,
) -> Result<Option<String>> {
    if !workspace.is_dir() {
        return Ok(None);
    }
    let root_real = fs::canonicalize(workspace).map_err(|err| {
        AppError::internal(format!("Не удалось разрешить путь рабочей копии: {err}"))
    })?;
    let mut files = Vec::new();
    collect_wip_files(&root_real, &root_real, &mut files)?;
    if files.is_empty() {
        return Ok(None);
    }
    files.sort();

    let target = wip_tarball_path(sandbox_root, turn_id);
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent).map_err(|err| {
            AppError::internal(format!("Не удалось создать каталог WIP-снимков: {err}"))
        })?;
    }
    let tmp_path = target.with_extension("tar.gz.tmp");

    let build_res: Result<()> = (|| {
        let file = File::create(&tmp_path).map_err(|err| {
            AppError::internal(format!("Не удалось создать временный WIP-архив: {err}"))
        })?;
        let encoder = GzEncoder::new(file, Compression::default());
        let mut tar_builder = tar::Builder::new(encoder);
        let mut total_size = 0usize;

        for (rel, full) in &files {
            let meta = fs::symlink_metadata(full).map_err(|err| {
                AppError::internal(format!("Ошибка чтения метаданных WIP-файла: {err}"))
            })?;
            if meta.file_type().is_symlink() {
                continue;
            }
            if meta.is_file() {
                total_size = total_size.saturating_add(meta.len() as usize);
                if total_size > max_bytes {
                    return Err(AppError::validation_code(
                        "git_failed",
                        format!("Размер WIP-снимка превысил лимит {max_bytes} байт"),
                    ));
                }
                tar_builder
                    .append_path_with_name(full, rel)
                    .map_err(|err| {
                        AppError::internal(format!("Ошибка добавления файла в WIP-архив: {err}"))
                    })?;
            }
        }
        let encoder = tar_builder
            .into_inner()
            .map_err(|err| AppError::internal(format!("Ошибка финализации WIP-архива: {err}")))?;
        let _ = encoder
            .finish()
            .map_err(|err| AppError::internal(format!("Ошибка сжатия WIP-архива: {err}")))?;

        let compressed_len = fs::metadata(&tmp_path)
            .map(|m| m.len() as usize)
            .unwrap_or(0);
        if compressed_len > max_bytes {
            return Err(AppError::validation_code(
                "git_failed",
                format!("Размер WIP-архива превысил лимит {max_bytes} байт"),
            ));
        }
        fs::rename(&tmp_path, &target)
            .map_err(|err| AppError::internal(format!("Не удалось сохранить WIP-архив: {err}")))?;
        Ok(())
    })();

    if let Err(err) = build_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(err);
    }

    Ok(Some(format!("{WIP_TARBALL_PREFIX}{}", turn_id.simple())))
}

fn collect_wip_files(
    root_real: &Path,
    dir: &Path,
    out: &mut Vec<(PathBuf, PathBuf)>,
) -> Result<()> {
    let entries = match fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(_) => return Ok(()),
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        if name == ".berry-sandbox-workspace" || name == ".git" {
            continue;
        }
        let path = entry.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        if meta.is_dir() {
            collect_wip_files(root_real, &path, out)?;
        } else if meta.is_file()
            && let Ok(rel) = path.strip_prefix(root_real)
        {
            out.push((rel.to_path_buf(), path));
        }
    }
    Ok(())
}

/// Восстанавливает файлы рабочей копии из `.tar.gz` WIP-снимка с защитой от traversal,
/// симлинков и zip-bomb DoS (лимиты `WIP_MAX_UNCOMPRESSED_BYTES` и `WIP_MAX_ENTRIES`).
pub fn restore_wip_tarball(workspace: &Path, sandbox_root: &Path, wip_ref: &str) -> Result<bool> {
    restore_wip_tarball_with_limits(
        workspace,
        sandbox_root,
        wip_ref,
        WIP_MAX_UNCOMPRESSED_BYTES,
        WIP_MAX_ENTRIES,
    )
}

/// Восстанавливает `.tar.gz` WIP-снимок с явными ограничениями распакованного объёма и числа записей.
pub fn restore_wip_tarball_with_limits(
    workspace: &Path,
    sandbox_root: &Path,
    wip_ref: &str,
    max_uncompressed_bytes: u64,
    max_entries: usize,
) -> Result<bool> {
    let Some(token) = wip_ref.strip_prefix(WIP_TARBALL_PREFIX).map(str::trim) else {
        return Ok(false);
    };
    if token.is_empty() || !token.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return Ok(false);
    }
    let source = sandbox_root.join("wip").join(format!("{token}.tar.gz"));
    let Ok(meta) = fs::symlink_metadata(&source) else {
        return Ok(false);
    };
    if !meta.is_file() || meta.file_type().is_symlink() {
        return Ok(false);
    }

    fs::create_dir_all(workspace).map_err(|err| {
        AppError::internal(format!("Не удалось создать каталог рабочей копии: {err}"))
    })?;
    let root_real = fs::canonicalize(workspace).map_err(|err| {
        AppError::internal(format!("Не удалось разрешить каталог рабочей копии: {err}"))
    })?;

    let mut staged_files: Vec<PathBuf> = Vec::new();
    let mut created_dirs: Vec<PathBuf> = Vec::new();

    let extract_res: Result<()> = (|| {
        let file = File::open(&source)
            .map_err(|err| AppError::internal(format!("Не удалось открыть WIP-архив: {err}")))?;
        let bounded_reader = GzDecoder::new(file).take(max_uncompressed_bytes.saturating_add(1));
        let mut archive = tar::Archive::new(bounded_reader);
        let mut entry_count = 0usize;
        let mut unpacked_bytes = 0u64;

        {
            let entries = archive.entries().map_err(|err| {
                AppError::validation_code(
                    "git_failed",
                    format!("Не удалось прочитать WIP-архив: {err}"),
                )
            })?;

            for entry_res in entries {
                entry_count = entry_count.saturating_add(1);
                if entry_count > max_entries {
                    return Err(AppError::validation_code(
                        "git_failed",
                        format!("WIP-архив превысил лимит числа записей ({max_entries})"),
                    ));
                }

                let mut entry = entry_res.map_err(|err| {
                    AppError::validation_code(
                        "git_failed",
                        format!("Повреждённый или превысивший лимит WIP-архив: {err}"),
                    )
                })?;

                let entry_type = entry.header().entry_type();
                if entry_type.is_symlink() || entry_type.is_hard_link() {
                    continue;
                }
                let Ok(rel_path) = entry.path().map(|p| p.into_owned()) else {
                    continue;
                };
                if !is_safe_archive_rel_path(&rel_path) {
                    continue;
                }

                let dest = root_real.join(&rel_path);
                if entry_type.is_dir() {
                    ensure_dir_tracked(&root_real, &dest, &mut created_dirs)?;
                } else if entry_type.is_file() {
                    let declared_size = entry.header().size().map_err(|err| {
                        AppError::validation_code(
                            "git_failed",
                            format!("Некорректный размер файла в заголовке WIP-архива: {err}"),
                        )
                    })?;
                    let remaining = max_uncompressed_bytes.saturating_sub(unpacked_bytes);
                    if declared_size > remaining {
                        return Err(AppError::validation_code(
                            "git_failed",
                            format!(
                                "Распакованный размер WIP-архива превысил лимит {max_uncompressed_bytes} байт"
                            ),
                        ));
                    }

                    if let Some(parent) = dest.parent() {
                        ensure_dir_tracked(&root_real, parent, &mut created_dirs)?;
                    }
                    if let Ok(existing) = fs::symlink_metadata(&dest)
                        && existing.file_type().is_symlink()
                    {
                        let _ = fs::remove_file(&dest);
                    }

                    staged_files.push(dest.clone());
                    let mut out_file = OpenOptions::new()
                        .write(true)
                        .create(true)
                        .truncate(true)
                        .open(&dest)
                        .map_err(|err| {
                            AppError::validation_code(
                                "git_failed",
                                format!("Не удалось создать файл при распаковке WIP-архива: {err}"),
                            )
                        })?;

                    let mut limited_entry = (&mut entry).take(remaining.saturating_add(1));
                    let copied =
                        std::io::copy(&mut limited_entry, &mut out_file).map_err(|err| {
                            AppError::validation_code(
                                "git_failed",
                                format!("Ошибка распаковки файла из WIP-архива: {err}"),
                            )
                        })?;
                    unpacked_bytes = unpacked_bytes.saturating_add(copied);
                    if unpacked_bytes > max_uncompressed_bytes {
                        return Err(AppError::validation_code(
                            "git_failed",
                            format!(
                                "Распакованный размер WIP-архива превысил лимит {max_uncompressed_bytes} байт"
                            ),
                        ));
                    }
                }
            }
        }

        if archive.into_inner().limit() == 0 {
            return Err(AppError::validation_code(
                "git_failed",
                format!(
                    "Распакованный поток WIP-архива превысил лимит {max_uncompressed_bytes} байт"
                ),
            ));
        }

        Ok(())
    })();

    if let Err(err) = extract_res {
        for path in staged_files {
            let _ = fs::remove_file(path);
        }
        for dir in created_dirs.into_iter().rev() {
            let _ = fs::remove_dir(dir);
        }
        return Err(err);
    }

    Ok(true)
}

fn ensure_dir_tracked(root_real: &Path, dir: &Path, created_dirs: &mut Vec<PathBuf>) -> Result<()> {
    let Ok(rel) = dir.strip_prefix(root_real) else {
        return Err(AppError::validation_code(
            "git_failed",
            "Путь каталога WIP-архива выходит за пределы рабочей копии",
        ));
    };
    let mut current = root_real.to_path_buf();
    for comp in rel.components() {
        let Component::Normal(seg) = comp else {
            continue;
        };
        current.push(seg);
        match fs::symlink_metadata(&current) {
            Ok(meta) => {
                if meta.file_type().is_symlink() || !meta.is_dir() {
                    return Err(AppError::validation_code(
                        "git_failed",
                        "Небезопасный сегмент каталога при распаковке WIP-архива",
                    ));
                }
            }
            Err(_) => {
                fs::create_dir(&current).map_err(|err| {
                    AppError::validation_code(
                        "git_failed",
                        format!("Не удалось создать каталог при распаковке WIP-архива: {err}"),
                    )
                })?;
                created_dirs.push(current.clone());
            }
        }
    }
    Ok(())
}

/// Удаляет `.tar.gz` WIP-снимок после завершения или отмены хода.
pub fn delete_wip_tarball(sandbox_root: &Path, wip_ref: &str) {
    let Some(token) = wip_ref.strip_prefix(WIP_TARBALL_PREFIX).map(str::trim) else {
        return;
    };
    if token.is_empty() || !token.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return;
    }
    let _ = fs::remove_file(sandbox_root.join("wip").join(format!("{token}.tar.gz")));
}

fn is_safe_archive_rel_path(path: &Path) -> bool {
    if path.is_absolute() {
        return false;
    }
    for comp in path.components() {
        match comp {
            Component::Normal(os) => {
                if os.to_string_lossy().eq_ignore_ascii_case(".git") {
                    return false;
                }
            }
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return false,
        }
    }
    true
}

/// Охрана пер-проектной блокировки bare-зеркала (`tokio::sync::Mutex` + `pg_advisory_lock`).
///
/// При отмене future без явного `release()` реализация `Drop` гарантирует освобождение
/// `pg_advisory_lock` или закрытие соединения, чтобы блокировка не утекла обратно в пул.
struct MirrorLockGuard {
    mem_guard: Option<OwnedMutexGuard<()>>,
    pg_conn: Option<(PoolConnection<Postgres>, String)>,
}

impl MirrorLockGuard {
    async fn release(mut self) {
        if let Some((mut conn, lock_key)) = self.pg_conn.take()
            && sqlx::query("SELECT pg_advisory_unlock(hashtext($1))")
                .bind(&lock_key)
                .execute(&mut *conn)
                .await
                .is_err()
        {
            let _ = conn.close().await;
        }
        let _ = self.mem_guard.take();
    }
}

impl Drop for MirrorLockGuard {
    fn drop(&mut self) {
        let Some((mut conn, lock_key)) = self.pg_conn.take() else {
            return;
        };
        let mem_guard = self.mem_guard.take();
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            handle.spawn(async move {
                let _mem = mem_guard;
                if sqlx::query("SELECT pg_advisory_unlock(hashtext($1))")
                    .bind(&lock_key)
                    .execute(&mut *conn)
                    .await
                    .is_err()
                {
                    let _ = conn.close().await;
                }
            });
        } else {
            // Без активного tokio runtime отцепляем соединение от пула, чтобы закрытие
            // сокета освободило сессионный pg_advisory_lock на стороне PostgreSQL.
            let _detached = conn.detach();
            drop(mem_guard);
        }
    }
}

/// Формирует обязательные флаги `-c` защиты хостового `git` от хуков, fsmonitor и опасных протоколов.
///
/// Всегда отключает `ext`, `git` и `ssh`. Протокол `file` запрещается, если
/// `allow_local_file_protocol == false` (разрешается только для локальных `git bundle`
/// или при `git_allow_local_repos=true` вне production).
pub fn build_git_hardening_args(allow_local_file_protocol: bool) -> Vec<&'static str> {
    let mut args = vec![
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "protocol.git.allow=never",
        "-c",
        "protocol.ssh.allow=never",
    ];
    if !allow_local_file_protocol {
        args.extend(["-c", "protocol.file.allow=never"]);
    }
    args
}

/// Хостовый сервис git-операций над bare-зеркалами проектов.
#[derive(Clone)]
pub struct HostGitService {
    sandbox_root: PathBuf,
    author_name: String,
    author_email: String,
    allow_local_repos: bool,
    allow_private_urls: bool,
    is_production: bool,
    egress_proxy_url: Option<String>,
    egress_proxy_policy_secret: Option<String>,
    max_bundle_bytes: usize,
    pool: Option<PgPool>,
    git_binary: String,
}

impl std::fmt::Debug for HostGitService {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HostGitService")
            .field("sandbox_root", &self.sandbox_root)
            .field("allow_local_repos", &self.allow_local_repos)
            .field("allow_private_urls", &self.allow_private_urls)
            .field("is_production", &self.is_production)
            .field(
                "has_egress_policy_secret",
                &self.egress_proxy_policy_secret.is_some(),
            )
            .field("max_bundle_bytes", &self.max_bundle_bytes)
            .finish()
    }
}

impl HostGitService {
    /// Создаёт `HostGitService` из `Settings` и опционального пула БД (для `pg_advisory_lock`).
    pub fn from_settings(settings: &Settings, pool: Option<PgPool>) -> Self {
        Self {
            sandbox_root: PathBuf::from(&settings.sandbox_root),
            author_name: settings.git_author_name.clone(),
            author_email: settings.git_author_email.clone(),
            allow_local_repos: settings.git_allow_local_repos,
            allow_private_urls: settings.agent_allow_private_provider_urls,
            is_production: settings.is_production(),
            egress_proxy_url: settings.sandbox_egress_proxy_url.clone(),
            egress_proxy_policy_secret: resolve_egress_policy_secret(settings),
            max_bundle_bytes: settings.git_max_bundle_bytes.max(1024),
            pool,
            git_binary: "git".to_string(),
        }
    }

    /// Создаёт сервис с явным корнем песочниц (удобно в тестах).
    pub fn new(sandbox_root: PathBuf, allow_local_repos: bool, pool: Option<PgPool>) -> Self {
        Self {
            sandbox_root,
            author_name: "berry-agent".to_string(),
            author_email: "berry-agent@localhost".to_string(),
            allow_local_repos,
            allow_private_urls: false,
            is_production: false,
            egress_proxy_url: None,
            egress_proxy_policy_secret: None,
            max_bundle_bytes: DEFAULT_GIT_MAX_BUNDLE_BYTES,
            pool,
            git_binary: "git".to_string(),
        }
    }

    /// Путь bare-зеркала проекта `<sandbox_root>/repos/<project_id>.git`.
    pub fn mirror_path(&self, project_id: Uuid) -> PathBuf {
        self.sandbox_root
            .join("repos")
            .join(format!("{project_id}.git"))
    }

    /// Возвращает корень песочниц.
    pub fn sandbox_root(&self) -> &Path {
        &self.sandbox_root
    }

    /// Проверяет настройки удалённого репозитория (схема, SSRF, встроенные креды, локальный URL, ветка).
    pub fn validate_remote(&self, config: &HostRepositoryConfig) -> Result<()> {
        crate::git::validate_repository_url(
            &config.url,
            self.allow_local_repos,
            self.is_production,
            self.allow_private_urls,
        )
        .map_err(|err| AppError::validation_code("repository_not_configured", err.message))?;
        let _ = validate_branch_name(&config.default_branch)
            .map_err(|err| AppError::validation_code("repository_not_configured", err.message))?;
        Ok(())
    }

    /// Проверяет URL удалённого репозитория с реальным DNS-разрешением и проверкой публичности IP.
    async fn validate_remote_dns(&self, config: &HostRepositoryConfig) -> Result<()> {
        self.validate_remote(config)?;
        let trimmed = config.url.trim();
        if is_local_url(trimmed) {
            return Ok(());
        }
        validate_and_resolve_provider_url(trimmed, self.allow_private_urls)
            .await
            .map_err(|err| AppError::validation_code("repository_not_configured", err.message))?;
        Ok(())
    }

    /// Захватывает пер-проектную блокировку (`tokio::sync::Mutex` + `pg_advisory_lock`).
    async fn acquire_mirror_lock(&self, project_id: Uuid) -> Result<MirrorLockGuard> {
        let mutex = {
            let mut map = PROJECT_MIRROR_LOCKS
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            Arc::clone(
                map.entry(project_id)
                    .or_insert_with(|| Arc::new(AsyncMutex::new(()))),
            )
        };
        let mem_guard = mutex.lock_owned().await;

        let pg_conn = if let Some(pool) = &self.pool {
            let lock_key = format!("berry:git:{project_id}");
            let mut conn = pool.acquire().await?;
            sqlx::query("SELECT pg_advisory_lock(hashtext($1))")
                .bind(&lock_key)
                .execute(&mut *conn)
                .await?;
            Some((conn, lock_key))
        } else {
            None
        };

        Ok(MirrorLockGuard {
            mem_guard: Some(mem_guard),
            pg_conn,
        })
    }

    /// Запускает `git` с жёсткими ограничениями протоколов, отключёнными хуками и `core.fsmonitor=false`.
    pub async fn run_git(
        &self,
        args: &[&str],
        cwd: &Path,
        extra_env: Option<&HashMap<String, String>>,
    ) -> Result<CommandOutput> {
        self.run_git_with_file_protocol(
            args,
            cwd,
            extra_env,
            self.allow_local_repos && !self.is_production,
        )
        .await
    }

    /// Запускает `git` с явным контролем `protocol.file.allow` (включается только для локальных bundle или dev-репозиториев).
    pub async fn run_git_with_file_protocol(
        &self,
        args: &[&str],
        cwd: &Path,
        extra_env: Option<&HashMap<String, String>>,
        allow_local_file_protocol: bool,
    ) -> Result<CommandOutput> {
        let mut cmd = Command::new(&self.git_binary);
        cmd.args(build_git_hardening_args(allow_local_file_protocol))
            .args(args)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        if let Some(env) = extra_env {
            cmd.envs(env);
        }

        let output = tokio::time::timeout(Duration::from_secs(GIT_TIMEOUT_SECS), cmd.output())
            .await
            .map_err(|_| {
                AppError::service_unavailable(
                    "git_failed",
                    "Команда git не завершилась за отведённое время",
                )
            })?
            .map_err(|err| AppError::internal(format!("Не удалось запустить git CLI: {err}")))?;

        Ok(CommandOutput {
            status_code: output.status.code().unwrap_or(-1),
            stdout: output.stdout,
            stderr: output.stderr,
        })
    }

    /// Формирует окружение `GIT_CONFIG_COUNT` с origin-scoped Basic auth, `http.followRedirects=false`
    /// и опциональным `http.proxy` через Berry Egress Proxy.
    pub fn build_auth_env(&self, config: &HostRepositoryConfig) -> HashMap<String, String> {
        let mut env = HashMap::new();
        env.insert("GIT_TERMINAL_PROMPT".to_string(), "0".to_string());

        let mut configs: Vec<(String, String)> =
            vec![("http.followRedirects".to_string(), "false".to_string())];
        let origin = http_origin(&config.url);
        if let Some(token) = config.token.as_deref().filter(|t| !t.is_empty()) {
            let username = auth_username(&config.provider);
            let creds = B64_STANDARD.encode(format!("{username}:{token}"));
            let header_key = match &origin {
                Some(orig) => format!("http.{orig}.extraHeader"),
                None => "http.extraHeader".to_string(),
            };
            configs.push((header_key, format!("Authorization: Basic {creds}")));
        }
        if let (Some(proxy), Some(_)) = (self.egress_proxy_url.as_deref(), origin.as_ref())
            && !proxy.trim().is_empty()
        {
            let allowed_domains: Vec<String> = Url::parse(&config.url)
                .ok()
                .and_then(|u| u.host_str().map(|h| h.trim_matches(['[', ']']).to_string()))
                .filter(|h| !h.is_empty())
                .into_iter()
                .collect();
            let effective_proxy = build_policy_proxy_url(
                proxy,
                &allowed_domains,
                self.egress_proxy_policy_secret.as_deref(),
            )
            .unwrap_or_else(|_| proxy.trim().to_string());
            configs.push(("http.proxy".to_string(), effective_proxy));
        }

        env.insert("GIT_CONFIG_COUNT".to_string(), configs.len().to_string());
        for (idx, (k, v)) in configs.into_iter().enumerate() {
            env.insert(format!("GIT_CONFIG_KEY_{idx}"), k);
            env.insert(format!("GIT_CONFIG_VALUE_{idx}"), v);
        }
        env
    }

    fn author_env(&self) -> HashMap<String, String> {
        HashMap::from([
            ("GIT_AUTHOR_NAME".to_string(), self.author_name.clone()),
            ("GIT_AUTHOR_EMAIL".to_string(), self.author_email.clone()),
            ("GIT_COMMITTER_NAME".to_string(), self.author_name.clone()),
            ("GIT_COMMITTER_EMAIL".to_string(), self.author_email.clone()),
        ])
    }

    async fn branch_exists(&self, repo: &Path, branch: &str) -> Result<bool> {
        let repo_str = repo.to_string_lossy();
        let ref_name = format!("refs/heads/{branch}");
        let res = self
            .run_git(
                &[
                    "-C", &repo_str, "show-ref", "--verify", "--quiet", "--", &ref_name,
                ],
                repo,
                None,
            )
            .await?;
        Ok(res.success())
    }

    async fn is_empty_repo(&self, repo: &Path) -> Result<bool> {
        let repo_str = repo.to_string_lossy();
        let res = self
            .run_git(
                &["-C", &repo_str, "rev-list", "--max-count=1", "--all"],
                repo,
                None,
            )
            .await?;
        Ok(!res.success() || res.stdout_lossy().trim().is_empty())
    }

    /// Разрешает ревизию в SHA коммита.
    pub async fn rev_parse(&self, repo: &Path, rev: &str) -> Result<String> {
        let repo_str = repo.to_string_lossy();
        let res = self
            .run_git(&["-C", &repo_str, "rev-parse", "--verify", rev], repo, None)
            .await?;
        if !res.success() {
            return Err(AppError::validation_code(
                "git_failed",
                format!("Не удалось разрешить ревизию: {rev}"),
            ));
        }
        Ok(res.stdout_lossy().trim().to_string())
    }

    /// Создаёт или обновляет bare-зеркало проекта под пер-проектной блокировкой.
    pub async fn ensure_mirror(&self, config: &HostRepositoryConfig) -> Result<PathBuf> {
        self.validate_remote(config)?;
        let guard = self.acquire_mirror_lock(config.project_id).await?;
        let res = self.ensure_mirror_locked(config).await;
        guard.release().await;
        res
    }

    async fn ensure_mirror_locked(&self, config: &HostRepositoryConfig) -> Result<PathBuf> {
        self.validate_remote_dns(config).await?;
        let mirror = self.mirror_path(config.project_id);
        let parent = mirror.parent().unwrap_or(&self.sandbox_root);
        fs::create_dir_all(parent).map_err(|err| {
            AppError::internal(format!("Не удалось создать каталог зеркал git: {err}"))
        })?;
        let auth_env = self.build_auth_env(config);
        let mirror_str = mirror.to_string_lossy().into_owned();

        if !mirror.exists() {
            let clone = self
                .run_git(
                    &["clone", "--bare", "--", &config.url, &mirror_str],
                    parent,
                    Some(&auth_env),
                )
                .await?;
            if !clone.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось создать bare-зеркало репозитория",
                ));
            }
            tracing::info!(project_id = %config.project_id, "sandbox.mirror_created");
            return Ok(mirror);
        }

        let set_url = self
            .run_git(
                &[
                    "-C",
                    &mirror_str,
                    "remote",
                    "set-url",
                    "origin",
                    "--",
                    &config.url,
                ],
                &mirror,
                None,
            )
            .await?;
        if !set_url.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось обновить URL bare-зеркала",
            ));
        }

        let fetch = self
            .run_git(
                &[
                    "-C",
                    &mirror_str,
                    "fetch",
                    "origin",
                    "--",
                    "+refs/heads/*:refs/remotes/origin/*",
                ],
                &mirror,
                Some(&auth_env),
            )
            .await?;
        if !fetch.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось обновить bare-зеркало репозитория",
            ));
        }

        // Проецируем удалённые не-агентские ветки в refs/heads/*, не затирая berry/* и agent/*.
        let refs = self
            .run_git(
                &[
                    "-C",
                    &mirror_str,
                    "for-each-ref",
                    "--format=%(refname:lstrip=3) %(objectname)",
                    "refs/remotes/origin",
                ],
                &mirror,
                None,
            )
            .await?;
        if refs.success() {
            for line in refs.stdout_lossy().lines() {
                let Some((ref_branch, sha)) = line.trim().split_once(' ') else {
                    continue;
                };
                if ref_branch.is_empty()
                    || ref_branch == "HEAD"
                    || is_agent_owned_branch(ref_branch)
                {
                    continue;
                }
                let full_ref = format!("refs/heads/{ref_branch}");
                let _ = self
                    .run_git(
                        &["-C", &mirror_str, "update-ref", &full_ref, sha],
                        &mirror,
                        None,
                    )
                    .await;
            }
        }
        Ok(mirror)
    }

    /// Готовит рабочую копию worktree на персистентной ветке задачи или сессии.
    pub async fn prepare_worktree(
        &self,
        config: &HostRepositoryConfig,
        workspace: &Path,
        branch: &str,
    ) -> Result<WorktreeInfo> {
        self.validate_remote(config)?;
        let checked_branch = validate_branch_name(branch)?;
        let guard = self.acquire_mirror_lock(config.project_id).await?;
        let res = self
            .prepare_worktree_locked(config, workspace, &checked_branch)
            .await;
        guard.release().await;
        res
    }

    async fn prepare_worktree_locked(
        &self,
        config: &HostRepositoryConfig,
        workspace: &Path,
        branch: &str,
    ) -> Result<WorktreeInfo> {
        let mirror = self.ensure_mirror_locked(config).await?;
        let mirror_str = mirror.to_string_lossy().into_owned();
        let ws_str = workspace.to_string_lossy().into_owned();

        if workspace.join(".git").is_file() {
            let base_commit = self
                .safe_base_commit(&mirror, branch, &config.default_branch)
                .await?;
            return Ok(WorktreeInfo {
                workspace_path: workspace.to_path_buf(),
                mirror_path: mirror,
                branch: branch.to_string(),
                base_commit,
            });
        }

        if let Some(parent) = workspace.parent() {
            fs::create_dir_all(parent).map_err(|err| {
                AppError::internal(format!(
                    "Не удалось создать родительский каталог worktree: {err}"
                ))
            })?;
        }
        let _ = self
            .run_git(&["-C", &mirror_str, "worktree", "prune"], &mirror, None)
            .await;

        if self.branch_exists(&mirror, branch).await? {
            let add = self
                .run_git(
                    &[
                        "-C",
                        &mirror_str,
                        "worktree",
                        "add",
                        "--force",
                        "--",
                        &ws_str,
                        branch,
                    ],
                    &mirror,
                    None,
                )
                .await?;
            if !add.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось открыть рабочую копию существующей ветки",
                ));
            }
            let base_commit = self
                .safe_base_commit(&mirror, branch, &config.default_branch)
                .await?;
            return Ok(WorktreeInfo {
                workspace_path: workspace.to_path_buf(),
                mirror_path: mirror,
                branch: branch.to_string(),
                base_commit,
            });
        }

        if self.is_empty_repo(&mirror).await?
            || !self.branch_exists(&mirror, &config.default_branch).await?
        {
            fs::create_dir_all(workspace).map_err(|err| {
                AppError::internal(format!("Не удалось создать каталог рабочей копии: {err}"))
            })?;
            let parent = workspace.parent().unwrap_or(&self.sandbox_root);
            let init = self
                .run_git(&["init", "-b", branch, "--", &ws_str], parent, None)
                .await?;
            if !init.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось создать рабочую копию в пустом репозитории",
                ));
            }
            let _ = self
                .run_git(
                    &["-C", &ws_str, "remote", "add", "origin", "--", &mirror_str],
                    workspace,
                    None,
                )
                .await;
            return Ok(WorktreeInfo {
                workspace_path: workspace.to_path_buf(),
                mirror_path: mirror,
                branch: branch.to_string(),
                base_commit: String::new(),
            });
        }

        let add = self
            .run_git(
                &[
                    "-C",
                    &mirror_str,
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    "--",
                    &ws_str,
                    &config.default_branch,
                ],
                &mirror,
                None,
            )
            .await?;
        if !add.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось создать рабочую копию песочницы",
            ));
        }
        let base_commit = self.rev_parse(&mirror, &config.default_branch).await?;
        Ok(WorktreeInfo {
            workspace_path: workspace.to_path_buf(),
            mirror_path: mirror,
            branch: branch.to_string(),
            base_commit,
        })
    }

    async fn safe_base_commit(
        &self,
        mirror: &Path,
        branch: &str,
        default_branch: &str,
    ) -> Result<String> {
        if self.is_empty_repo(mirror).await? {
            return Ok(String::new());
        }
        let mirror_str = mirror.to_string_lossy().into_owned();
        if self.branch_exists(mirror, default_branch).await? {
            if self.branch_exists(mirror, branch).await? {
                let mb = self
                    .run_git(
                        &[
                            "-C",
                            &mirror_str,
                            "merge-base",
                            "--",
                            branch,
                            default_branch,
                        ],
                        mirror,
                        None,
                    )
                    .await?;
                let sha = mb.stdout_lossy().trim().to_string();
                if mb.success() && !sha.is_empty() {
                    return Ok(sha);
                }
            }
            return self.rev_parse(mirror, default_branch).await;
        }
        if self.branch_exists(mirror, branch).await? {
            return self.rev_parse(mirror, branch).await;
        }
        Ok(String::new())
    }

    /// Экспортирует ветку из bare-зеркала в ограниченный `git bundle` на диске (`<= git_max_bundle_bytes`).
    pub async fn export_branch_bundle(
        &self,
        project_id: Uuid,
        branch: &str,
        dest_path: &Path,
        max_bytes: Option<usize>,
    ) -> Result<Option<PathBuf>> {
        let limit = max_bytes.unwrap_or(self.max_bundle_bytes);
        let checked_branch = validate_branch_name(branch)?;
        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let mirror = self.mirror_path(project_id);
            if !mirror.exists() || self.is_empty_repo(&mirror).await? {
                return Ok(None);
            }
            if !self.branch_exists(&mirror, &checked_branch).await? {
                return Ok(None);
            }
            if let Some(parent) = dest_path.parent() {
                fs::create_dir_all(parent).map_err(|err| {
                    AppError::internal(format!("Не удалось создать каталог bundle: {err}"))
                })?;
            }
            let mirror_str = mirror.to_string_lossy().into_owned();
            let dest_str = dest_path.to_string_lossy().into_owned();
            let ref_spec = format!("refs/heads/{checked_branch}");
            let out = self
                .run_git(
                    &["-C", &mirror_str, "bundle", "create", &dest_str, &ref_spec],
                    &mirror,
                    None,
                )
                .await?;
            if !out.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось создать git bundle для передачи в песочницу",
                ));
            }
            let size = fs::metadata(dest_path)
                .map(|m| m.len() as usize)
                .unwrap_or(0);
            if size > limit {
                let _ = fs::remove_file(dest_path);
                return Err(AppError::validation_code(
                    "git_failed",
                    format!("Размер git bundle ({size} байт) превысил лимит {limit} байт"),
                ));
            }
            Ok(Some(dest_path.to_path_buf()))
        }
        .await;
        guard.release().await;
        res
    }

    /// Импортирует `git bundle` в bare-зеркало с `transfer.fsckObjects=true`,
    /// `fetch.fsckObjects=true`, проверкой `--is-ancestor` и атомарным `update-ref` через staging ref.
    pub async fn import_branch_bundle(
        &self,
        project_id: Uuid,
        bundle_path: &Path,
        branch: &str,
        expected_base_commit: Option<&str>,
        max_bytes: Option<usize>,
    ) -> Result<String> {
        let limit = max_bytes.unwrap_or(self.max_bundle_bytes);
        let checked_branch = validate_branch_name(branch)?;

        let meta = fs::symlink_metadata(bundle_path).map_err(|_| {
            AppError::conflict_code(
                "git_metadata_tampered",
                "Файл git bundle отсутствует или недоступен",
            )
        })?;
        if !meta.is_file() || meta.file_type().is_symlink() {
            return Err(AppError::conflict_code(
                "git_metadata_tampered",
                "Файл git bundle не является регулярным файлом",
            ));
        }
        let size = meta.len() as usize;
        if size > limit {
            return Err(AppError::validation_code(
                "git_failed",
                format!("Входящий git bundle ({size} байт) превысил лимит {limit} байт"),
            ));
        }

        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let mirror = self.mirror_path(project_id);
            if !mirror.exists() {
                return Err(AppError::validation_code(
                    "repository_not_configured",
                    "Bare-зеркало репозитория не инициализировано",
                ));
            }
            let mirror_str = mirror.to_string_lossy().into_owned();
            let bundle_str = bundle_path.to_string_lossy().into_owned();

            let verify = self
                .run_git_with_file_protocol(
                    &[
                        "-C",
                        &mirror_str,
                        "-c",
                        "transfer.fsckObjects=true",
                        "bundle",
                        "verify",
                        "--",
                        &bundle_str,
                    ],
                    &mirror,
                    None,
                    true,
                )
                .await?;
            if !verify.success() {
                return Err(AppError::conflict_code(
                    "git_metadata_tampered",
                    "Входящий git bundle не прошёл проверку целостности (fsck/verify)",
                ));
            }

            let staging_ref = format!("refs/berry/staging/{}", Uuid::new_v4().simple());
            let fetch_refspec = format!("+refs/heads/{checked_branch}:{staging_ref}");
            let fetch_result: Result<String> = async {
                let fetch = self
                    .run_git_with_file_protocol(
                        &[
                            "-C",
                            &mirror_str,
                            "-c",
                            "transfer.fsckObjects=true",
                            "-c",
                            "fetch.fsckObjects=true",
                            "fetch",
                            "--no-tags",
                            &bundle_str,
                            &fetch_refspec,
                        ],
                        &mirror,
                        None,
                        true,
                    )
                    .await?;
                if !fetch.success() {
                    return Err(AppError::conflict_code(
                        "git_metadata_tampered",
                        "Не удалось безопасно распаковать git bundle в bare-зеркало",
                    ));
                }
                let new_sha = self.rev_parse(&mirror, &staging_ref).await?;
                if let Some(base) = expected_base_commit.filter(|s| !s.is_empty()) {
                    let anc = self
                        .run_git(
                            &[
                                "-C",
                                &mirror_str,
                                "merge-base",
                                "--is-ancestor",
                                base,
                                &new_sha,
                            ],
                            &mirror,
                            None,
                        )
                        .await?;
                    if !anc.success() {
                        return Err(AppError::conflict_code(
                            "git_metadata_tampered",
                            "История входящего git bundle не содержит базовый коммит ветки",
                        ));
                    }
                }
                let target_ref = format!("refs/heads/{checked_branch}");
                let upd = self
                    .run_git(
                        &["-C", &mirror_str, "update-ref", &target_ref, &new_sha],
                        &mirror,
                        None,
                    )
                    .await?;
                if !upd.success() {
                    return Err(AppError::service_unavailable(
                        "git_failed",
                        "Не удалось обновить ссылку ветки в зеркале",
                    ));
                }
                Ok(new_sha)
            }
            .await;

            // Всегда удаляем staging ref независимо от исхода.
            let _ = self
                .run_git(
                    &["-C", &mirror_str, "update-ref", "-d", &staging_ref],
                    &mirror,
                    None,
                )
                .await;
            fetch_result
        }
        .await;
        guard.release().await;
        res
    }

    /// Гарантирует наличие ветки `branch` в bare-зеркале (для `volume`-режима песочницы без хостового worktree).
    ///
    /// Возвращает `(mirror_path, base_commit)`. Если репозиторий пуст, `base_commit` пуст.
    pub async fn ensure_branch_in_mirror(
        &self,
        config: &HostRepositoryConfig,
        branch: &str,
    ) -> Result<(PathBuf, String)> {
        self.validate_remote(config)?;
        let checked_branch = validate_branch_name(branch)?;
        let guard = self.acquire_mirror_lock(config.project_id).await?;
        let res = async {
            let mirror = self.ensure_mirror_locked(config).await?;
            if self.is_empty_repo(&mirror).await? {
                return Ok((mirror, String::new()));
            }
            if !self.branch_exists(&mirror, &checked_branch).await?
                && self.branch_exists(&mirror, &config.default_branch).await?
            {
                let base_sha = self.rev_parse(&mirror, &config.default_branch).await?;
                let mirror_str = mirror.to_string_lossy().into_owned();
                let target_ref = format!("refs/heads/{checked_branch}");
                let upd = self
                    .run_git(
                        &["-C", &mirror_str, "update-ref", &target_ref, &base_sha],
                        &mirror,
                        None,
                    )
                    .await?;
                if !upd.success() {
                    return Err(AppError::service_unavailable(
                        "git_failed",
                        "Не удалось создать ветку песочницы в bare-зеркале",
                    ));
                }
                return Ok((mirror, base_sha));
            }
            let base_commit = self
                .safe_base_commit(&mirror, &checked_branch, &config.default_branch)
                .await?;
            Ok((mirror, base_commit))
        }
        .await;
        guard.release().await;
        res
    }

    /// Экспортирует произвольную валидированную ссылку (`refs/heads/*` или `refs/berry/wip/*`) в `git bundle`.
    pub async fn export_ref_bundle(
        &self,
        project_id: Uuid,
        git_ref: &str,
        dest_path: &Path,
        max_bytes: Option<usize>,
    ) -> Result<Option<PathBuf>> {
        let limit = max_bytes.unwrap_or(self.max_bundle_bytes);
        validate_export_ref(git_ref)?;
        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let mirror = self.mirror_path(project_id);
            if !mirror.exists() || self.is_empty_repo(&mirror).await? {
                return Ok(None);
            }
            let mirror_str = mirror.to_string_lossy().into_owned();
            let check = self
                .run_git(
                    &[
                        "-C",
                        &mirror_str,
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        git_ref,
                    ],
                    &mirror,
                    None,
                )
                .await?;
            if !check.success() {
                return Ok(None);
            }
            if let Some(parent) = dest_path.parent() {
                fs::create_dir_all(parent).map_err(|err| {
                    AppError::internal(format!("Не удалось создать каталог bundle: {err}"))
                })?;
            }
            let dest_str = dest_path.to_string_lossy().into_owned();
            let out = self
                .run_git(
                    &["-C", &mirror_str, "bundle", "create", &dest_str, git_ref],
                    &mirror,
                    None,
                )
                .await?;
            if !out.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось создать git bundle для ссылки зеркала",
                ));
            }
            let size = fs::metadata(dest_path)
                .map(|m| m.len() as usize)
                .unwrap_or(0);
            if size > limit {
                let _ = fs::remove_file(dest_path);
                return Err(AppError::validation_code(
                    "git_failed",
                    format!("Размер git bundle ({size} байт) превысил лимит {limit} байт"),
                ));
            }
            Ok(Some(dest_path.to_path_buf()))
        }
        .await;
        guard.release().await;
        res
    }

    /// Импортирует WIP-снимок `refs/berry/wip/<hex>` из `git bundle` в bare-зеркало с `fsckObjects=true`.
    pub async fn import_ref_bundle(
        &self,
        project_id: Uuid,
        bundle_path: &Path,
        target_ref: &str,
        max_bytes: Option<usize>,
    ) -> Result<String> {
        let limit = max_bytes.unwrap_or(self.max_bundle_bytes);
        validate_wip_ref(target_ref)?;

        let meta = fs::symlink_metadata(bundle_path).map_err(|_| {
            AppError::conflict_code(
                "git_metadata_tampered",
                "Файл WIP git bundle отсутствует или недоступен",
            )
        })?;
        if !meta.is_file() || meta.file_type().is_symlink() {
            return Err(AppError::conflict_code(
                "git_metadata_tampered",
                "Файл WIP git bundle не является регулярным файлом",
            ));
        }
        let size = meta.len() as usize;
        if size > limit {
            return Err(AppError::validation_code(
                "git_failed",
                format!("Входящий WIP git bundle ({size} байт) превысил лимит {limit} байт"),
            ));
        }

        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let mirror = self.mirror_path(project_id);
            if !mirror.exists() {
                return Err(AppError::validation_code(
                    "repository_not_configured",
                    "Bare-зеркало репозитория не инициализировано",
                ));
            }
            let mirror_str = mirror.to_string_lossy().into_owned();
            let bundle_str = bundle_path.to_string_lossy().into_owned();

            let verify = self
                .run_git_with_file_protocol(
                    &[
                        "-C",
                        &mirror_str,
                        "-c",
                        "transfer.fsckObjects=true",
                        "bundle",
                        "verify",
                        "--",
                        &bundle_str,
                    ],
                    &mirror,
                    None,
                    true,
                )
                .await?;
            if !verify.success() {
                return Err(AppError::conflict_code(
                    "git_metadata_tampered",
                    "Входящий WIP git bundle не прошёл проверку целостности",
                ));
            }

            let staging_ref = format!("refs/berry/staging/{}", Uuid::new_v4().simple());
            let fetch_refspec = format!("+{target_ref}:{staging_ref}");
            let fetch_result: Result<String> = async {
                let fetch = self
                    .run_git_with_file_protocol(
                        &[
                            "-C",
                            &mirror_str,
                            "-c",
                            "transfer.fsckObjects=true",
                            "-c",
                            "fetch.fsckObjects=true",
                            "fetch",
                            "--no-tags",
                            &bundle_str,
                            &fetch_refspec,
                        ],
                        &mirror,
                        None,
                        true,
                    )
                    .await?;
                if !fetch.success() {
                    return Err(AppError::conflict_code(
                        "git_metadata_tampered",
                        "Не удалось распаковать WIP git bundle в bare-зеркало",
                    ));
                }
                let new_sha = self.rev_parse(&mirror, &staging_ref).await?;
                let upd = self
                    .run_git(
                        &["-C", &mirror_str, "update-ref", target_ref, &new_sha],
                        &mirror,
                        None,
                    )
                    .await?;
                if !upd.success() {
                    return Err(AppError::service_unavailable(
                        "git_failed",
                        "Не удалось обновить WIP-ссылку в bare-зеркале",
                    ));
                }
                Ok(new_sha)
            }
            .await;

            let _ = self
                .run_git(
                    &["-C", &mirror_str, "update-ref", "-d", &staging_ref],
                    &mirror,
                    None,
                )
                .await;
            fetch_result
        }
        .await;
        guard.release().await;
        res
    }

    /// Экспортирует ветку (или `HEAD`, если ветка отсутствует) из bare-зеркала под пер-проектной блокировкой.
    ///
    /// Возвращает `Some((bundle_path, bundle_ref, checkout_branch))` или `None`, если зеркало отсутствует или пусто.
    /// Проверяет `<sandbox_root>/repos/<project_id>.git` с fallback на `<sandbox_root>/mirrors/<project_id>.git`.
    pub async fn export_branch_bundle_with_fallback(
        &self,
        project_id: Uuid,
        branch: &str,
        dest_path: &Path,
        max_bytes: Option<usize>,
    ) -> Result<Option<(PathBuf, String, String)>> {
        let limit = max_bytes.unwrap_or(self.max_bundle_bytes);
        let checked_branch = validate_branch_name(branch).ok();
        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let primary = self.mirror_path(project_id);
            let legacy = self
                .sandbox_root
                .join("mirrors")
                .join(format!("{project_id}.git"));
            let mirror = if primary.is_dir() {
                primary
            } else if legacy.is_dir() {
                legacy
            } else {
                return Ok(None);
            };
            if self.is_empty_repo(&mirror).await? {
                return Ok(None);
            }

            let mirror_str = mirror.to_string_lossy().into_owned();
            let (bundle_ref, checkout_branch) = if let Some(ref b) = checked_branch
                && self.branch_exists(&mirror, b).await?
            {
                (format!("refs/heads/{b}"), b.clone())
            } else {
                let head_check = self
                    .run_git(
                        &[
                            "-C",
                            &mirror_str,
                            "rev-parse",
                            "--verify",
                            "--quiet",
                            "HEAD",
                        ],
                        &mirror,
                        None,
                    )
                    .await?;
                if !head_check.success() {
                    return Ok(None);
                }
                let sym = self
                    .run_git(
                        &["-C", &mirror_str, "symbolic-ref", "--short", "HEAD"],
                        &mirror,
                        None,
                    )
                    .await?;
                let fallback_branch = sym
                    .success()
                    .then(|| sym.stdout_lossy().trim().to_string())
                    .and_then(|s| validate_branch_name(&s).ok())
                    .or(checked_branch)
                    .unwrap_or_else(|| "main".to_string());
                ("HEAD".to_string(), fallback_branch)
            };

            if let Some(parent) = dest_path.parent() {
                fs::create_dir_all(parent).map_err(|err| {
                    AppError::internal(format!("Не удалось создать каталог bundle: {err}"))
                })?;
            }
            let dest_str = dest_path.to_string_lossy().into_owned();
            let out = self
                .run_git(
                    &[
                        "-C",
                        &mirror_str,
                        "bundle",
                        "create",
                        &dest_str,
                        &bundle_ref,
                    ],
                    &mirror,
                    None,
                )
                .await?;
            if !out.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось создать git bundle из bare-зеркала",
                ));
            }
            let size = fs::metadata(dest_path)
                .map(|m| m.len() as usize)
                .unwrap_or(0);
            if size > limit {
                let _ = fs::remove_file(dest_path);
                return Err(AppError::validation_code(
                    "git_failed",
                    format!("Размер git bundle ({size} байт) превысил лимит {limit} байт"),
                ));
            }
            Ok(Some((dest_path.to_path_buf(), bundle_ref, checkout_branch)))
        }
        .await;
        guard.release().await;
        res
    }

    /// Безопасно распаковывает локальный `git bundle` в изолированный рабочий каталог (для `bind`-режима).
    pub async fn unpack_bundle_into_dir(
        &self,
        bundle_path: &Path,
        dest_dir: &Path,
        checkout_branch: &str,
        bundle_ref: &str,
    ) -> Result<()> {
        let checked_branch = validate_branch_name(checkout_branch)?;
        if bundle_ref != "HEAD" {
            validate_export_ref(bundle_ref)?;
        }
        fs::create_dir_all(dest_dir).map_err(|err| {
            AppError::internal(format!("Не удалось создать рабочий каталог gate: {err}"))
        })?;
        let dest_str = dest_dir.to_string_lossy().into_owned();
        let bundle_str = bundle_path.to_string_lossy().into_owned();

        let init = self
            .run_git_with_file_protocol(&["-C", &dest_str, "init", "-q"], dest_dir, None, true)
            .await?;
        if !init.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось инициализировать рабочий каталог из bundle",
            ));
        }
        let fetch = self
            .run_git_with_file_protocol(
                &[
                    "-C",
                    &dest_str,
                    "-c",
                    "transfer.fsckObjects=true",
                    "-c",
                    "fetch.fsckObjects=true",
                    "fetch",
                    "--no-tags",
                    &bundle_str,
                    bundle_ref,
                ],
                dest_dir,
                None,
                true,
            )
            .await?;
        if !fetch.success() {
            return Err(AppError::conflict_code(
                "git_metadata_tampered",
                "Не удалось безопасно распаковать git bundle в рабочий каталог",
            ));
        }
        let checkout = self
            .run_git_with_file_protocol(
                &[
                    "-C",
                    &dest_str,
                    "checkout",
                    "-f",
                    "-B",
                    &checked_branch,
                    "FETCH_HEAD",
                ],
                dest_dir,
                None,
                true,
            )
            .await?;
        if !checkout.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось переключить рабочий каталог на ветку из bundle",
            ));
        }
        Ok(())
    }

    /// Проверяет и при необходимости восстанавливает файл `.git` worktree (защита от подмены и симлинков).
    pub fn verify_git_file(&self, workdir: &Path, mirror: &Path) -> Result<()> {
        let git_file = workdir.join(".git");
        let worktrees = mirror.join("worktrees");
        if !worktrees.is_dir() {
            return Err(AppError::conflict_code(
                "git_metadata_tampered",
                "Метаданные git рабочей копии не найдены в зеркале",
            ));
        }

        // Если .git подменён симлинком — немедленно удаляем сам симлинк и никогда не пишем через него.
        if let Ok(meta) = fs::symlink_metadata(&git_file)
            && meta.file_type().is_symlink()
        {
            fs::remove_file(&git_file).map_err(|_| {
                AppError::conflict_code(
                    "git_metadata_tampered",
                    "Не удалось удалить подменённый симлинк .git рабочей копии",
                )
            })?;
            tracing::warn!(workspace = %workdir.display(), "sandbox.git_file_symlink_removed");
        }

        let expected_gitfile = canonicalize_parent_plus_name(&git_file);

        let mut admin_dir: Option<PathBuf> = None;
        if let Ok(entries) = fs::read_dir(&worktrees) {
            for entry in entries.flatten() {
                let candidate = entry.path();
                let pointer = candidate.join("gitdir");
                if let Ok(content) = fs::read_to_string(&pointer) {
                    let trimmed = content.trim();
                    if !trimmed.is_empty() {
                        let ptr_path = PathBuf::from(trimmed);
                        let resolved = canonicalize_parent_plus_name(&ptr_path);
                        if resolved == expected_gitfile {
                            admin_dir = Some(candidate);
                            break;
                        }
                    }
                }
            }
        }
        let Some(admin) = admin_dir else {
            return Err(AppError::conflict_code(
                "git_metadata_tampered",
                "Метаданные git рабочей копии не найдены в зеркале: коммит отменён",
            ));
        };
        let expected_admin = fs::canonicalize(&admin).unwrap_or(admin);

        if let Ok(meta) = fs::symlink_metadata(&git_file) {
            if meta.file_type().is_symlink() {
                fs::remove_file(&git_file).map_err(|_| {
                    AppError::conflict_code(
                        "git_metadata_tampered",
                        "Не удалось удалить подменённый симлинк .git рабочей копии",
                    )
                })?;
            } else if meta.is_dir() {
                return Err(AppError::conflict_code(
                    "git_metadata_tampered",
                    "Не удалось восстановить метаданные git: путь .git занят каталогом",
                ));
            } else if meta.is_file() {
                let mut read_opts = OpenOptions::new();
                read_opts.read(true);
                #[cfg(unix)]
                {
                    read_opts.custom_flags(libc::O_NOFOLLOW);
                }
                if let Ok(mut f) = read_opts.open(&git_file) {
                    let mut current = String::new();
                    if f.read_to_string(&mut current).is_ok()
                        && let Some(raw_dir) = current.trim().strip_prefix("gitdir:")
                    {
                        let cur_path = PathBuf::from(raw_dir.trim());
                        let cur_resolved = fs::canonicalize(&cur_path).unwrap_or(cur_path);
                        if cur_resolved == expected_admin {
                            return Ok(());
                        }
                    }
                }
                // Файл подменён — удаляем перед атомарным пересозданием через O_NOFOLLOW + create_new.
                fs::remove_file(&git_file).map_err(|_| {
                    AppError::conflict_code(
                        "git_metadata_tampered",
                        "Не удалось удалить повреждённый файл .git рабочей копии",
                    )
                })?;
            }
        }

        let mut write_opts = OpenOptions::new();
        write_opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            write_opts.custom_flags(libc::O_NOFOLLOW);
        }
        let mut recreated = write_opts.open(&git_file).map_err(|_| {
            AppError::conflict_code(
                "git_metadata_tampered",
                "Не удалось восстановить метаданные git рабочей копии",
            )
        })?;
        recreated
            .write_all(format!("gitdir: {}\n", expected_admin.display()).as_bytes())
            .map_err(|_| {
                AppError::conflict_code(
                    "git_metadata_tampered",
                    "Не удалось записать метаданные git рабочей копии",
                )
            })?;
        tracing::warn!(workspace = %workdir.display(), "sandbox.git_metadata_restored");
        Ok(())
    }

    /// Фиксирует изменения рабочей копии коммитом (`--no-verify`) с опциональным списком `paths`.
    pub async fn commit_changes(
        &self,
        workdir: &Path,
        mirror: &Path,
        message: &str,
        paths: Option<&[String]>,
    ) -> Result<String> {
        self.verify_git_file(workdir, mirror)?;
        let ws_str = workdir.to_string_lossy().into_owned();

        let add = if let Some(list) = paths.filter(|p| !p.is_empty()) {
            let clean: Vec<&str> = list
                .iter()
                .map(String::as_str)
                .filter(|p| !p.is_empty() && !p.starts_with('-'))
                .collect();
            if clean.is_empty() {
                return Err(AppError::validation_code(
                    "git_failed",
                    "Список путей для коммита не содержит валидных путей",
                ));
            }
            let mut args = vec!["-C", &ws_str, "add", "--"];
            args.extend(clean);
            self.run_git(&args, workdir, None).await?
        } else {
            self.run_git(&["-C", &ws_str, "add", "-A"], workdir, None)
                .await?
        };
        if !add.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось подготовить изменения к коммиту",
            ));
        }

        let author_env = self.author_env();
        let commit = self
            .run_git(
                &["-C", &ws_str, "commit", "--no-verify", "-m", message],
                workdir,
                Some(&author_env),
            )
            .await?;
        if !commit.success() {
            let combined = format!(
                "{} {}",
                commit.stdout_lossy().to_ascii_lowercase(),
                commit.stderr_lossy().to_ascii_lowercase()
            );
            if combined.contains("nothing to commit") || combined.contains("nothing added") {
                return Err(AppError::conflict_code(
                    "git_nothing_to_commit",
                    "В рабочей копии нет изменений для коммита",
                ));
            }
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось закоммитить изменения",
            ));
        }
        self.rev_parse(workdir, "HEAD").await
    }

    /// Публикует ветку агента из bare-зеркала в `origin` (хостовый `git_push`).
    ///
    /// Строго блокирует защищённые ветки (`trunk`, `main`, `master`, `release/*`, `default_branch`)
    /// и любые не-агентские ветки, проверяет `--is-ancestor`, использует `GIT_CONFIG_COUNT`
    /// с origin-scoped Basic auth и `http.followRedirects=false`.
    pub async fn publish_branch(
        &self,
        mirror: &Path,
        branch: &str,
        base_commit: &str,
        config: &HostRepositoryConfig,
    ) -> Result<()> {
        self.validate_remote_dns(config).await?;
        let checked_branch = validate_branch_name(branch)?;
        if is_protected_branch(&checked_branch, Some(&config.default_branch))
            || !is_agent_owned_branch(&checked_branch)
        {
            return Err(AppError::conflict_code(
                "push_rejected",
                "Публикация в защищённую или не-агентскую ветку запрещена",
            ));
        }

        let guard = self.acquire_mirror_lock(config.project_id).await?;
        let res = async {
            let mirror_str = mirror.to_string_lossy().into_owned();
            if !base_commit.is_empty() {
                let anc = self
                    .run_git(
                        &[
                            "-C",
                            &mirror_str,
                            "merge-base",
                            "--is-ancestor",
                            base_commit,
                            &checked_branch,
                        ],
                        mirror,
                        None,
                    )
                    .await?;
                if !anc.success() {
                    return Err(AppError::conflict_code(
                        "push_rejected",
                        "Базовый коммит не является предком вершины ветки: публикация отклонена",
                    ));
                }
            }
            let auth_env = self.build_auth_env(config);
            let refspec = format!("refs/heads/{checked_branch}:refs/heads/{checked_branch}");
            let push = self
                .run_git(
                    &["-C", &mirror_str, "push", "--", "origin", &refspec],
                    mirror,
                    Some(&auth_env),
                )
                .await?;
            if !push.success() {
                return Err(AppError::conflict_code(
                    "push_rejected",
                    "Удалённый репозиторий отклонил публикацию ветки",
                ));
            }
            tracing::info!(branch = %checked_branch, "sandbox.branch_published");
            Ok(())
        }
        .await;
        guard.release().await;
        res
    }

    /// Сохраняет незакоммиченные правки worktree в detached-ссылку `refs/berry/wip/<turn_id>`
    /// без изменения основного индекса (через временный `GIT_INDEX_FILE`).
    pub async fn snapshot_wip(
        &self,
        workspace: &Path,
        mirror_path: &Path,
        turn_id: Uuid,
        project_id: Option<Uuid>,
    ) -> Result<Option<String>> {
        if !workspace.is_dir() || !mirror_path.is_dir() {
            return Ok(None);
        }
        let ws_str = workspace.to_string_lossy().into_owned();
        let status = self
            .run_git(
                &[
                    "-C",
                    &ws_str,
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                ],
                workspace,
                None,
            )
            .await?;
        if !status.success() {
            return Ok(None);
        }
        let dirty = status
            .stdout_lossy()
            .lines()
            .any(|l| !l.trim().is_empty() && !l.ends_with(".berry-sandbox-workspace"));
        if !dirty {
            return Ok(None);
        }

        let head_res = self
            .run_git(&["-C", &ws_str, "rev-parse", "HEAD"], workspace, None)
            .await?;
        let parent_sha = if head_res.success() {
            head_res.stdout_lossy().trim().to_string()
        } else {
            String::new()
        };

        let tmpdir = tempfile::Builder::new()
            .prefix("berry-wip-idx-")
            .tempdir()
            .map_err(|err| AppError::internal(format!("Не удалось создать tmpdir WIP: {err}")))?;
        let tmp_index = tmpdir.path().join("index");
        let mut env = self.author_env();
        env.insert(
            "GIT_INDEX_FILE".to_string(),
            tmp_index.to_string_lossy().into_owned(),
        );

        if !parent_sha.is_empty() {
            let _ = self
                .run_git(
                    &["-C", &ws_str, "read-tree", &parent_sha],
                    workspace,
                    Some(&env),
                )
                .await;
        }
        let add = self
            .run_git(
                &[
                    "-C",
                    &ws_str,
                    "add",
                    "-A",
                    "--",
                    ".",
                    ":!.berry-sandbox-workspace",
                ],
                workspace,
                Some(&env),
            )
            .await?;
        if !add.success() {
            let fallback = self
                .run_git(&["-C", &ws_str, "add", "-A"], workspace, Some(&env))
                .await?;
            if !fallback.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось подготовить WIP-снимок рабочей копии",
                ));
            }
        }
        let tree_res = self
            .run_git(&["-C", &ws_str, "write-tree"], workspace, Some(&env))
            .await?;
        if !tree_res.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось записать дерево WIP-снимка",
            ));
        }
        let tree_sha = tree_res.stdout_lossy().trim().to_string();
        let msg = format!("berry wip snapshot {turn_id}");
        let mut commit_args = vec!["-C", &ws_str, "commit-tree", &tree_sha];
        if !parent_sha.is_empty() {
            commit_args.extend(["-p", &parent_sha]);
        }
        commit_args.extend(["-m", &msg]);
        let commit_res = self.run_git(&commit_args, workspace, Some(&env)).await?;
        if !commit_res.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось создать коммит WIP-снимка",
            ));
        }
        let commit_sha = commit_res.stdout_lossy().trim().to_string();
        let ref_name = wip_ref_name(turn_id);
        let mirror_str = mirror_path.to_string_lossy().into_owned();

        let guard = match project_id {
            Some(pid) => Some(self.acquire_mirror_lock(pid).await?),
            None => None,
        };
        let upd = self
            .run_git(
                &[
                    "--git-dir",
                    &mirror_str,
                    "update-ref",
                    &ref_name,
                    &commit_sha,
                ],
                mirror_path,
                None,
            )
            .await;
        if let Some(g) = guard {
            g.release().await;
        }
        let upd = upd?;
        if !upd.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось обновить ссылку WIP-снимка в зеркале",
            ));
        }
        tracing::info!(turn_id = %turn_id, wip_ref = %ref_name, "sandbox.wip_snapshot_saved");
        Ok(Some(ref_name))
    }

    /// Восстанавливает WIP-снимок `refs/berry/wip/<turn_id>` как незакоммиченные правки worktree.
    pub async fn restore_wip(
        &self,
        workspace: &Path,
        mirror_path: &Path,
        wip_ref: &str,
    ) -> Result<bool> {
        if !wip_ref.starts_with(WIP_REF_PREFIX) || !mirror_path.is_dir() {
            return Ok(false);
        }
        let mirror_str = mirror_path.to_string_lossy().into_owned();
        let verify = self
            .run_git(
                &["--git-dir", &mirror_str, "rev-parse", "--verify", wip_ref],
                mirror_path,
                None,
            )
            .await?;
        if !verify.success() {
            return Ok(false);
        }
        let wip_sha = verify.stdout_lossy().trim().to_string();
        let ws_str = workspace.to_string_lossy().into_owned();
        let read_res = self
            .run_git(
                &["-C", &ws_str, "read-tree", "--reset", "-u", &wip_sha],
                workspace,
                None,
            )
            .await?;
        if !read_res.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                "Не удалось восстановить дерево WIP-снимка",
            ));
        }
        let head = self
            .run_git(&["-C", &ws_str, "rev-parse", "HEAD"], workspace, None)
            .await?;
        if head.success() {
            let _ = self
                .run_git(
                    &["-C", &ws_str, "reset", "--mixed", "HEAD"],
                    workspace,
                    None,
                )
                .await;
        }
        tracing::info!(wip_ref, "sandbox.wip_snapshot_restored");
        Ok(true)
    }

    /// Удаляет detached-ссылку WIP-снимка `refs/berry/wip/<turn_id>` из зеркала.
    pub async fn delete_wip_ref(
        &self,
        mirror_path: &Path,
        wip_ref: &str,
        project_id: Option<Uuid>,
    ) -> Result<()> {
        if !wip_ref.starts_with(WIP_REF_PREFIX) || !mirror_path.is_dir() {
            return Ok(());
        }
        let mirror_str = mirror_path.to_string_lossy().into_owned();
        let guard = match project_id {
            Some(pid) => Some(self.acquire_mirror_lock(pid).await?),
            None => None,
        };
        let _ = self
            .run_git(
                &["--git-dir", &mirror_str, "update-ref", "-d", wip_ref],
                mirror_path,
                None,
            )
            .await;
        if let Some(g) = guard {
            g.release().await;
        }
        Ok(())
    }

    /// Сливает список веток/коммитов в `target_branch` через `git merge-tree --write-tree`
    /// без создания рабочей копии (для узла `merge` DAG-движка `berry-workflow`).
    pub async fn git_merge_tree(
        &self,
        project_id: Uuid,
        target_branch: &str,
        refs: &[String],
    ) -> Result<MergeTreeOutcome> {
        let checked_target = validate_branch_name(target_branch)?;
        if refs.len() < 2 {
            return Err(AppError::validation(
                "Для git_merge_tree требуется минимум 2 ветки или коммита",
            ));
        }
        let guard = self.acquire_mirror_lock(project_id).await?;
        let res = async {
            let mirror = self.mirror_path(project_id);
            if !mirror.is_dir() {
                return Err(AppError::validation_code(
                    "repository_not_configured",
                    "Bare-зеркало репозитория не найдено",
                ));
            }
            let mirror_str = mirror.to_string_lossy().into_owned();
            let author_env = self.author_env();

            let mut current_head = self.rev_parse(&mirror, &refs[0]).await?;
            for other_ref in &refs[1..] {
                let other_sha = self.rev_parse(&mirror, other_ref).await?;
                let mt = self
                    .run_git(
                        &[
                            "-C",
                            &mirror_str,
                            "merge-tree",
                            "--write-tree",
                            "--name-only",
                            &current_head,
                            &other_sha,
                        ],
                        &mirror,
                        None,
                    )
                    .await?;
                if !mt.success() {
                    let stdout_text = mt.stdout_lossy();
                    let stderr_text = mt.stderr_lossy();
                    let files = parse_merge_tree_conflicts(&stdout_text, &stderr_text);
                    return Ok(MergeTreeOutcome::Conflict {
                        conflicting_files: files,
                    });
                }
                let tree_oid = mt
                    .stdout_lossy()
                    .lines()
                    .next()
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if tree_oid.is_empty() {
                    return Ok(MergeTreeOutcome::Conflict {
                        conflicting_files: vec!["<empty_tree_oid>".to_string()],
                    });
                }
                let msg = format!("Merge {other_ref} into {checked_target}");
                let ct = self
                    .run_git(
                        &[
                            "-C",
                            &mirror_str,
                            "commit-tree",
                            &tree_oid,
                            "-p",
                            &current_head,
                            "-p",
                            &other_sha,
                            "-m",
                            &msg,
                        ],
                        &mirror,
                        Some(&author_env),
                    )
                    .await?;
                if !ct.success() {
                    return Ok(MergeTreeOutcome::Conflict {
                        conflicting_files: vec!["<commit_tree_failed>".to_string()],
                    });
                }
                current_head = ct.stdout_lossy().trim().to_string();
            }

            let target_ref = format!("refs/heads/{checked_target}");
            let upd = self
                .run_git(
                    &["-C", &mirror_str, "update-ref", &target_ref, &current_head],
                    &mirror,
                    None,
                )
                .await?;
            if !upd.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    "Не удалось обновить целевую ветку после merge-tree",
                ));
            }
            Ok(MergeTreeOutcome::Merged {
                merged_sha: current_head,
            })
        }
        .await;
        guard.release().await;
        res
    }
}

fn canonicalize_parent_plus_name(path: &Path) -> PathBuf {
    if let (Some(parent), Some(name)) = (path.parent(), path.file_name()) {
        fs::canonicalize(parent)
            .unwrap_or_else(|_| parent.to_path_buf())
            .join(name)
    } else {
        path.to_path_buf()
    }
}

fn validate_export_ref(git_ref: &str) -> Result<()> {
    if let Some(branch) = git_ref.strip_prefix("refs/heads/") {
        let _ = validate_branch_name(branch)?;
        return Ok(());
    }
    validate_wip_ref(git_ref)
}

fn validate_wip_ref(git_ref: &str) -> Result<()> {
    let Some(token) = git_ref.strip_prefix(WIP_REF_PREFIX) else {
        return Err(AppError::validation_code(
            "git_failed",
            "Недопустимое имя ссылки git для экспорта/импорта",
        ));
    };
    if token.is_empty() || !token.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return Err(AppError::validation_code(
            "git_failed",
            "Недопустимый идентификатор WIP-ссылки git",
        ));
    }
    Ok(())
}

fn parse_merge_tree_conflicts(stdout: &str, stderr: &str) -> Vec<String> {
    let lines: Vec<&str> = stdout
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    let mut files = Vec::new();
    for line in lines.iter().skip(1) {
        if line.starts_with("CONFLICT ") || line.starts_with("Auto-merging ") {
            continue;
        }
        let s = (*line).to_string();
        if !files.contains(&s) {
            files.push(s);
        }
    }
    if files.is_empty() {
        for line in stdout.lines().chain(stderr.lines()) {
            if line.contains("CONFLICT")
                && let Some((_, tail)) = line.rsplit_once(" in ")
            {
                let f = tail.trim().to_string();
                if !f.is_empty() && !files.contains(&f) {
                    files.push(f);
                }
            }
        }
    }
    if files.is_empty() {
        files.push("<unknown_conflict>".to_string());
    }
    files
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn protected_branch_guard_and_validation() {
        assert!(is_protected_branch("trunk", None));
        assert!(is_protected_branch("main", None));
        assert!(is_protected_branch("master", None));
        assert!(is_protected_branch("release/v1.0", None));
        assert!(is_protected_branch("develop", Some("develop")));
        assert!(is_protected_branch("", None));

        assert!(!is_protected_branch("berry/task-12345678", Some("main")));
        assert!(!is_protected_branch(
            "agent/abcd1234/ef567890",
            Some("trunk")
        ));
        assert!(is_agent_owned_branch("berry/task-12345678"));
        assert!(is_agent_owned_branch("agent/1/2"));
        assert!(!is_agent_owned_branch("feature/foo"));

        assert!(validate_branch_name("berry/task-1234abcd/dev").is_ok());
        assert!(validate_branch_name("-bad").is_err());
        assert!(validate_branch_name("a..b").is_err());
        assert!(validate_branch_name("a.lock").is_err());
        assert!(validate_branch_name("a@{0}").is_err());

        assert!(has_dangerous_git_url_syntax("--upload-pack=evil"));
        assert!(has_dangerous_git_url_syntax("ext::sh -c id"));
        assert!(!has_dangerous_git_url_syntax(
            "https://github.com/org/repo.git"
        ));
        assert!(has_embedded_credentials(
            "https://user:secret@github.com/org/repo.git"
        ));
        assert!(!has_embedded_credentials("https://github.com/org/repo.git"));
        assert!(is_local_url("/tmp/repo"));
        assert!(is_local_url("file:///tmp/repo"));
        assert!(!is_local_url("git@github.com:org/repo.git"));
        assert!(!is_local_url("https://github.com/org/repo.git"));
    }

    #[test]
    fn auth_env_uses_origin_scoped_extra_header_and_disables_redirects() {
        let policy_secret = "git-mirror-egress-policy-secret";
        let svc = HostGitService {
            sandbox_root: PathBuf::from("/tmp/sb"),
            author_name: "berry".into(),
            author_email: "berry@localhost".into(),
            allow_local_repos: false,
            allow_private_urls: false,
            is_production: false,
            egress_proxy_url: Some("http://proxy:3128".into()),
            egress_proxy_policy_secret: Some(policy_secret.into()),
            max_bundle_bytes: DEFAULT_GIT_MAX_BUNDLE_BYTES,
            pool: None,
            git_binary: "git".into(),
        };
        let cfg = HostRepositoryConfig {
            id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            provider: GIT_PROVIDER_GITHUB.into(),
            url: "https://github.com/acme/repo.git".into(),
            default_branch: "main".into(),
            token: Some("ghp_secret1234567890".into()),
            api_base_url: None,
            webhook_secret: None,
        };
        let env = svc.build_auth_env(&cfg);
        assert_eq!(
            env.get("GIT_TERMINAL_PROMPT").map(String::as_str),
            Some("0")
        );
        assert_eq!(env.get("GIT_CONFIG_COUNT").map(String::as_str), Some("3"));
        assert_eq!(
            env.get("GIT_CONFIG_KEY_0").map(String::as_str),
            Some("http.followRedirects")
        );
        assert_eq!(
            env.get("GIT_CONFIG_VALUE_0").map(String::as_str),
            Some("false")
        );
        assert_eq!(
            env.get("GIT_CONFIG_KEY_1").map(String::as_str),
            Some("http.https://github.com.extraHeader")
        );
        assert!(
            env.get("GIT_CONFIG_VALUE_1")
                .unwrap()
                .starts_with("Authorization: Basic ")
        );
        assert_eq!(
            env.get("GIT_CONFIG_KEY_2").map(String::as_str),
            Some("http.proxy")
        );
        let proxy_val = env.get("GIT_CONFIG_VALUE_2").unwrap();
        let parsed_proxy = Url::parse(proxy_val).unwrap();
        assert_eq!(parsed_proxy.host_str(), Some("proxy"));
        assert_eq!(parsed_proxy.port(), Some(3128));
        assert!(parsed_proxy.username().starts_with("berry-policy."));
        let pass = parsed_proxy.password().expect("signed HMAC password");
        assert_eq!(pass.len(), 64);
        let auth_hdr = format!(
            "Basic {}",
            B64_STANDARD.encode(format!("{}:{pass}", parsed_proxy.username()))
        );
        let parsed_domains = crate::egress_proxy::parse_proxy_authorization_policy(
            &[("Proxy-Authorization".to_string(), auth_hdr)],
            Some(policy_secret),
            true,
        )
        .unwrap();
        assert_eq!(parsed_domains, Some(vec!["github.com".to_string()]));
    }

    #[test]
    fn wip_tarball_roundtrip_and_cleanup() {
        let tmp = tempfile::tempdir().unwrap();
        let sb_root = tmp.path().join("sb");
        let ws1 = tmp.path().join("ws1");
        let ws2 = tmp.path().join("ws2");
        fs::create_dir_all(ws1.join("sub")).unwrap();
        fs::write(ws1.join("sub/file.txt"), "hello wip").unwrap();

        let turn_id = Uuid::new_v4();
        let wip_ref = snapshot_wip_tarball(&ws1, &sb_root, turn_id, WIP_MAX_TARBALL_BYTES)
            .unwrap()
            .expect("non-empty wip");
        assert!(wip_ref.starts_with(WIP_TARBALL_PREFIX));

        assert!(restore_wip_tarball(&ws2, &sb_root, &wip_ref).unwrap());
        assert_eq!(
            fs::read_to_string(ws2.join("sub/file.txt")).unwrap(),
            "hello wip"
        );

        delete_wip_tarball(&sb_root, &wip_ref);
        assert!(!wip_tarball_path(&sb_root, turn_id).exists());
    }

    #[test]
    fn restore_wip_tarball_rejects_zip_bomb_and_entry_cap_and_cleans_up() {
        let tmp = tempfile::tempdir().unwrap();
        let sb_root = tmp.path().join("sb");
        fs::create_dir_all(sb_root.join("wip")).unwrap();

        // 1. Крошечный высокосжимаемый gzip-архив с файлом 256 КиБ нулей (< 1 КиБ на диске).
        let bomb_turn = Uuid::new_v4();
        let bomb_path = wip_tarball_path(&sb_root, bomb_turn);
        {
            let file = File::create(&bomb_path).unwrap();
            let encoder = GzEncoder::new(file, Compression::best());
            let mut builder = tar::Builder::new(encoder);
            let zeros = vec![0u8; 256 * 1024];
            let mut header = tar::Header::new_gnu();
            header.set_size(zeros.len() as u64);
            header.set_mode(0o644);
            header.set_cksum();
            builder
                .append_data(&mut header, "nested/bomb.bin", zeros.as_slice())
                .unwrap();
            builder.into_inner().unwrap().finish().unwrap();
        }
        assert!(
            fs::metadata(&bomb_path).unwrap().len() < 4096,
            "compressed bomb must be tiny"
        );

        let ws_bomb = tmp.path().join("ws_bomb");
        let bomb_ref = format!("{WIP_TARBALL_PREFIX}{}", bomb_turn.simple());
        let err = restore_wip_tarball_with_limits(&ws_bomb, &sb_root, &bomb_ref, 16 * 1024, 100)
            .expect_err("zip-bomb expansion must be rejected");
        assert_eq!(err.code, "git_failed");
        assert!(!ws_bomb.join("nested/bomb.bin").exists());

        // 2. Суммарное превышение лимита на втором файле откатывает уже распакованный первый файл.
        let multi_turn = Uuid::new_v4();
        let multi_path = wip_tarball_path(&sb_root, multi_turn);
        {
            let file = File::create(&multi_path).unwrap();
            let encoder = GzEncoder::new(file, Compression::best());
            let mut builder = tar::Builder::new(encoder);
            for name in ["dir/first.bin", "dir/second.bin"] {
                let data = vec![b'A'; 10 * 1024];
                let mut header = tar::Header::new_gnu();
                header.set_size(data.len() as u64);
                header.set_mode(0o644);
                header.set_cksum();
                builder
                    .append_data(&mut header, name, data.as_slice())
                    .unwrap();
            }
            builder.into_inner().unwrap().finish().unwrap();
        }
        let ws_multi = tmp.path().join("ws_multi");
        let multi_ref = format!("{WIP_TARBALL_PREFIX}{}", multi_turn.simple());
        let err2 = restore_wip_tarball_with_limits(&ws_multi, &sb_root, &multi_ref, 15 * 1024, 100)
            .expect_err("cumulative byte cap must be enforced");
        assert_eq!(err2.code, "git_failed");
        assert!(!ws_multi.join("dir/first.bin").exists());
        assert!(!ws_multi.join("dir/second.bin").exists());
        assert!(!ws_multi.join("dir").exists());

        // 3. Превышение лимита числа записей отклоняется и убирает частично распакованные файлы.
        let entries_turn = Uuid::new_v4();
        let entries_path = wip_tarball_path(&sb_root, entries_turn);
        {
            let file = File::create(&entries_path).unwrap();
            let encoder = GzEncoder::new(file, Compression::fast());
            let mut builder = tar::Builder::new(encoder);
            for idx in 0..12 {
                let payload = b"ok";
                let mut header = tar::Header::new_gnu();
                header.set_size(payload.len() as u64);
                header.set_mode(0o644);
                header.set_cksum();
                builder
                    .append_data(&mut header, format!("f_{idx}.txt"), &payload[..])
                    .unwrap();
            }
            builder.into_inner().unwrap().finish().unwrap();
        }
        let ws_entries = tmp.path().join("ws_entries");
        let entries_ref = format!("{WIP_TARBALL_PREFIX}{}", entries_turn.simple());
        let err3 = restore_wip_tarball_with_limits(
            &ws_entries,
            &sb_root,
            &entries_ref,
            WIP_MAX_UNCOMPRESSED_BYTES,
            5,
        )
        .expect_err("entry count cap must be enforced");
        assert_eq!(err3.code, "git_failed");
        assert!(!ws_entries.join("f_0.txt").exists());
        assert!(!ws_entries.join("f_4.txt").exists());
    }

    #[cfg(unix)]
    #[test]
    fn verify_git_file_unlinks_symlink_and_never_overwrites_target() {
        use std::os::unix::fs::symlink;

        let tmp = tempfile::tempdir().unwrap();
        let mirror = tmp.path().join("repos").join("proj.git");
        let workdir = tmp.path().join("ws");
        let admin = mirror.join("worktrees").join("ws");
        let sentinel = tmp.path().join("host-secret.txt");

        fs::create_dir_all(&admin).unwrap();
        fs::create_dir_all(&workdir).unwrap();
        fs::write(&sentinel, "DO_NOT_OVERWRITE_HOST_FILE").unwrap();

        let git_file = workdir.join(".git");
        fs::write(admin.join("gitdir"), format!("{}\n", git_file.display())).unwrap();
        symlink(&sentinel, &git_file).unwrap();

        let svc = HostGitService::new(tmp.path().to_path_buf(), false, None);
        svc.verify_git_file(&workdir, &mirror).unwrap();

        // Целевой хостовый файл остался абсолютно нетронутым.
        assert_eq!(
            fs::read_to_string(&sentinel).unwrap(),
            "DO_NOT_OVERWRITE_HOST_FILE"
        );
        // .git больше не симлинк и указывает на корректный admin_dir.
        let meta = fs::symlink_metadata(&git_file).unwrap();
        assert!(!meta.file_type().is_symlink());
        assert!(meta.is_file());
        let expected_admin = fs::canonicalize(&admin).unwrap();
        assert_eq!(
            fs::read_to_string(&git_file).unwrap().trim(),
            format!("gitdir: {}", expected_admin.display())
        );
    }

    #[test]
    fn validate_remote_blocks_git_ssh_scp_and_ext_schemes() {
        let svc = HostGitService::new(PathBuf::from("/tmp/sb"), false, None);
        let base_cfg = |url: &str| HostRepositoryConfig {
            id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            provider: GIT_PROVIDER_GITHUB.into(),
            url: url.into(),
            default_branch: "main".into(),
            token: None,
            api_base_url: None,
            webhook_secret: None,
        };
        assert!(
            svc.validate_remote(&base_cfg("git://127.0.0.1/a/b"))
                .is_err()
        );
        assert!(
            svc.validate_remote(&base_cfg("ssh://169.254.169.254/a/b"))
                .is_err()
        );
        assert!(
            svc.validate_remote(&base_cfg("git@169.254.169.254:org/repo"))
                .is_err()
        );
        assert!(svc.validate_remote(&base_cfg("ext::sh -c id")).is_err());
        assert!(
            svc.validate_remote(&base_cfg("https://github.com/acme/repo.git"))
                .is_ok()
        );
    }

    #[test]
    fn git_hardening_args_disable_dangerous_protocols() {
        let strict = build_git_hardening_args(false);
        assert!(strict.contains(&"protocol.ext.allow=never"));
        assert!(strict.contains(&"protocol.git.allow=never"));
        assert!(strict.contains(&"protocol.ssh.allow=never"));
        assert!(strict.contains(&"protocol.file.allow=never"));

        let with_file = build_git_hardening_args(true);
        assert!(with_file.contains(&"protocol.ext.allow=never"));
        assert!(with_file.contains(&"protocol.git.allow=never"));
        assert!(with_file.contains(&"protocol.ssh.allow=never"));
        assert!(!with_file.contains(&"protocol.file.allow=never"));
    }

    #[tokio::test]
    async fn mirror_lock_guard_drop_releases_mutex_without_explicit_release() {
        let svc = HostGitService::new(PathBuf::from("/tmp/sb"), false, None);
        let project_id = Uuid::new_v4();
        {
            let _guard = svc.acquire_mirror_lock(project_id).await.unwrap();
        }
        let guard2 =
            tokio::time::timeout(Duration::from_secs(1), svc.acquire_mirror_lock(project_id))
                .await
                .expect("lock must be released on Drop")
                .unwrap();
        guard2.release().await;
    }
}
