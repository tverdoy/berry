//! Парсер `.gitignore`, полиномиальный DP glob-матчер и обработчики `glob_files` / `grep_search`.

use std::io::{BufRead, BufReader, Cursor, Read};
use std::path::PathBuf;

use regex::bytes::RegexBuilder;
use serde::{Deserialize, Serialize};

use crate::agent::Agent;
use crate::fs_safe::{
    open_regular_for_read, read_full_regular, truncate_utf8_prefix, validate_rel_path,
    verify_safe_dir,
};
use crate::protocol::{
    AgentError, ERR_EXEC_FAILED, ERR_INVALID_ARGUMENTS, ERR_NOT_A_REGULAR_FILE,
    deserialize_null_default,
};

/// Лимит результатов `glob_files` по умолчанию.
pub const DEFAULT_GLOB_MAX_RESULTS: usize = 200;
/// Максимальный лимит результатов `glob_files`.
pub const MAX_GLOB_MAX_RESULTS: usize = 5000;
/// Лимит совпадений `grep_search` по умолчанию.
pub const DEFAULT_GREP_MAX_RESULTS: usize = 100;
/// Максимальный лимит совпадений `grep_search`.
pub const MAX_GREP_MAX_RESULTS: usize = 2000;
/// Максимальный размер файла для `grep_search` по умолчанию (1 MiB).
pub const DEFAULT_GREP_MAX_FILE_BYTES: usize = 1024 * 1024;
/// Размер префикса для проверки на бинарный NUL-байт (8 KiB).
pub const BINARY_CHECK_BYTES: usize = 8 * 1024;
/// Максимальная длина строки совпадения `grep_search` перед усечением.
pub const MAX_MATCHED_LINE_BYTES: usize = 4096;

/// Параметры операции `glob_files`.
#[derive(Debug, Deserialize)]
pub struct GlobFilesParams {
    /// Шаблон поиска файлов (`**`, `*`, `?`, `[...]`).
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub pattern: String,
    /// Необязательный стартовый подкаталог относительно корня.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Максимальное число возвращаемых путей.
    #[serde(default)]
    pub max_results: Option<i64>,
}

/// Результат операции `glob_files`.
#[derive(Debug, Serialize)]
pub struct GlobFilesResult {
    /// Список найденных относительных путей файлов.
    pub files: Vec<String>,
    /// Количество возвращённых файлов.
    pub total_matched: usize,
    /// Признак срабатывания лимита `max_results`.
    pub truncated: bool,
}

/// Параметры операции `grep_search`.
#[derive(Debug, Deserialize)]
pub struct GrepSearchParams {
    /// Регулярное выражение линейного времени.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub pattern: String,
    /// Стартовый каталог или отдельный файл относительно корня.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Необязательный glob-фильтр по имени или пути файла.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub glob: String,
    /// Регистронезависимый поиск.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub case_insensitive: bool,
    /// Максимальное число совпадений.
    #[serde(default)]
    pub max_results: Option<i64>,
    /// Максимальный размер одного проверяемого файла в байтах.
    #[serde(default)]
    pub max_file_bytes: Option<i64>,
}

/// Одно совпадение `grep_search`.
#[derive(Debug, Serialize)]
pub struct GrepMatch {
    /// Относительный путь файла.
    pub path: String,
    /// Номер строки (1-based).
    pub line: usize,
    /// Содержимое совпавшей строки (усекается до 4096 байт + `"..."`).
    pub text: String,
}

/// Результат операции `grep_search`.
#[derive(Debug, Serialize)]
pub struct GrepSearchResult {
    /// Найденные совпадения.
    pub matches: Vec<GrepMatch>,
    /// Общее число возвращённых совпадений.
    pub total_matches: usize,
    /// Признак срабатывания лимита `max_results`.
    pub truncated: bool,
}

#[derive(Debug, Clone)]
struct IgnoreRule {
    base_dir: String,
    pattern: String,
    negated: bool,
    dir_only: bool,
    anchored: bool,
}

#[derive(Debug, Default, Clone)]
struct IgnoreMatcher {
    rules: Vec<IgnoreRule>,
}

impl IgnoreMatcher {
    fn clone_and_extend(&self, added: Vec<IgnoreRule>) -> Self {
        if added.is_empty() {
            return self.clone();
        }
        let mut next = Vec::with_capacity(self.rules.len() + added.len());
        next.extend(self.rules.iter().cloned());
        next.extend(added);
        Self { rules: next }
    }

