//! Встроенные базовые обработчики 20 тулзов `berry-tools` (`CoreToolProvider`):
//! - кодирование (8): `read_file`, `edit_file`, `apply_patch`, `write_file`, `delete_file`,
//!   `move_file`, `glob_files`, `grep_search`;
//! - файловая система (4): `fs_read`, `fs_list`, `fs_search`, `fs_write`;
//! - shell (1): `shell_exec`;
//! - git (6): `git_status`, `git_diff`, `git_log`, `git_commit`, `git_push`, `git_open_pr`;
//! - саб-агент (1): `subagent_spawn`.

#[cfg(test)]
use std::collections::HashSet;
#[cfg(test)]
use std::fs;
#[cfg(test)]
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, LazyLock};

use async_trait::async_trait;
use berry_agent::ToolSpec;
use berry_core::{AppError, Result};
use regex::Regex;
use serde_json::Value;
#[cfg(test)]
use uuid::Uuid;

use crate::catalog::{
    SUBAGENT_TOOL_NAME, apply_patch_spec, core_builtin_specs, delete_file_spec, edit_file_spec,
    fs_list_spec, fs_read_spec, fs_search_spec, fs_write_spec, git_commit_spec, git_diff_spec,
    git_log_spec, git_open_pr_spec, git_push_spec, git_status_spec, glob_files_spec,
    grep_search_spec, move_file_spec, read_file_spec, shell_exec_spec, subagent_spawn_spec,
    write_file_spec,
};
use crate::contracts::{
    ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolHandler, ToolProvider,
    ToolRegistryBuilder,
};
use crate::git::DEFAULT_LOG_LIMIT;
use crate::sandbox::agent_client::{
    AGENT_DEFAULT_WORKSPACE_ROOT, DEFAULT_SHELL_MAX_OUTPUT_BYTES, DEFAULT_SHELL_TIMEOUT_SECS,
    MAX_SHELL_TIMEOUT_SECS, MIN_SHELL_TIMEOUT_SECS, SandboxAgentClient,
    validate_workspace_relative_path,
};
use crate::sandbox::daemon::ContainerExecResult;

const DEFAULT_READ_OFFSET: usize = 1;
const DEFAULT_READ_LIMIT: usize = 200;
const MAX_READ_LIMIT: usize = 2000;
const MAX_READ_OUTPUT_BYTES: usize = 100 * 1024;
#[cfg(test)]
const MAX_LOCAL_FILE_BYTES: usize = 10 * 1024 * 1024;
#[cfg(test)]
const MAX_WRITE_BYTES: usize = 2 * 1024 * 1024;
const DEFAULT_GLOB_MAX: usize = 200;
const DEFAULT_GREP_MAX: usize = 100;
#[cfg(test)]
const GIT_DIR: &str = ".git";

static REDOS_NESTED_QUANTIFIER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\([^)]*[+*][^)]*\)[+*?{]").expect("ReDoS heuristic regex"));

// --- Общие вспомогательные функции для файловых и кодировочных тулзов ---

async fn resolve_agent_client(ctx: &ToolExecContext) -> Result<SandboxAgentClient> {
    let sandbox = ctx.services.sandbox.as_ref().ok_or_else(|| {
        AppError::service_unavailable(
            "sandbox_unavailable",
            "Песочница недоступна: файловые тулзы без контейнерного агента запрещены",
        )
    })?;
    sandbox.agent_client(ctx).await
}

fn error_result(err: AppError) -> ToolExecResult {
    ToolExecResult::error(err.code, err.message)
}

#[cfg(test)]
fn safe_local_path(root: &Path, raw: &str, allow_root: bool) -> Result<(String, PathBuf)> {
    let rel = validate_workspace_relative_path(raw, AGENT_DEFAULT_WORKSPACE_ROOT, allow_root)?;
    let root_real = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let candidate = if rel == "." {
        root_real.clone()
    } else {
        root_real.join(&rel)
    };

    // Проверяем все существующие предки на symlink-побег за пределы root.
    let mut probe = candidate.as_path();
    while !probe.exists() {
        match probe.parent() {
            Some(p) => probe = p,
            None => break,
        }
    }
    if probe.exists() {
        let probe_real = fs::canonicalize(probe).map_err(|_| {
            AppError::validation_code(
                "path_outside_workspace",
                "Путь выходит за пределы рабочей копии",
            )
        })?;
        if !probe_real.starts_with(&root_real) {
            return Err(AppError::validation_code(
                "path_outside_workspace",
                "Путь выходит за пределы рабочей копии",
            ));
        }
    }
    for comp in candidate.components() {
        if let Component::Normal(seg) = comp
            && seg.to_string_lossy().eq_ignore_ascii_case(GIT_DIR)
        {
            return Err(AppError::validation_code(
                "path_outside_workspace",
                "Доступ к .git запрещён",
            ));
        }
    }
    Ok((rel, candidate))
}

#[cfg(test)]
fn read_local_text(path: &Path) -> Result<String> {
    let meta = fs::symlink_metadata(path).map_err(|_| {
        AppError::not_found(format!(
            "Файл не найден: {}",
            path.file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default()
        ))
    })?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return Err(AppError::validation_code(
            "not_a_regular_file",
            "Путь не является обычным файлом",
        ));
    }
    if meta.len() as usize > MAX_LOCAL_FILE_BYTES {
        return Err(AppError::validation_code(
            "file_too_large",
            format!("Файл превышает допустимый размер ({MAX_LOCAL_FILE_BYTES} байт)"),
        ));
    }
    let data = fs::read(path).map_err(|err| AppError::internal(format!("Ошибка чтения: {err}")))?;
    if data.contains(&0) {
        return Err(AppError::validation_code(
            "not_a_regular_file",
            "Бинарный файл не поддерживается текстовыми тулзами",
        ));
    }
    Ok(String::from_utf8_lossy(&data).into_owned())
}

