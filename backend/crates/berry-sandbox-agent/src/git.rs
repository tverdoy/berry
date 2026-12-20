//! Безопасные git-операции агента песочницы: `git_status`, `git_diff`, `git_log`, `git_commit`.
//!
//! Все вызовы git принудительно отключают хуки (`core.hooksPath=/dev/null`), `core.fsmonitor`,
//! внешний diff, пейджер и протокол `ext::`, отклоняют аргументы с ведущим `-` и исполняются
//! в отдельной группе процессов с гарантированным завершением `-pgid` по таймауту или отмене.

use std::io::Read;
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::Duration;

#[cfg(unix)]
use std::os::unix::process::CommandExt;

use serde::{Deserialize, Serialize};

use crate::agent::{Agent, CancelToken};
use crate::fs_safe::{kill_process_group, truncate_utf8_prefix, validate_rel_path};
use crate::protocol::{
    AgentError, ERR_GIT_FAILED, ERR_GIT_NOTHING_TO_COMMIT, ERR_INVALID_ARGUMENTS,
    deserialize_null_default,
};

/// Таймаут одной команды git по умолчанию (60 секунд).
pub const DEFAULT_GIT_TIMEOUT: Duration = Duration::from_secs(60);
/// Лимит байт для `git_diff` по умолчанию (256 KiB).
pub const DEFAULT_GIT_DIFF_MAX_BYTES: usize = 256 * 1024;
/// Лимит коммитов для `git_log` по умолчанию.
pub const DEFAULT_GIT_LOG_LIMIT: usize = 20;
/// Максимальный лимит коммитов для `git_log`.
pub const MAX_GIT_LOG_LIMIT: usize = 200;

/// Результат операции `git_status`.
#[derive(Debug, Serialize)]
pub struct GitStatusResult {
    /// Имя текущей ветки.
    pub branch: String,
    /// Признак чистого дерева и индекса.
    pub clean: bool,
    /// Файлы в индексе (staged).
    pub staged: Vec<String>,
    /// Изменённые файлы в рабочем дереве (unstaged).
    pub unstaged: Vec<String>,
    /// Неотслеживаемые файлы (untracked).
    pub untracked: Vec<String>,
    /// Исходный вывод `git status --porcelain=v1 --branch -uall`.
    pub output: String,
}

/// Параметры операции `git_diff`.
#[derive(Debug, Deserialize)]
pub struct GitDiffParams {
    /// Показывать diff индекса (`--staged`).
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub staged: bool,
    /// Необязательный путь файла для ограничения diff.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Необязательная базовая ссылка git.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub base_ref: String,
    /// Максимальный размер diff в байтах.
    #[serde(default)]
    pub max_bytes: Option<i64>,
}

/// Результат операции `git_diff`.
#[derive(Debug, Serialize)]
pub struct GitDiffResult {
    /// Текст diff (при необходимости обрезанный по границе UTF-8).
    pub diff: String,
    /// Признак усечения по `max_bytes`.
    pub truncated: bool,
}

/// Параметры операции `git_log`.
#[derive(Debug, Deserialize)]
pub struct GitLogParams {
    /// Количество коммитов (по умолчанию 20, максимум 200).
    #[serde(default)]
    pub limit: Option<i64>,
    /// Необязательная базовая ссылка для диапазона `<base_ref>..HEAD`.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub base_ref: String,
}

/// Одна запись истории `git_log`.
#[derive(Debug, Serialize)]
pub struct GitCommitEntry {
    /// Полный хеш коммита.
    pub sha: String,
    /// Сокращённый хеш коммита.
    pub short_sha: String,
    /// Имя автора.
    pub author: String,
    /// Дата автора в ISO-8601.
    pub date: String,
    /// Первая строка сообщения коммита.
    pub subject: String,
}

/// Результат операции `git_log`.
#[derive(Debug, Serialize)]
pub struct GitLogResult {
    /// Структурированный список коммитов.
    pub commits: Vec<GitCommitEntry>,
    /// Компактное текстовое представление (`<short_sha> <subject>`).
    pub output: String,
}

/// Параметры операции `git_commit`.
#[derive(Debug, Deserialize)]
pub struct GitCommitParams {
    /// Сообщение коммита.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub message: String,
    /// Необязательный список путей для выборочного коммита.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub paths: Vec<String>,
    /// Имя автора коммита.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub author_name: String,
    /// Email автора коммита.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub author_email: String,
}