    fn is_ignored(&self, rel_path: &str, is_dir: bool) -> bool {
        if self.rules.is_empty() {
            return false;
        }
        let mut ignored = false;
        for r in &self.rules {
            if r.dir_only && !is_dir {
                continue;
            }
            let sub_rel = if r.base_dir.is_empty() {
                rel_path
            } else {
                match rel_path.strip_prefix(&r.base_dir) {
                    Some(rest) if rest.starts_with('/') => &rest[1..],
                    _ => continue,
                }
            };
            let matched = if r.anchored {
                match_glob(&r.pattern, sub_rel)
            } else {
                match_segment(&r.pattern, path_base(sub_rel))
            };
            if matched {
                ignored = !r.negated;
            }
        }
        ignored
    }
}

fn path_base(p: &str) -> &str {
    match p.rsplit_once('/') {
        Some((_, base)) => base,
        None => p,
    }
}

fn load_gitignore_rules(root_real: &str, dir_parts: &[String]) -> Vec<IgnoreRule> {
    let mut ignore_parts = dir_parts.to_vec();
    ignore_parts.push(".gitignore".to_string());
    let Ok((data, _)) = read_full_regular(root_real, &ignore_parts, 256 * 1024) else {
        return Vec::new();
    };
    let base_dir = dir_parts.join("/");
    let content = String::from_utf8_lossy(&data);
    parse_gitignore_content(&base_dir, &content)
}

fn parse_gitignore_content(base_dir: &str, content: &str) -> Vec<IgnoreRule> {
    let mut rules = Vec::new();
    for raw_line in content.split('\n') {
        let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
        let mut line = trim_unescaped_trailing_spaces(line);
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let mut negated = false;
        if let Some(rest) = line.strip_prefix('!') {
            negated = true;
            line = rest.to_string();
        } else if line.starts_with("\\#") || line.starts_with("\\!") {
            line = line[1..].to_string();
        }
        if line.is_empty() {
            continue;
        }
        let mut dir_only = false;
        if line.ends_with('/') {
            dir_only = true;
            line = line.trim_end_matches('/').to_string();
        }
        if line.is_empty() {
            continue;
        }
        let mut anchored = false;
        if line.starts_with('/') {
            anchored = true;
            line = line.trim_start_matches('/').to_string();
        }
        if line.contains('/') {
            anchored = true;
        }
        if line.is_empty() {
            continue;
        }
        rules.push(IgnoreRule {
            base_dir: base_dir.to_string(),
            pattern: line,
            negated,
            dir_only,
            anchored,
        });
    }
    rules
}

fn trim_unescaped_trailing_spaces(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut end = bytes.len();
    while end > 0 && bytes[end - 1] == b' ' {
        if end >= 2 && bytes[end - 2] == b'\\' {
            // Экранированный пробел сохраняем, убирая обратный слеш.
            return format!("{} ", &s[..end - 2]);
        }
        end -= 1;
    }
    s[..end].to_string()
}

/// Сопоставляет путь с glob-шаблоном (`**`, `*`, `?`, `[...]`) за полиномиальное время.
pub fn match_glob(pattern: &str, target: &str) -> bool {
    let pattern = pattern.strip_prefix("./").unwrap_or(pattern);
    let pattern = pattern.strip_prefix('/').unwrap_or(pattern);
    let target = target.strip_prefix("./").unwrap_or(target);
    let target = target.strip_prefix('/').unwrap_or(target);

    let p_segs = split_non_empty(pattern);
    let t_segs = split_non_empty(target);

    let m = p_segs.len();
    let n = t_segs.len();
    let mut dp = vec![vec![false; n + 1]; m + 1];
    dp[0][0] = true;
    for i in 1..=m {
        if p_segs[i - 1] == "**" {
            dp[i][0] = dp[i - 1][0];
        }
    }
    for i in 1..=m {
        for j in 1..=n {
            if p_segs[i - 1] == "**" {
                // `**` соответствует 0 сегментам (`dp[i-1][j]`) или 1+ сегментам (`dp[i][j-1]`).
                dp[i][j] = dp[i - 1][j] || dp[i][j - 1];
            } else if dp[i - 1][j - 1] && match_segment(p_segs[i - 1], t_segs[j - 1]) {
                dp[i][j] = true;
            }
        }
    }
    dp[m][n]
}

fn split_non_empty(s: &str) -> Vec<&str> {
    if s.is_empty() {
        return Vec::new();
    }
    s.split('/')
        .filter(|&seg| !seg.is_empty() && seg != ".")
        .collect()
}