#[cfg(test)]
fn write_local_atomic(path: &Path, content: &str) -> Result<usize> {
    let bytes = content.as_bytes();
    if bytes.len() > MAX_WRITE_BYTES {
        return Err(AppError::validation_code(
            "file_too_large",
            format!("Запись превышает предел размера ({MAX_WRITE_BYTES} байт)"),
        ));
    }
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|err| AppError::internal(format!("Не удалось создать каталог: {err}")))?;
    }
    let tmp_name = format!(
        ".{}.berry-tmp.{}",
        path.file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| "file".to_string()),
        Uuid::new_v4().simple()
    );
    let tmp_path = path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join(tmp_name);
    fs::write(&tmp_path, bytes)
        .map_err(|err| AppError::internal(format!("Не удалось записать файл: {err}")))?;
    fs::rename(&tmp_path, path)
        .map_err(|err| AppError::internal(format!("Не удалось заменить файл: {err}")))?;
    Ok(bytes.len())
}

fn format_read_output(
    path: &str,
    content: &str,
    total_lines: usize,
    start_line: usize,
    end_line: usize,
    truncated: bool,
) -> ToolExecResult {
    let has_more = truncated || (total_lines > 0 && end_line < total_lines);
    let header = format!("Файл: {path} (строки {start_line}..{end_line} из {total_lines})");
    let mut body = if content.is_empty() {
        header
    } else {
        format!("{header}\n{content}")
    };
    if has_more {
        let next_offset = if end_line >= start_line {
            end_line + 1
        } else {
            start_line + 1
        };
        body.push_str(&format!(
            "\n[... truncated: показаны строки {start_line}..{end_line} из {total_lines}; \
             вызовите read_file(path=\"{path}\", offset_line={next_offset}) для продолжения ...]"
        ));
    }
    ToolExecResult::ok(body).with_truncation(has_more, None)
}

fn str_arg<'a>(args: &'a Value, key: &str) -> &'a str {
    args.get(key).and_then(Value::as_str).unwrap_or("")
}

fn opt_str_arg<'a>(args: &'a Value, key: &str) -> Option<&'a str> {
    args.get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn usize_arg(args: &Value, key: &str, default: usize) -> usize {
    args.get(key)
        .and_then(Value::as_u64)
        .map(|v| v as usize)
        .unwrap_or(default)
}

fn bool_arg(args: &Value, key: &str, default: bool) -> bool {
    args.get(key).and_then(Value::as_bool).unwrap_or(default)
}

// --- 1..8: Инструментарий кодирования ---

/// Тулз `read_file`: постраничное чтение текстового файла с номерами строк.
pub struct ReadFileTool;