/// Результат операции `git_commit`.
#[derive(Debug, Serialize)]
pub struct GitCommitResult {
    /// SHA созданного коммита.
    pub commit_sha: String,
    /// Сообщение коммита.
    pub message: String,
    /// Валидированные пути, переданные в коммит.
    pub paths: Vec<String>,
}

/// Возвращает базовые аргументы харденинга для любого запуска `git`.
pub fn safe_git_base_args(root_real: &str) -> Vec<String> {
    vec![
        "-c".to_string(),
        format!("safe.directory={root_real}"),
        "-c".to_string(),
        "core.hooksPath=/dev/null".to_string(),
        "-c".to_string(),
        "core.fsmonitor=false".to_string(),
        "-c".to_string(),
        "diff.external=".to_string(),
        "-c".to_string(),
        "core.pager=cat".to_string(),
        "-c".to_string(),
        "protocol.ext.allow=never".to_string(),
    ]
}

/// Проверяет git ref на отсутствие ведущего `-`, спецпоследовательностей и управляющих символов.
pub fn validate_git_ref(git_ref: &str) -> Result<(), AgentError> {
    if git_ref.is_empty() {
        return Ok(());
    }
    if git_ref.starts_with('-') {
        return Err(AgentError::new(
            ERR_INVALID_ARGUMENTS,
            format!("git ref must not start with '-': {git_ref}"),
        ));
    }
    if git_ref.contains("..") || git_ref.contains("@{") || git_ref.contains('\0') {
        return Err(AgentError::new(
            ERR_INVALID_ARGUMENTS,
            format!("invalid git ref: {git_ref}"),
        ));
    }
    for ch in git_ref.chars() {
        if ch <= '\x20' || ch == '\x7f' || matches!(ch, '\\' | ':' | '?' | '*' | '[') {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                format!("invalid character in git ref: {git_ref}"),
            ));
        }
    }
    Ok(())
}