/// Сопоставляет один сегмент пути с шаблоном (`*`, `?`, `[...]`) без экспоненциального перебора.
pub fn match_segment(pat: &str, name: &str) -> bool {
    let p: Vec<char> = pat.chars().collect();
    let s: Vec<char> = name.chars().collect();
    let tokens = parse_segment_tokens(&p);
    let n = s.len();

    let mut prev = vec![false; n + 1];
    let mut curr = vec![false; n + 1];
    prev[0] = true;

    for tok in &tokens {
        curr.fill(false);
        if matches!(tok, SegToken::Star) {
            curr[0] = prev[0];
            for j in 1..=n {
                curr[j] = prev[j] || curr[j - 1];
            }
        } else {
            for j in 1..=n {
                if prev[j - 1] && tok.matches(s[j - 1]) {
                    curr[j] = true;
                }
            }
        }
        std::mem::swap(&mut prev, &mut curr);
    }
    prev[n]
}

#[derive(Debug, Clone)]
enum SegToken {
    Literal(char),
    Any,
    Star,
    Class {
        negated: bool,
        ranges: Vec<(char, char)>,
    },
}

impl SegToken {
    fn matches(&self, ch: char) -> bool {
        match self {
            Self::Literal(c) => ch == *c,
            Self::Any => true,
            Self::Star => false,
            Self::Class { negated, ranges } => {
                let hit = ranges.iter().any(|&(lo, hi)| ch >= lo && ch <= hi);
                if *negated { !hit } else { hit }
            }
        }
    }
}

fn parse_segment_tokens(p: &[char]) -> Vec<SegToken> {
    let mut tokens = Vec::with_capacity(p.len());
    let mut i = 0usize;
    while i < p.len() {
        match p[i] {
            '*' => {
                if !matches!(tokens.last(), Some(SegToken::Star)) {
                    tokens.push(SegToken::Star);
                }
            }
            '?' => tokens.push(SegToken::Any),
            '\\' => {
                if i + 1 < p.len() {
                    i += 1;
                    tokens.push(SegToken::Literal(p[i]));
                } else {
                    tokens.push(SegToken::Literal('\\'));
                }
            }
            '[' => {
                if let Some((tok, next_idx)) = parse_char_class(p, i) {
                    tokens.push(tok);
                    i = next_idx;
                } else {
                    tokens.push(SegToken::Literal('['));
                }
            }
            c => tokens.push(SegToken::Literal(c)),
        }
        i += 1;
    }
    tokens
}

fn parse_char_class(p: &[char], start: usize) -> Option<(SegToken, usize)> {
    let mut i = start + 1;
    if i >= p.len() {
        return None;
    }
    let mut negated = false;
    if p[i] == '!' || p[i] == '^' {
        negated = true;
        i += 1;
    }
    let mut ranges = Vec::new();
    let mut first = true;
    while i < p.len() {
        if p[i] == ']' && !first {
            return Some((SegToken::Class { negated, ranges }, i));
        }
        first = false;
        let mut lo = p[i];
        if lo == '\\' && i + 1 < p.len() {
            i += 1;
            lo = p[i];
        }
        if i + 2 < p.len() && p[i + 1] == '-' && p[i + 2] != ']' {
            let hi = if p[i + 2] == '\\' && i + 3 < p.len() {
                i += 3;
                p[i]
            } else {
                i += 2;
                p[i]
            };
            if lo <= hi {
                ranges.push((lo, hi));
            } else {
                ranges.push((hi, lo));
            }
        } else {
            ranges.push((lo, lo));
        }
        i += 1;
    }
    None
}

fn match_grep_glob(glob_pattern: &str, rel_path: &str) -> bool {
    if !glob_pattern.contains('/') {
        match_segment(glob_pattern, path_base(rel_path))
    } else {
        match_glob(glob_pattern, rel_path)
    }
}

impl Agent {
    /// Обходит дерево каталогов с учётом `.gitignore`, пропуская `.git`, симлинки и нерегулярные файлы.
    fn walk_workspace_files<F>(
        &self,
        start_parts: &[String],
        mut visit: F,
    ) -> Result<(), AgentError>
    where
        F: FnMut(&[String], &str) -> Result<bool, AgentError>,
    {
        // Загружаем `.gitignore` от корня до стартового каталога включительно.
        let mut matcher = IgnoreMatcher::default();
        matcher = matcher.clone_and_extend(load_gitignore_rules(&self.root_real, &[]));
        for i in 1..=start_parts.len() {
            let prefix_parts = &start_parts[..i];
            matcher = matcher.clone_and_extend(load_gitignore_rules(&self.root_real, prefix_parts));
        }

        let mut dir_parts = start_parts.to_vec();
        let _ = self.walk_dir_recursive(&mut dir_parts, &matcher, &mut visit)?;
        Ok(())
    }