#[async_trait]
impl ToolHandler for ReadFileTool {
    fn spec(&self) -> ToolSpec {
        read_file_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let raw_path = str_arg(&args, "path").trim();
        let offset = usize_arg(&args, "offset_line", DEFAULT_READ_OFFSET).max(1);
        let limit = usize_arg(&args, "limit_lines", DEFAULT_READ_LIMIT).clamp(1, MAX_READ_LIMIT);

        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent
            .read_file(
                raw_path,
                Some(offset),
                Some(limit),
                Some(MAX_READ_OUTPUT_BYTES),
            )
            .await
        {
            Ok(r) => Ok(format_read_output(
                &r.path,
                &r.content,
                r.total_lines,
                r.start_line,
                r.end_line,
                r.truncated,
            )),
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `edit_file`: точечная замена `old_text` на `new_text`.
pub struct EditFileTool;

#[async_trait]
impl ToolHandler for EditFileTool {
    fn spec(&self) -> ToolSpec {
        edit_file_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let raw_path = str_arg(&args, "path").trim();
        let old_text = str_arg(&args, "old_text");
        let new_text = str_arg(&args, "new_text");
        let replace_all = bool_arg(&args, "replace_all", false);
        if old_text.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "old_text не может быть пустым",
            ));
        }

        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent
            .edit_file(raw_path, old_text, new_text, replace_all)
            .await
        {
            Ok(r) => Ok(ToolExecResult::ok(format!(
                "Файл изменён: {} (замен: {}, записано {} байт)",
                r.path, r.replacements, r.bytes_written
            ))),
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `apply_patch`: применение unified diff патча.
pub struct ApplyPatchTool;

#[async_trait]
impl ToolHandler for ApplyPatchTool {
    fn spec(&self) -> ToolSpec {
        apply_patch_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let patch = str_arg(&args, "patch");
        if patch.trim().is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Патч не может быть пустым",
            ));
        }

        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent.apply_patch(patch).await {
            Ok(r) => {
                let count = r.files.len();
                Ok(ToolExecResult::ok(format!(
                    "Патч применён к {count} файлу(ам): {}",
                    r.files.join(", ")
                )))
            }
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `write_file`: атомарное создание или перезапись файла.
pub struct WriteFileTool;

#[async_trait]
impl ToolHandler for WriteFileTool {
    fn spec(&self) -> ToolSpec {
        write_file_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let raw_path = str_arg(&args, "path").trim();
        let content = str_arg(&args, "content");
        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent.write_file(raw_path, content).await {
            Ok(r) => Ok(ToolExecResult::ok(format!(
                "Файл записан: {} ({} байт)",
                r.path, r.bytes_written
            ))),
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `delete_file`: удаление файла в рабочей копии.
pub struct DeleteFileTool;

#[async_trait]
impl ToolHandler for DeleteFileTool {
    fn spec(&self) -> ToolSpec {
        delete_file_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let raw_path = str_arg(&args, "path").trim();
        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent.delete_file(raw_path).await {
            Ok(r) => Ok(ToolExecResult::ok(format!("Файл удалён: {}", r.path))),
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `move_file`: перемещение / переименование файла.
pub struct MoveFileTool;

#[async_trait]
impl ToolHandler for MoveFileTool {
    fn spec(&self) -> ToolSpec {
        move_file_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let src_raw = str_arg(&args, "src").trim();
        let dst_raw = str_arg(&args, "dst").trim();
        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent.move_file(src_raw, dst_raw).await {
            Ok(r) => Ok(ToolExecResult::ok(format!(
                "Файл перемещён: {} -> {}",
                r.src, r.dst
            ))),
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `glob_files`: поиск файлов по glob-шаблону.
pub struct GlobFilesTool;

#[async_trait]
impl ToolHandler for GlobFilesTool {
    fn spec(&self) -> ToolSpec {
        glob_files_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let pattern = str_arg(&args, "pattern").trim();
        let path = opt_str_arg(&args, "path");
        let max_results = usize_arg(&args, "max_results", DEFAULT_GLOB_MAX).clamp(1, 2000);

        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent.glob_files(pattern, path, Some(max_results)).await {
            Ok(r) => {
                if r.files.is_empty() {
                    return Ok(ToolExecResult::ok("Совпадений не найдено"));
                }
                let mut text = r.files.join("\n");
                if r.truncated {
                    text.push_str(&format!(
                        "\n[... truncated: показано {} из {} файлов ...]",
                        r.files.len(),
                        r.total_matched
                    ));
                }
                Ok(ToolExecResult::ok(text).with_truncation(r.truncated, None))
            }
            Err(err) => Ok(error_result(err)),
        }
    }
}

/// Тулз `grep_search`: поиск по регулярному выражению с защитой от ReDoS.
pub struct GrepSearchTool;

#[async_trait]
impl ToolHandler for GrepSearchTool {
    fn spec(&self) -> ToolSpec {
        grep_search_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let pattern = str_arg(&args, "pattern");
        if pattern.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Шаблон поиска pattern не может быть пустым",
            ));
        }
        if REDOS_NESTED_QUANTIFIER_RE.is_match(pattern) {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Регулярное выражение отклонено из-за риска катастрофического backtracking (ReDoS)",
            ));
        }
        let path = opt_str_arg(&args, "path");
        let glob = opt_str_arg(&args, "glob");
        let case_insensitive = bool_arg(&args, "case_insensitive", false);
        let max_results = usize_arg(&args, "max_results", DEFAULT_GREP_MAX).clamp(1, 1000);

        let agent = match resolve_agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent
            .grep_search(pattern, path, glob, case_insensitive, Some(max_results))
            .await
        {
            Ok(r) => {
                if r.matches.is_empty() {
                    return Ok(ToolExecResult::ok("Совпадений не найдено"));
                }
                let mut lines: Vec<String> = r
                    .matches
                    .iter()
                    .map(|m| format!("{}:{}: {}", m.path, m.line, m.text))
                    .collect();
                if r.truncated {
                    lines.push(format!(
                        "[... truncated: показано {} из {} совпадений ...]",
                        r.matches.len(),
                        r.total_matches
                    ));
                }
                Ok(ToolExecResult::ok(lines.join("\n")).with_truncation(r.truncated, None))
            }
            Err(err) => Ok(error_result(err)),
        }
    }
}

// --- 9..12: Совместимые алиасы файловой системы (`fs_*`) ---

/// Тулз `fs_read` (совместимый алиас `read_file`).
pub struct FsReadTool;

#[async_trait]
impl ToolHandler for FsReadTool {
    fn spec(&self) -> ToolSpec {
        fs_read_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let mut mapped = serde_json::Map::new();
        mapped.insert(
            "path".to_string(),
            Value::String(str_arg(&args, "path").to_string()),
        );
        if let Some(o) = args.get("offset_line") {
            mapped.insert("offset_line".to_string(), o.clone());
        }
        if let Some(l) = args.get("limit_lines") {
            mapped.insert("limit_lines".to_string(), l.clone());
        }
        ReadFileTool.execute(ctx, Value::Object(mapped)).await
    }
}

/// Тулз `fs_list`: список файлов и каталогов в рабочей копии.
pub struct FsListTool;

#[async_trait]
impl ToolHandler for FsListTool {
    fn spec(&self) -> ToolSpec {
        fs_list_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let path = opt_str_arg(&args, "path").unwrap_or(".");
        let recursive = bool_arg(&args, "recursive", false);
        let pattern = if recursive { "**/*" } else { "*" };
        GlobFilesTool
            .execute(
                ctx,
                serde_json::json!({
                    "pattern": pattern,
                    "path": path,
                    "max_results": DEFAULT_GLOB_MAX,
                }),
            )
            .await
    }
}

/// Тулз `fs_search`: поиск подстроки/regex в рабочей копии.
pub struct FsSearchTool;

#[async_trait]
impl ToolHandler for FsSearchTool {
    fn spec(&self) -> ToolSpec {
        fs_search_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let query = str_arg(&args, "query");
        let escaped = regex::escape(query);
        let mut mapped = serde_json::Map::new();
        mapped.insert("pattern".to_string(), Value::String(escaped));
        if let Some(p) = opt_str_arg(&args, "path") {
            mapped.insert("path".to_string(), Value::String(p.to_string()));
        }
        GrepSearchTool.execute(ctx, Value::Object(mapped)).await
    }
}

/// Тулз `fs_write` (совместимый алиас `write_file`).
pub struct FsWriteTool;

#[async_trait]
impl ToolHandler for FsWriteTool {
    fn spec(&self) -> ToolSpec {
        fs_write_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        WriteFileTool.execute(ctx, args).await
    }
}

// --- 13: Исполнение shell-команд в песочнице ---

/// Форматирует вывод команды с раздельными `[stdout]` / `[stderr]` и кодом выхода.
pub fn format_shell_output(res: &ContainerExecResult) -> String {
    let mut sections = Vec::new();
    let stdout = res.stdout.trim_matches('\n');
    let stderr = res.stderr.trim_matches('\n');
    if !stdout.is_empty() && !stderr.is_empty() {
        sections.push(format!("[stdout]\n{stdout}"));
        sections.push(format!("[stderr]\n{stderr}"));
    } else if !stdout.is_empty() {
        sections.push(stdout.to_string());
    } else if !stderr.is_empty() {
        sections.push(format!("[stderr]\n{stderr}"));
    }
    let output = sections.join("\n").trim().to_string();
    if res.exit_code != 0 {
        let header = format!("Код выхода: {}", res.exit_code);
        if output.is_empty() {
            header
        } else {
            format!("{header}\n{output}")
        }
    } else {
        output
    }
}

/// Тулз `shell_exec`: исполнение команды в контейнере песочницы с потоковым выводом.
pub struct ShellExecTool;

#[async_trait]
impl ToolHandler for ShellExecTool {
    fn spec(&self) -> ToolSpec {
        shell_exec_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(sandbox) = ctx.services.sandbox.as_ref() else {
            return Ok(ToolExecResult::error(
                "sandbox_unavailable",
                "Песочница недоступна в этом ходе",
            ));
        };
        let command = str_arg(&args, "command").trim();
        if command.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Команда не указана",
            ));
        }
        let cwd = match opt_str_arg(&args, "cwd") {
            Some(raw) => {
                match validate_workspace_relative_path(raw, AGENT_DEFAULT_WORKSPACE_ROOT, true) {
                    Ok(c) => Some(c),
                    Err(err) => return Ok(error_result(err)),
                }
            }
            None => None,
        };
        let timeout_secs = match args.get("timeout_seconds").and_then(Value::as_u64) {
            Some(t) if (MIN_SHELL_TIMEOUT_SECS..=MAX_SHELL_TIMEOUT_SECS).contains(&t) => t,
            Some(_) => {
                return Ok(ToolExecResult::error(
                    "invalid_arguments",
                    format!(
                        "timeout_seconds должен быть в диапазоне {MIN_SHELL_TIMEOUT_SECS}..{MAX_SHELL_TIMEOUT_SECS}"
                    ),
                ));
            }
            None => DEFAULT_SHELL_TIMEOUT_SECS,
        };

        let agent = match sandbox.agent_client(ctx).await {
            Ok(a) => a,
            Err(err) => return Ok(error_result(err)),
        };
        match agent
            .shell_exec(
                command,
                cwd.as_deref(),
                timeout_secs,
                DEFAULT_SHELL_MAX_OUTPUT_BYTES,
                ctx.emit_output_chunk.clone(),
                ctx.cancel.clone(),
            )
            .await
        {
            Ok(r) => {
                let base = format_shell_output(&ContainerExecResult {
                    exit_code: r.exit_code,
                    stdout: r.stdout,
                    stderr: r.stderr,
                    duration_ms: r.duration_ms,
                    truncated: r.truncated,
                });
                let mut notes = Vec::new();
                if r.timed_out {
                    notes.push("[timed out]".to_string());
                }
                if r.truncated && !base.contains("[... omitted") {
                    notes.push(format!(
                        "[... truncated: omitted {} bytes ...]",
                        r.omitted_bytes
                    ));
                }
                let output = if notes.is_empty() {
                    base
                } else if base.is_empty() {
                    notes.join("\n")
                } else {
                    format!("{base}\n{}", notes.join("\n"))
                };
                let full_len = output.len().saturating_add(r.omitted_bytes);
                let res = if r.exit_code != 0 {
                    ToolExecResult::error("sandbox_exec_failed", output)
                } else {
                    ToolExecResult::ok(output)
                };
                Ok(res
                    .with_truncation(r.truncated, Some(full_len))
                    .with_preserve_tail(true))
            }
            Err(err) => Ok(error_result(err)),
        }
    }
}

// --- 14..19: Git-тулзы (`git_*`) ---

fn git_unconfigured_result() -> ToolExecResult {
    ToolExecResult::error(
        "repository_not_configured",
        "Репозиторий проекта не настроен",
    )
}

/// Тулз `git_status`.
pub struct GitStatusTool;

#[async_trait]
impl ToolHandler for GitStatusTool {
    fn spec(&self) -> ToolSpec {
        git_status_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, _args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        Ok(svc.status(ctx).await.unwrap_or_else(error_result))
    }
}

/// Тулз `git_diff`.
pub struct GitDiffTool;

#[async_trait]
impl ToolHandler for GitDiffTool {
    fn spec(&self) -> ToolSpec {
        git_diff_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        let path = opt_str_arg(&args, "path");
        let cached = bool_arg(&args, "cached", false);
        Ok(svc
            .diff(ctx, path, cached)
            .await
            .unwrap_or_else(error_result))
    }
}

/// Тулз `git_log`.
pub struct GitLogTool;

#[async_trait]
impl ToolHandler for GitLogTool {
    fn spec(&self) -> ToolSpec {
        git_log_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        let limit = usize_arg(&args, "limit", DEFAULT_LOG_LIMIT);
        Ok(svc.log(ctx, limit).await.unwrap_or_else(error_result))
    }
}

/// Тулз `git_commit`.
pub struct GitCommitTool;

#[async_trait]
impl ToolHandler for GitCommitTool {
    fn spec(&self) -> ToolSpec {
        git_commit_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        let message = str_arg(&args, "message").trim();
        if message.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Текст коммита не указан",
            ));
        }
        let paths: Option<Vec<String>> = args
            .get("paths")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(ToString::to_string))
                    .collect::<Vec<_>>()
            })
            .filter(|v| !v.is_empty());
        Ok(svc
            .commit(ctx, message, paths.as_deref())
            .await
            .unwrap_or_else(error_result))
    }
}