impl Agent {
    fn validate_git_path(&self, raw_path: &str) -> Result<String, AgentError> {
        if raw_path.is_empty() {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "git path must not be empty",
            ));
        }
        if raw_path.starts_with('-') {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                format!("git path must not start with '-': {raw_path}"),
            ));
        }
        let (_, rel_path) = validate_rel_path(&self.root_orig, &self.root_real, raw_path, false)?;
        if rel_path.starts_with('-') {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                format!("git path must not start with '-': {rel_path}"),
            ));
        }
        Ok(rel_path)
    }

    fn run_git(
        &self,
        cancel: &CancelToken,
        sub_args: &[&str],
    ) -> Result<(String, String, i32), AgentError> {
        let mut args = safe_git_base_args(&self.root_real);
        args.extend(sub_args.iter().map(|s| (*s).to_string()));

        let mut cmd = Command::new("git");
        cmd.args(&args)
            .current_dir(&self.root_real)
            .env("GIT_OPTIONAL_LOCKS", "0")
            .env("GIT_TERMINAL_PROMPT", "0")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(unix)]
        cmd.process_group(0);

        let mut child = cmd
            .spawn()
            .map_err(|e| AgentError::new(ERR_GIT_FAILED, format!("failed to start git: {e}")))?;

        let pgid = child.id() as i32;
        let stdout_pipe = child.stdout.take();
        let stderr_pipe = child.stderr.take();

        let out_handle = thread::spawn(move || -> Vec<u8> {
            let mut buf = Vec::new();
            if let Some(mut pipe) = stdout_pipe {
                let _ = pipe.read_to_end(&mut buf);
            }
            buf
        });
        let err_handle = thread::spawn(move || -> Vec<u8> {
            let mut buf = Vec::new();
            if let Some(mut pipe) = stderr_pipe {
                let _ = pipe.read_to_end(&mut buf);
            }
            buf
        });

        let watch_token = cancel.child();
        let watch_token_bg = watch_token.clone();
        let finished = Arc::new(AtomicBool::new(false));
        let finished_bg = Arc::clone(&finished);
        let timed_out = Arc::new(AtomicBool::new(false));
        let timed_out_bg = Arc::clone(&timed_out);
        let parent_cancel_bg = cancel.clone();

        let watch_handle = thread::spawn(move || {
            let expired = watch_token_bg.wait_until_cancelled_or_timeout(DEFAULT_GIT_TIMEOUT);
            if !finished_bg.load(Ordering::SeqCst) {
                if expired || parent_cancel_bg.is_cancelled() {
                    timed_out_bg.store(true, Ordering::SeqCst);
                }
                kill_process_group(pgid);
            }
        });

        let wait_res = child.wait();
        finished.store(true, Ordering::SeqCst);
        watch_token.cancel();
        let _ = watch_handle.join();
        kill_process_group(pgid);

        let out_bytes = out_handle.join().unwrap_or_default();
        let err_bytes = err_handle.join().unwrap_or_default();
        let stdout = String::from_utf8_lossy(&out_bytes).into_owned();
        let stderr = String::from_utf8_lossy(&err_bytes).into_owned();

        if timed_out.load(Ordering::SeqCst) || cancel.is_cancelled() {
            return Err(AgentError::new(ERR_GIT_FAILED, "git command timed out"));
        }

        let status = wait_res
            .map_err(|e| AgentError::new(ERR_GIT_FAILED, format!("git command failed: {e}")))?;
        let code = status.code().unwrap_or(-1);
        Ok((stdout, stderr, code))
    }

    /// Обрабатывает операцию `git_status`.
    pub fn handle_git_status(&self, cancel: &CancelToken) -> Result<GitStatusResult, AgentError> {
        let (stdout, stderr, code) =
            self.run_git(cancel, &["status", "--porcelain=v1", "--branch", "-uall"])?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git status failed: {}", stderr.trim()),
            ));
        }

        let mut branch = String::new();
        let mut staged = Vec::new();
        let mut unstaged = Vec::new();
        let mut untracked = Vec::new();

        for line in stdout.split('\n') {
            if line.is_empty() {
                continue;
            }
            if let Some(rest) = line.strip_prefix("## ") {
                let mut b = rest;
                if let Some(idx) = b.find("...") {
                    b = &b[..idx];
                }
                b = b.strip_prefix("No commits yet on ").unwrap_or(b);
                b = b.strip_prefix("Initial commit on ").unwrap_or(b);
                branch = b.trim().to_string();
                continue;
            }
            if line.len() < 4 {
                continue;
            }
            let bytes = line.as_bytes();
            let x = bytes[0];
            let y = bytes[1];
            let file_path = &line[3..];
            if x == b'?' && y == b'?' {
                untracked.push(file_path.to_string());
                continue;
            }
            if x != b' ' && x != b'?' {
                staged.push(file_path.to_string());
            }
            if y != b' ' && y != b'?' {
                unstaged.push(file_path.to_string());
            }
        }

        let clean = staged.is_empty() && unstaged.is_empty() && untracked.is_empty();
        Ok(GitStatusResult {
            branch,
            clean,
            staged,
            unstaged,
            untracked,
            output: stdout,
        })
    }

    /// Обрабатывает операцию `git_diff`.
    pub fn handle_git_diff(
        &self,
        cancel: &CancelToken,
        params: GitDiffParams,
    ) -> Result<GitDiffResult, AgentError> {
        validate_git_ref(&params.base_ref)?;
        let rel_path = if !params.path.is_empty() {
            Some(self.validate_git_path(&params.path)?)
        } else {
            None
        };
        let max_bytes = match params.max_bytes {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_bytes must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => DEFAULT_GIT_DIFF_MAX_BYTES,
        };

        let mut args: Vec<&str> = vec!["diff", "--no-ext-diff", "--no-textconv"];
        if params.staged {
            args.push("--staged");
        }
        if !params.base_ref.is_empty() {
            args.push(&params.base_ref);
        }
        if let Some(ref p) = rel_path {
            args.push("--");
            args.push(p);
        }

        let (mut stdout, stderr, code) = self.run_git(cancel, &args)?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git diff failed: {}", stderr.trim()),
            ));
        }

        let mut truncated = false;
        if stdout.len() > max_bytes {
            stdout = truncate_utf8_prefix(&stdout, max_bytes).to_string();
            truncated = true;
        }
        Ok(GitDiffResult {
            diff: stdout,
            truncated,
        })
    }

    /// Обрабатывает операцию `git_log`.
    pub fn handle_git_log(
        &self,
        cancel: &CancelToken,
        params: GitLogParams,
    ) -> Result<GitLogResult, AgentError> {
        let limit = match params.limit {
            Some(v) if v < 1 => {
                return Err(AgentError::new(ERR_INVALID_ARGUMENTS, "limit must be >= 1"));
            }
            Some(v) => (v as usize).min(MAX_GIT_LOG_LIMIT),
            None => DEFAULT_GIT_LOG_LIMIT,
        };
        validate_git_ref(&params.base_ref)?;

        // Пустой репозиторий без коммитов не должен завершаться ошибкой.
        let (_, _, head_code) = self.run_git(cancel, &["rev-parse", "--verify", "HEAD"])?;
        if head_code != 0 {
            return Ok(GitLogResult {
                commits: Vec::new(),
                output: String::new(),
            });
        }

        let limit_str = limit.to_string();
        let range_spec = if !params.base_ref.is_empty() {
            Some(format!("{}..HEAD", params.base_ref))
        } else {
            None
        };
        let mut args = vec![
            "log",
            "-n",
            &limit_str,
            "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s",
        ];
        if let Some(ref range) = range_spec {
            args.push(range);
        }

        let (stdout, stderr, code) = self.run_git(cancel, &args)?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git log failed: {}", stderr.trim()),
            ));
        }

        let mut commits = Vec::new();
        let mut out_lines = Vec::new();
        for line in stdout.trim_end_matches('\n').split('\n') {
            if line.is_empty() {
                continue;
            }
            let fields: Vec<&str> = line.split('\x1f').collect();
            if fields.len() < 5 {
                continue;
            }
            let entry = GitCommitEntry {
                sha: fields[0].to_string(),
                short_sha: fields[1].to_string(),
                author: fields[2].to_string(),
                date: fields[3].to_string(),
                subject: fields[4].to_string(),
            };
            out_lines.push(format!("{} {}", entry.short_sha, entry.subject));
            commits.push(entry);
        }

        Ok(GitLogResult {
            commits,
            output: out_lines.join("\n"),
        })
    }

    /// Обрабатывает операцию `git_commit`.
    pub fn handle_git_commit(
        &self,
        cancel: &CancelToken,
        params: GitCommitParams,
    ) -> Result<GitCommitResult, AgentError> {
        let msg = params.message.trim().to_string();
        if msg.is_empty() {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "commit message must not be empty",
            ));
        }
        if msg.contains('\0') {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "commit message must not contain NUL",
            ));
        }

        let mut validated_paths = Vec::with_capacity(params.paths.len());
        for raw in &params.paths {
            validated_paths.push(self.validate_git_path(raw)?);
        }

        // Индексируем либо выбранные пути, либо всю рабочую копию.
        let mut add_args: Vec<&str> = vec!["add", "-A", "--"];
        if validated_paths.is_empty() {
            add_args.push(".");
        } else {
            add_args.extend(validated_paths.iter().map(String::as_str));
        }
        let (_, stderr, code) = self.run_git(cancel, &add_args)?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git add failed: {}", stderr.trim()),
            ));
        }

        // Проверяем наличие изменений в индексе.
        let mut diff_check_args: Vec<&str> = vec!["diff", "--cached", "--quiet"];
        if !validated_paths.is_empty() {
            diff_check_args.push("--");
            diff_check_args.extend(validated_paths.iter().map(String::as_str));
        }
        let (_, _, diff_code) = self.run_git(cancel, &diff_check_args)?;
        if diff_code == 0 {
            return Err(AgentError::new(
                ERR_GIT_NOTHING_TO_COMMIT,
                "nothing to commit",
            ));
        }

        let author_name = {
            let trimmed = params.author_name.trim();
            if trimmed.is_empty() {
                "berry-agent"
            } else {
                trimmed
            }
        };
        let author_email = {
            let trimmed = params.author_email.trim();
            if trimmed.is_empty() {
                "berry-agent@localhost"
            } else {
                trimmed
            }
        };

        let name_cfg = format!("user.name={author_name}");
        let email_cfg = format!("user.email={author_email}");
        let mut commit_args: Vec<&str> = vec![
            "-c",
            &name_cfg,
            "-c",
            &email_cfg,
            "commit",
            "--no-verify",
            "-m",
            &msg,
        ];
        if !validated_paths.is_empty() {
            commit_args.push("--");
            commit_args.extend(validated_paths.iter().map(String::as_str));
        }

        let (_, stderr, code) = self.run_git(cancel, &commit_args)?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git commit failed: {}", stderr.trim()),
            ));
        }

        let (sha_out, stderr, code) = self.run_git(cancel, &["rev-parse", "HEAD"])?;
        if code != 0 {
            return Err(AgentError::new(
                ERR_GIT_FAILED,
                format!("git rev-parse HEAD failed: {}", stderr.trim()),
            ));
        }

        Ok(GitCommitResult {
            commit_sha: sha_out.trim().to_string(),
            message: msg,
            paths: validated_paths,
        })
    }
}