    fn walk_dir_recursive<F>(
        &self,
        dir_parts: &mut Vec<String>,
        cur_matcher: &IgnoreMatcher,
        visit: &mut F,
    ) -> Result<bool, AgentError>
    where
        F: FnMut(&[String], &str) -> Result<bool, AgentError>,
    {
        let mut dir_abs = PathBuf::from(&self.root_real);
        for part in dir_parts.iter() {
            dir_abs.push(part);
        }

        let read_dir = match std::fs::read_dir(&dir_abs) {
            Ok(rd) => rd,
            Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => return Ok(false),
            Err(e) => {
                return Err(AgentError::new(
                    ERR_EXEC_FAILED,
                    format!("cannot read directory {}: {e}", dir_parts.join("/")),
                ));
            }
        };

        let mut entries = Vec::new();
        for entry in read_dir.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            entries.push((name, entry));
        }
        entries.sort_by(|a, b| a.0.cmp(&b.0));

        for (name, entry) in entries {
            if name.eq_ignore_ascii_case(".git") {
                continue;
            }
            let Ok(ft) = entry.file_type() else {
                continue;
            };
            // Никогда не следуем симлинкам при обходе.
            if ft.is_symlink() {
                continue;
            }

            dir_parts.push(name);
            let child_rel = dir_parts.join("/");

            if ft.is_dir() {
                if !cur_matcher.is_ignored(&child_rel, true) {
                    let child_matcher = cur_matcher
                        .clone_and_extend(load_gitignore_rules(&self.root_real, dir_parts));
                    let stop = self.walk_dir_recursive(dir_parts, &child_matcher, visit)?;
                    if stop {
                        dir_parts.pop();
                        return Ok(true);
                    }
                }
                dir_parts.pop();
                continue;
            }

            // Пропускаем FIFO, сокеты, устройства: допускаются только обычные файлы.
            if !ft.is_file() {
                dir_parts.pop();
                continue;
            }
            if cur_matcher.is_ignored(&child_rel, false) {
                dir_parts.pop();
                continue;
            }

            let stop = visit(dir_parts, &child_rel)?;
            dir_parts.pop();
            if stop {
                return Ok(true);
            }
        }