/// Тулз `git_push`.
pub struct GitPushTool;

#[async_trait]
impl ToolHandler for GitPushTool {
    fn spec(&self) -> ToolSpec {
        git_push_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        let branch = opt_str_arg(&args, "branch");
        Ok(svc.push(ctx, branch).await.unwrap_or_else(error_result))
    }
}

/// Тулз `git_open_pr`.
pub struct GitOpenPrTool;

#[async_trait]
impl ToolHandler for GitOpenPrTool {
    fn spec(&self) -> ToolSpec {
        git_open_pr_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        let Some(svc) = ctx.services.git.as_deref() else {
            return Ok(git_unconfigured_result());
        };
        let title = str_arg(&args, "title").trim();
        if title.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Заголовок pull request не указан",
            ));
        }
        let body = str_arg(&args, "body");
        let base = opt_str_arg(&args, "base");
        let draft = bool_arg(&args, "draft", false);
        Ok(svc
            .open_pr(ctx, title, body, base, draft)
            .await
            .unwrap_or_else(error_result))
    }
}

// --- 20: Порождение саб-агента ---

/// Тулз `subagent_spawn`: запуск изолированного дочернего саб-агента.
pub struct SubagentSpawnTool;

#[async_trait]
impl ToolHandler for SubagentSpawnTool {
    fn spec(&self) -> ToolSpec {
        subagent_spawn_spec()
    }

    async fn execute(&self, ctx: &ToolExecContext, args: Value) -> Result<ToolExecResult> {
        if ctx.is_subagent {
            return Ok(ToolExecResult::error(
                "subagent_nested_forbidden",
                "Вложенное порождение саб-агентов запрещено",
            ));
        }
        let Some(spawner) = ctx.services.subagent.as_ref() else {
            return Ok(ToolExecResult::error(
                "subagent_unavailable",
                "Порождение саб-агента недоступно в этом ходе",
            ));
        };
        let task = str_arg(&args, "task").trim().to_string();
        if task.is_empty() {
            return Ok(ToolExecResult::error(
                "invalid_arguments",
                "Задание task для саб-агента не указано",
            ));
        }
        let allowed_tools = args
            .get("allowed_tools")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(ToString::to_string))
                    .collect::<Vec<_>>()
            });
        spawner.spawn(ctx, task, allowed_tools).await
    }
}

// --- Локальный helper для unit-тестов unified diff (`apply_patch`) ---

#[cfg(test)]
fn apply_unified_patch_local(root: &Path, patch: &str) -> Result<Vec<String>> {
    let lines: Vec<&str> = patch.lines().collect();
    let mut idx = 0usize;
    let mut touched = Vec::new();
    let mut seen = HashSet::new();

    while idx < lines.len() {
        if !lines[idx].starts_with("--- ") {
            idx += 1;
            continue;
        }
        if idx + 1 >= lines.len() || !lines[idx + 1].starts_with("+++ ") {
            return Err(AppError::validation_code(
                "patch_failed",
                "Некорректный заголовок unified diff (ожидалась строка +++)",
            ));
        }
        let old_hdr = strip_diff_prefix(lines[idx].trim_start_matches("--- "));
        let new_hdr = strip_diff_prefix(lines[idx + 1].trim_start_matches("+++ "));
        idx += 2;

        let is_new = old_hdr == "/dev/null";
        let is_delete = new_hdr == "/dev/null";
        let target_raw = if is_delete { old_hdr } else { new_hdr };
        let (rel, abs) = safe_local_path(root, target_raw, false)?;

        let mut file_lines: Vec<String> = if is_new {
            Vec::new()
        } else {
            read_local_text(&abs)?
                .lines()
                .map(ToString::to_string)
                .collect()
        };

        let mut offset_delta: isize = 0;
        while idx < lines.len() && lines[idx].starts_with("@@ ") {
            let (old_start, _old_len) = parse_hunk_header(lines[idx])?;
            idx += 1;
            let mut hunk_old = Vec::new();
            let mut hunk_new = Vec::new();
            while idx < lines.len()
                && !lines[idx].starts_with("@@ ")
                && !lines[idx].starts_with("--- ")
                && !lines[idx].starts_with("diff --git ")
            {
                let line = lines[idx];
                if line.starts_with("\\ No newline") {
                    idx += 1;
                    continue;
                }
                if let Some(rest) = line.strip_prefix(' ') {
                    hunk_old.push(rest.to_string());
                    hunk_new.push(rest.to_string());
                } else if let Some(rest) = line.strip_prefix('-') {
                    hunk_old.push(rest.to_string());
                } else if let Some(rest) = line.strip_prefix('+') {
                    hunk_new.push(rest.to_string());
                } else {
                    break;
                }
                idx += 1;
            }

            let pos = ((old_start.saturating_sub(1)) as isize + offset_delta).max(0) as usize;
            if pos + hunk_old.len() > file_lines.len()
                || file_lines[pos..pos + hunk_old.len()] != hunk_old[..]
            {
                return Err(AppError::validation_code(
                    "patch_failed",
                    format!("Контекст hunk не совпал для файла {rel}"),
                ));
            }
            let diff = hunk_new.len() as isize - hunk_old.len() as isize;
            file_lines.splice(pos..pos + hunk_old.len(), hunk_new);
            offset_delta += diff;
        }

        if is_delete {
            if abs.exists() {
                fs::remove_file(&abs).map_err(|err| {
                    AppError::internal(format!("Не удалось удалить файл {rel}: {err}"))
                })?;
            }
        } else {
            let mut rendered = file_lines.join("\n");
            if !rendered.is_empty() {
                rendered.push('\n');
            }
            let _ = write_local_atomic(&abs, &rendered)?;
        }

        if seen.insert(rel.clone()) {
            touched.push(rel);
        }
    }

    if touched.is_empty() {
        return Err(AppError::validation_code(
            "patch_failed",
            "Патч не содержит валидных diff-заголовков",
        ));
    }
    Ok(touched)
}