        Ok(false)
    }

    /// Обрабатывает операцию `glob_files`.
    pub fn handle_glob_files(
        &self,
        params: GlobFilesParams,
    ) -> Result<GlobFilesResult, AgentError> {
        if params.pattern.trim().is_empty() {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "pattern must not be empty",
            ));
        }
        let max_results = match params.max_results {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_results must be >= 1",
                ));
            }
            Some(v) => (v as usize).min(MAX_GLOB_MAX_RESULTS),
            None => DEFAULT_GLOB_MAX_RESULTS,
        };

        let (start_parts, start_rel) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, true)?;
        let _ = verify_safe_dir(&self.root_real, &start_parts)?;

        let mut files = Vec::new();
        let mut truncated = false;
        let prefix = if start_rel != "." && !start_rel.is_empty() {
            format!("{start_rel}/")
        } else {
            String::new()
        };

        self.walk_workspace_files(&start_parts, |_, rel_path| {
            let rel_to_start = if !prefix.is_empty() {
                rel_path.strip_prefix(&prefix).unwrap_or(rel_path)
            } else {
                rel_path
            };
            if match_glob(&params.pattern, rel_to_start) {
                if files.len() >= max_results {
                    truncated = true;
                    return Ok(true);
                }
                files.push(rel_path.to_string());
            }
            Ok(false)
        })?;

        let total_matched = files.len();
        Ok(GlobFilesResult {
            files,
            total_matched,
            truncated,
        })
    }

    /// Обрабатывает операцию `grep_search`.
    pub fn handle_grep_search(
        &self,
        params: GrepSearchParams,
    ) -> Result<GrepSearchResult, AgentError> {
        if params.pattern.is_empty() {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "pattern must not be empty",
            ));
        }
        // Крейт `regex` использует конечные автоматы линейного времени (устойчив к ReDoS).
        let re = RegexBuilder::new(&params.pattern)
            .case_insensitive(params.case_insensitive)
            .build()
            .map_err(|e| {
                AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    format!("invalid regular expression: {e}"),
                )
            })?;

        let max_results = match params.max_results {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_results must be >= 1",
                ));
            }
            Some(v) => (v as usize).min(MAX_GREP_MAX_RESULTS),
            None => DEFAULT_GREP_MAX_RESULTS,
        };
        let max_file_bytes = match params.max_file_bytes {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_file_bytes must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => DEFAULT_GREP_MAX_FILE_BYTES,
        };

        let (start_parts, start_rel) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, true)?;

        let mut matches = Vec::new();
        let mut truncated = false;

        let search_one_file = |file_parts: &[String],
                               rel_path: &str,
                               matches: &mut Vec<GrepMatch>,
                               truncated: &mut bool|
         -> Result<bool, AgentError> {
            let Ok((mut file, size, _)) = open_regular_for_read(&self.root_real, file_parts) else {
                // Если файл исчез или стал недоступен при обходе каталога, пропускаем.
                return Ok(false);
            };
            if size == 0 || size > max_file_bytes as u64 {
                return Ok(false);
            }

            let mut head = Vec::with_capacity(BINARY_CHECK_BYTES.min(max_file_bytes));
            let head_cap = BINARY_CHECK_BYTES.min(max_file_bytes) as u64;
            if file.by_ref().take(head_cap).read_to_end(&mut head).is_err() {
                return Ok(false);
            }
            // Пропускаем бинарные файлы с NUL-байтом в первых 8 KiB.
            if head.contains(&0u8) {
                return Ok(false);
            }

            let rem_limit = (max_file_bytes.saturating_sub(head.len())) as u64;
            let combined = Cursor::new(head).chain(file.take(rem_limit));
            let mut reader = BufReader::with_capacity(32 * 1024, combined);
            let mut line_no = 0usize;
            let mut line_buf = Vec::new();

            loop {
                line_buf.clear();
                let n = match reader.read_until(b'\n', &mut line_buf) {
                    Ok(n) => n,
                    Err(_) => break,
                };
                if n == 0 {
                    break;
                }
                let hit_eof = line_buf.last() != Some(&b'\n');
                line_no += 1;

                let mut trimmed = line_buf.as_slice();
                if trimmed.ends_with(b"\n") {
                    trimmed = &trimmed[..trimmed.len() - 1];
                }
                if trimmed.ends_with(b"\r") {
                    trimmed = &trimmed[..trimmed.len() - 1];
                }

                if re.is_match(trimmed) {
                    if matches.len() >= max_results {
                        *truncated = true;
                        return Ok(true);
                    }
                    let raw_text = String::from_utf8_lossy(trimmed);
                    let line_text = if raw_text.len() > MAX_MATCHED_LINE_BYTES {
                        format!(
                            "{}...",
                            truncate_utf8_prefix(&raw_text, MAX_MATCHED_LINE_BYTES)
                        )
                    } else {
                        raw_text.into_owned()
                    };
                    matches.push(GrepMatch {
                        path: rel_path.to_string(),
                        line: line_no,
                        text: line_text,
                    });
                }
                if hit_eof {
                    break;
                }
            }
            Ok(false)
        };

        // Проверяем, указывает ли `path` на каталог или на отдельный регулярный файл.
        if let Err(dir_err) = verify_safe_dir(&self.root_real, &start_parts) {
            if dir_err.code == ERR_NOT_A_REGULAR_FILE && !start_parts.is_empty() {
                // Проверяем регулярность и отсутствие симлинков / FIFO через `open_regular_for_read`.
                let _ = open_regular_for_read(&self.root_real, &start_parts)?;
                let _ = search_one_file(&start_parts, &start_rel, &mut matches, &mut truncated)?;
                let total_matches = matches.len();
                return Ok(GrepSearchResult {
                    matches,
                    total_matches,
                    truncated,
                });
            }
            return Err(dir_err);
        }

        let prefix = if start_rel != "." && !start_rel.is_empty() {
            format!("{start_rel}/")
        } else {
            String::new()
        };

        self.walk_workspace_files(&start_parts, |file_parts, rel_path| {
            if !params.glob.is_empty() {
                let rel_to_start = if !prefix.is_empty() {
                    rel_path.strip_prefix(&prefix).unwrap_or(rel_path)
                } else {
                    rel_path
                };
                if !match_grep_glob(&params.glob, rel_to_start) {
                    return Ok(false);
                }
            }
            search_one_file(file_parts, rel_path, &mut matches, &mut truncated)
        })?;

        let total_matches = matches.len();
        Ok(GrepSearchResult {
            matches,
            total_matches,
            truncated,
        })
    }
}