#[cfg(test)]
fn strip_diff_prefix(raw: &str) -> &str {
    let trimmed = raw.split('\t').next().unwrap_or(raw).trim();
    trimmed
        .strip_prefix("a/")
        .or_else(|| trimmed.strip_prefix("b/"))
        .unwrap_or(trimmed)
}

#[cfg(test)]
fn parse_hunk_header(line: &str) -> Result<(usize, usize)> {
    let inner = line
        .strip_prefix("@@ ")
        .and_then(|s| s.split(" @@").next())
        .ok_or_else(|| AppError::validation_code("patch_failed", "Некорректный заголовок hunk"))?;
    let old_part = inner
        .split_whitespace()
        .next()
        .and_then(|s| s.strip_prefix('-'))
        .ok_or_else(|| AppError::validation_code("patch_failed", "Некорректный диапазон hunk"))?;
    let (start_s, len_s) = match old_part.split_once(',') {
        Some((a, b)) => (a, b),
        None => (old_part, "1"),
    };
    let start: usize = start_s
        .parse()
        .map_err(|_| AppError::validation_code("patch_failed", "Некорректная строка hunk"))?;
    let len: usize = len_s
        .parse()
        .map_err(|_| AppError::validation_code("patch_failed", "Некорректная длина hunk"))?;
    Ok((start, len))
}

// --- Сборка всех 20 базовых обработчиков и `CoreToolProvider` ---

/// Возвращает полный список всех 20 базовых встроенных обработчиков `berry-tools`.
pub fn core_builtin_handlers() -> Vec<Arc<dyn ToolHandler>> {
    vec![
        Arc::new(ReadFileTool),
        Arc::new(EditFileTool),
        Arc::new(ApplyPatchTool),
        Arc::new(WriteFileTool),
        Arc::new(DeleteFileTool),
        Arc::new(MoveFileTool),
        Arc::new(GlobFilesTool),
        Arc::new(GrepSearchTool),
        Arc::new(FsReadTool),
        Arc::new(FsListTool),
        Arc::new(FsSearchTool),
        Arc::new(FsWriteTool),
        Arc::new(ShellExecTool),
        Arc::new(GitStatusTool),
        Arc::new(GitDiffTool),
        Arc::new(GitLogTool),
        Arc::new(GitCommitTool),
        Arc::new(GitPushTool),
        Arc::new(GitOpenPrTool),
        Arc::new(SubagentSpawnTool),
    ]
}

/// Провайдер базового набора из 20 встроенных тулзов (`coding`, `fs`, `shell`, `git`, `subagent`).
#[derive(Debug, Default, Clone, Copy)]
pub struct CoreToolProvider;

#[async_trait]
impl ToolProvider for CoreToolProvider {
    fn name(&self) -> &str {
        "core"
    }

    fn specs(&self) -> Vec<ToolSpec> {
        core_builtin_specs()
    }

    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        ctx: &ToolBootstrapContext,
    ) -> Result<()> {
        for handler in core_builtin_handlers() {
            builder.register(handler);
        }
        if ctx.is_subagent {
            builder.exclude(SUBAGENT_TOOL_NAME);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn core_builtin_handlers_match_all_20_catalog_specs() {
        let handlers = core_builtin_handlers();
        let specs = core_builtin_specs();
        assert_eq!(handlers.len(), 20);
        assert_eq!(handlers.len(), specs.len());
        let handler_names: Vec<String> = handlers.iter().map(|h| h.spec().name).collect();
        let spec_names: Vec<String> = specs.into_iter().map(|s| s.name).collect();
        assert_eq!(handler_names, spec_names);
    }

    #[test]
    fn local_unified_patch_applies_modifications_safely() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("hello.txt");
        fs::write(&file, "line1\nline2\nline3\n").unwrap();

        let patch = "\
--- a/hello.txt
+++ b/hello.txt
@@ -1,3 +1,3 @@
 line1
-line2
+line2_updated
 line3
";
        let touched = apply_unified_patch_local(dir.path(), patch).unwrap();
        assert_eq!(touched, vec!["hello.txt"]);
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "line1\nline2_updated\nline3\n"
        );
    }

    #[test]
    fn format_shell_output_separates_stdout_stderr_and_exit_code() {
        let res = ContainerExecResult {
            exit_code: 2,
            stdout: "out\n".to_string(),
            stderr: "err\n".to_string(),
            duration_ms: 10,
            truncated: false,
        };
        let rendered = format_shell_output(&res);
        assert!(rendered.starts_with("Код выхода: 2"));
        assert!(rendered.contains("[stdout]\nout"));
        assert!(rendered.contains("[stderr]\nerr"));
    }

    fn make_empty_ctx(is_subagent: bool) -> ToolExecContext {
        ToolExecContext {
            workspace_id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            turn_id: Uuid::new_v4(),
            tool_call_id: Uuid::new_v4(),
            deadline: None,
            is_subagent,
            role_context: Default::default(),
            services: Arc::new(Default::default()),
            emit_output_chunk: None,
            cancel: tokio_util::sync::CancellationToken::new(),
        }
    }

    #[tokio::test]
    async fn builtin_errors_preserve_code_and_content_order_and_fail_closed_without_sandbox() {
        let ctx = make_empty_ctx(false);

        let r_read = ReadFileTool
            .execute(&ctx, serde_json::json!({"path": "README.md"}))
            .await
            .unwrap();
        assert!(r_read.is_error);
        assert_eq!(r_read.error_code.as_deref(), Some("sandbox_unavailable"));
        assert!(r_read.content.contains("Песочница"));

        let r_edit = EditFileTool
            .execute(
                &ctx,
                serde_json::json!({"path": "a.txt", "old_text": "", "new_text": "b"}),
            )
            .await
            .unwrap();
        assert!(r_edit.is_error);
        assert_eq!(r_edit.error_code.as_deref(), Some("invalid_arguments"));
        assert!(r_edit.content.contains("old_text"));

        let r_patch = ApplyPatchTool
            .execute(&ctx, serde_json::json!({"patch": "   "}))
            .await
            .unwrap();
        assert!(r_patch.is_error);
        assert_eq!(r_patch.error_code.as_deref(), Some("invalid_arguments"));

        let r_grep = GrepSearchTool
            .execute(&ctx, serde_json::json!({"pattern": "(a+)+"}))
            .await
            .unwrap();
        assert!(r_grep.is_error);
        assert_eq!(r_grep.error_code.as_deref(), Some("invalid_arguments"));
        assert!(r_grep.content.contains("ReDoS"));

        let r_shell = ShellExecTool
            .execute(&ctx, serde_json::json!({"command": "echo hi"}))
            .await
            .unwrap();
        assert!(r_shell.is_error);
        assert_eq!(r_shell.error_code.as_deref(), Some("sandbox_unavailable"));

        let r_git = GitStatusTool
            .execute(&ctx, serde_json::json!({}))
            .await
            .unwrap();
        assert!(r_git.is_error);
        assert_eq!(
            r_git.error_code.as_deref(),
            Some("repository_not_configured")
        );

        let sub_ctx = make_empty_ctx(true);
        let r_sub = SubagentSpawnTool
            .execute(&sub_ctx, serde_json::json!({"task": "do work"}))
            .await
            .unwrap();
        assert!(r_sub.is_error);
        assert_eq!(
            r_sub.error_code.as_deref(),
            Some("subagent_nested_forbidden")
        );

        let r_sub2 = SubagentSpawnTool
            .execute(&ctx, serde_json::json!({"task": "do work"}))
            .await
            .unwrap();
        assert!(r_sub2.is_error);
        assert_eq!(r_sub2.error_code.as_deref(), Some("subagent_unavailable"));
    }
}
