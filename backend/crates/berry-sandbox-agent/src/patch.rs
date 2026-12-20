//! Двухфазный парсер и планировщик unified diff для операции `apply_patch`.
//!
//! Фаза 1 полностью проверяет все пути, читает исходные файлы и вычисляет итоговые
//! буферы в памяти (с нечётким поиском ханков в окне ±50 строк). Фаза 2 применяет
//! проверенные изменения атомарно через временный файл и `renameat`.

use serde::{Deserialize, Serialize};

use crate::agent::Agent;
use crate::fs_ops::DEFAULT_WRITE_MAX_BYTES;
use crate::fs_safe::{atomic_write_regular, delete_regular, read_full_regular, validate_rel_path};
use crate::protocol::{AgentError, ERR_FILE_TOO_LARGE, ERR_INVALID_ARGUMENTS, ERR_PATCH_FAILED};

/// Параметры операции `apply_patch`.
#[derive(Debug, Deserialize)]
pub struct ApplyPatchParams {
    /// Unified diff в поле `patch`.
    #[serde(default)]
    pub patch: Option<String>,
    /// Алиас `diff` для совместимости клиентов.
    #[serde(default)]
    pub diff: Option<String>,
    /// Максимальный допустимый размер каждого затрагиваемого файла в байтах.
    #[serde(default)]
    pub max_bytes: Option<i64>,
}

/// Результат операции `apply_patch`.
#[derive(Debug, Serialize)]
pub struct ApplyPatchResult {
    /// Все затронутые относительные пути.
    pub files: Vec<String>,
    /// Созданные файлы.
    pub created: Vec<String>,
    /// Изменённые файлы.
    pub modified: Vec<String>,
    /// Удалённые файлы.
    pub deleted: Vec<String>,
}

#[derive(Debug, Clone)]
struct DiffHunkLine {
    op: u8, // b' ', b'-', b'+'
    text: String,
}

#[derive(Debug, Clone)]
struct DiffHunk {
    old_start: usize,
    old_count: usize,
    new_count: usize,
    lines: Vec<DiffHunkLine>,
    old_no_newline: bool,
    new_no_newline: bool,
}

#[derive(Debug, Clone)]
struct FileDiff {
    old_path: String,
    new_path: String,
    has_diff_git_hdr: bool,
    hunks: Vec<DiffHunk>,
}

enum PatchOpKind {
    Create,
    Modify,
    Delete,
}

struct PlannedPatchOp {
    rel_path: String,
    parts: Vec<String>,
    kind: PatchOpKind,
    data: Vec<u8>,
    mode: u32,
}

impl Agent {
    /// Обрабатывает операцию `apply_patch`.
    pub fn handle_apply_patch(
        &self,
        params: ApplyPatchParams,
    ) -> Result<ApplyPatchResult, AgentError> {
        let patch_opt = params.patch.or(params.diff);
        let patch_text = match patch_opt {
            Some(s) if !s.trim().is_empty() => s,
            _ => {
                return Err(AgentError::new(ERR_PATCH_FAILED, "patch must not be empty"));
            }
        };
        let max_bytes = match params.max_bytes {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_bytes must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => DEFAULT_WRITE_MAX_BYTES,
        };

        let diffs = parse_unified_diff(&patch_text)?;
        if diffs.is_empty() {
            return Err(AgentError::new(
                ERR_PATCH_FAILED,
                "no file diffs found in patch",
            ));
        }

        // Фаза 1: проверяем все пути и рассчитываем все изменения в памяти до любой записи на диск.
        let mut ops = Vec::with_capacity(diffs.len());
        for fd in &diffs {
            ops.push(self.plan_file_diff(fd, max_bytes)?);
        }

        // Фаза 2: применяем проверенные операции на диск.
        let mut files = Vec::with_capacity(ops.len());
        let mut created = Vec::new();
        let mut modified = Vec::new();
        let mut deleted = Vec::new();

        for op in ops {
            match op.kind {
                PatchOpKind::Create => {
                    atomic_write_regular(&self.root_real, &op.parts, &op.data, true, 0o644)?;
                    created.push(op.rel_path.clone());
                }
                PatchOpKind::Modify => {
                    atomic_write_regular(&self.root_real, &op.parts, &op.data, false, op.mode)?;
                    modified.push(op.rel_path.clone());
                }
                PatchOpKind::Delete => {
                    delete_regular(&self.root_real, &op.parts)?;
                    deleted.push(op.rel_path.clone());
                }
            }
            files.push(op.rel_path);
        }

        Ok(ApplyPatchResult {
            files,
            created,
            modified,
            deleted,
        })
    }

    fn plan_file_diff(
        &self,
        fd: &FileDiff,
        max_bytes: usize,
    ) -> Result<PlannedPatchOp, AgentError> {
        let (old_path, new_path) =
            normalize_diff_paths(&fd.old_path, &fd.new_path, fd.has_diff_git_hdr);
        let is_create = old_path == "/dev/null";
        let is_delete = new_path == "/dev/null";

        if is_create && is_delete {
            return Err(AgentError::new(
                ERR_PATCH_FAILED,
                "invalid diff with both old and new paths /dev/null",
            ));
        }

        if is_create {
            let (parts, rel_path) =
                validate_rel_path(&self.root_orig, &self.root_real, &new_path, false)?;
            let updated = apply_hunks_to_lines(&[], true, &fd.hunks, &rel_path, true)?;
            if updated.len() > max_bytes {
                return Err(AgentError::new(
                    ERR_FILE_TOO_LARGE,
                    format!("patched file {rel_path} exceeds limit {max_bytes} bytes"),
                ));
            }
            return Ok(PlannedPatchOp {
                rel_path,
                parts,
                kind: PatchOpKind::Create,
                data: updated,
                mode: 0o644,
            });
        }

        if is_delete {
            let (parts, rel_path) =
                validate_rel_path(&self.root_orig, &self.root_real, &old_path, false)?;
            let (data, _) = read_full_regular(&self.root_real, &parts, max_bytes)?;
            let text = String::from_utf8_lossy(&data);
            let (orig_lines, has_nl) = split_file_lines(&text);
            if !fd.hunks.is_empty() {
                let res = apply_hunks_to_lines(&orig_lines, has_nl, &fd.hunks, &rel_path, false)?;
                if !res.is_empty() {
                    return Err(AgentError::new(
                        ERR_PATCH_FAILED,
                        format!("delete patch did not remove all content of {rel_path}"),
                    ));
                }
            }
            return Ok(PlannedPatchOp {
                rel_path,
                parts,
                kind: PatchOpKind::Delete,
                data: Vec::new(),
                mode: 0,
            });
        }

        // Модификация существующего файла: проверяем оба пути на выход за workspace.
        let _ = validate_rel_path(&self.root_orig, &self.root_real, &old_path, false)?;
        let (parts, rel_path) =
            validate_rel_path(&self.root_orig, &self.root_real, &new_path, false)?;
        let (data, mode) = read_full_regular(&self.root_real, &parts, max_bytes)?;
        let text = String::from_utf8_lossy(&data);
        let (orig_lines, has_nl) = split_file_lines(&text);
        let updated = apply_hunks_to_lines(&orig_lines, has_nl, &fd.hunks, &rel_path, false)?;
        if updated.len() > max_bytes {
            return Err(AgentError::new(
                ERR_FILE_TOO_LARGE,
                format!("patched file {rel_path} exceeds limit {max_bytes} bytes"),
            ));
        }
        Ok(PlannedPatchOp {
            rel_path,
            parts,
            kind: PatchOpKind::Modify,
            data: updated,
            mode,
        })
    }
}

fn normalize_diff_paths(
    old_path: &str,
    new_path: &str,
    has_diff_git_hdr: bool,
) -> (String, String) {
    let old_is_null = old_path == "/dev/null";
    let new_is_null = new_path == "/dev/null";
    let strip_ab = has_diff_git_hdr
        || ((old_is_null || old_path.starts_with("a/"))
            && (new_is_null || new_path.starts_with("b/")));
    let mut old_out = old_path;
    let mut new_out = new_path;
    if strip_ab {
        if !old_is_null {
            if let Some(stripped) = old_out.strip_prefix("a/") {
                old_out = stripped;
            }
        }
        if !new_is_null {
            if let Some(stripped) = new_out.strip_prefix("b/") {
                new_out = stripped;
            }
        }
    }
    (old_out.to_string(), new_out.to_string())
}

fn parse_diff_header_path(rest: &str) -> String {
    let mut s = rest.trim();
    // Убираем необязательный timestamp после табуляции (формат GNU diff -u).
    if let Some(idx) = s.find('\t') {
        s = &s[..idx];
    }
    s = s.trim();
    if s.len() >= 2 && s.starts_with('"') && s.ends_with('"') {
        if let Some(unquoted) = unquote_diff_path(&s[1..s.len() - 1]) {
            return unquoted;
        }
    }
    s.to_string()
}

fn unquote_diff_path(inner: &str) -> Option<String> {
    let bytes = inner.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] != b'\\' {
            out.push(bytes[i]);
            i += 1;
            continue;
        }
        i += 1;
        if i >= bytes.len() {
            return None;
        }
        match bytes[i] {
            b'"' => {
                out.push(b'"');
                i += 1;
            }
            b'\\' => {
                out.push(b'\\');
                i += 1;
            }
            b'n' => {
                out.push(b'\n');
                i += 1;
            }
            b'r' => {
                out.push(b'\r');
                i += 1;
            }
            b't' => {
                out.push(b'\t');
                i += 1;
            }
            b'a' => {
                out.push(0x07);
                i += 1;
            }
            b'b' => {
                out.push(0x08);
                i += 1;
            }
            b'f' => {
                out.push(0x0c);
                i += 1;
            }
            b'v' => {
                out.push(0x0b);
                i += 1;
            }
            b'0'..=b'7' => {
                if i + 2 >= bytes.len() {
                    return None;
                }
                let mut val: u16 = 0;
                for &d in &bytes[i..i + 3] {
                    if !(b'0'..=b'7').contains(&d) {
                        return None;
                    }
                    val = val * 8 + u16::from(d - b'0');
                }
                if val > 255 {
                    return None;
                }
                out.push(val as u8);
                i += 3;
            }
            b'x' => {
                if i + 2 >= bytes.len() {
                    return None;
                }
                let hex_str = std::str::from_utf8(&bytes[i + 1..i + 3]).ok()?;
                let val = u8::from_str_radix(hex_str, 16).ok()?;
                out.push(val);
                i += 3;
            }
            _ => return None,
        }
    }
    String::from_utf8(out).ok()
}

fn parse_unified_diff(raw: &str) -> Result<Vec<FileDiff>, AgentError> {
    let normalized = raw.replace("\r\n", "\n");
    let lines: Vec<&str> = normalized.split('\n').collect();
    let mut diffs = Vec::new();
    let mut i = 0usize;

    while i < lines.len() {
        let mut line = lines[i];
        let mut has_diff_git = false;
        if line.starts_with("diff --git ") {
            has_diff_git = true;
            i += 1;
            while i < lines.len()
                && !lines[i].starts_with("--- ")
                && !lines[i].starts_with("diff --git ")
            {
                i += 1;
            }
            if i >= lines.len() || lines[i].starts_with("diff --git ") {
                continue;
            }
            line = lines[i];
        }

        let Some(old_rest) = line.strip_prefix("--- ") else {
            i += 1;
            continue;
        };
        let old_path = parse_diff_header_path(old_rest);
        i += 1;
        let Some(new_rest) = lines.get(i).and_then(|l| l.strip_prefix("+++ ")) else {
            return Err(AgentError::new(
                ERR_PATCH_FAILED,
                format!("expected +++ header after --- {old_path}"),
            ));
        };
        let new_path = parse_diff_header_path(new_rest);
        i += 1;

        let mut fd = FileDiff {
            old_path,
            new_path,
            has_diff_git_hdr: has_diff_git,
            hunks: Vec::new(),
        };

        while i < lines.len() {
            if lines[i].starts_with("diff --git ") || lines[i].starts_with("--- ") {
                break;
            }
            if !lines[i].starts_with("@@ ") {
                i += 1;
                continue;
            }
            let (hunk, next_idx) = parse_hunk(&lines, i)?;
            fd.hunks.push(hunk);
            i = next_idx;
        }

        if fd.hunks.is_empty() && fd.old_path != "/dev/null" && fd.new_path != "/dev/null" {
            return Err(AgentError::new(
                ERR_PATCH_FAILED,
                format!("file diff for {} contains no hunks", fd.new_path),
            ));
        }
        diffs.push(fd);
    }

    Ok(diffs)
}

fn parse_hunk(lines: &[&str], start_idx: usize) -> Result<(DiffHunk, usize), AgentError> {
    let hdr = lines[start_idx];
    let (old_start, old_count, _new_start, new_count) = parse_hunk_header(hdr)?;
    let mut h = DiffHunk {
        old_start,
        old_count,
        new_count,
        lines: Vec::new(),
        old_no_newline: false,
        new_no_newline: false,
    };

    let mut i = start_idx + 1;
    let mut old_seen = 0usize;
    let mut new_seen = 0usize;
    let mut last_op: u8 = 0;

    while i < lines.len() {
        let line = lines[i];
        if old_seen >= h.old_count && new_seen >= h.new_count {
            // Проверяем хвостовой маркер "\ No newline at end of file".
            if line.starts_with("\\ ") {
                if last_op == b'-' || last_op == b' ' {
                    h.old_no_newline = true;
                }
                if last_op == b'+' || last_op == b' ' {
                    h.new_no_newline = true;
                }
                i += 1;
                continue;
            }
            break;
        }
        if line.starts_with("diff --git ") || line.starts_with("@@ ") {
            break;
        }
        if line.starts_with("\\ ") {
            if last_op == b'-' || last_op == b' ' {
                h.old_no_newline = true;
            }
            if last_op == b'+' || last_op == b' ' {
                h.new_no_newline = true;
            }
            i += 1;
            continue;
        }
        if line.is_empty() {
            // Пустая строка внутри ханка допускается как контекстная строка без пробела.
            if old_seen < h.old_count && new_seen < h.new_count {
                h.lines.push(DiffHunkLine {
                    op: b' ',
                    text: String::new(),
                });
                old_seen += 1;
                new_seen += 1;
                last_op = b' ';
                i += 1;
                continue;
            }
            break;
        }

        let first = line.as_bytes()[0];
        let body = &line[1..];
        match first {
            b' ' => {
                h.lines.push(DiffHunkLine {
                    op: b' ',
                    text: body.to_string(),
                });
                old_seen += 1;
                new_seen += 1;
                last_op = b' ';
            }
            b'-' => {
                h.lines.push(DiffHunkLine {
                    op: b'-',
                    text: body.to_string(),
                });
                old_seen += 1;
                last_op = b'-';
            }
            b'+' => {
                h.lines.push(DiffHunkLine {
                    op: b'+',
                    text: body.to_string(),
                });
                new_seen += 1;
                last_op = b'+';
            }
            _ => {
                return Err(AgentError::new(
                    ERR_PATCH_FAILED,
                    format!("unexpected line in hunk: {line:?}"),
                ));
            }
        }
        i += 1;
    }

    if old_seen != h.old_count || new_seen != h.new_count {
        return Err(AgentError::new(
            ERR_PATCH_FAILED,
            format!(
                "hunk line counts mismatch: expected -{}/+{}, got -{old_seen}/+{new_seen}",
                h.old_count, h.new_count
            ),
        ));
    }

    Ok((h, i))
}

fn parse_hunk_header(hdr: &str) -> Result<(usize, usize, usize, usize), AgentError> {
    // Формат: @@ -a[,b] +c[,d] @@[ optional]
    let rest = hdr.strip_prefix("@@ ").unwrap_or(hdr);
    let Some(end_idx) = rest.find(" @@") else {
        return Err(AgentError::new(
            ERR_PATCH_FAILED,
            format!("malformed hunk header: {hdr}"),
        ));
    };
    let spec = rest[..end_idx].trim();
    let fields: Vec<&str> = spec.split_whitespace().collect();
    if fields.len() != 2 {
        return Err(AgentError::new(
            ERR_PATCH_FAILED,
            format!("malformed hunk range: {hdr}"),
        ));
    }
    let (Some(old_spec), Some(new_spec)) =
        (fields[0].strip_prefix('-'), fields[1].strip_prefix('+'))
    else {
        return Err(AgentError::new(
            ERR_PATCH_FAILED,
            format!("malformed hunk range: {hdr}"),
        ));
    };
    let (old_start, old_count) = parse_range(old_spec).map_err(|e| {
        AgentError::new(ERR_PATCH_FAILED, format!("invalid old range in {hdr}: {e}"))
    })?;
    let (new_start, new_count) = parse_range(new_spec).map_err(|e| {
        AgentError::new(ERR_PATCH_FAILED, format!("invalid new range in {hdr}: {e}"))
    })?;
    Ok((old_start, old_count, new_start, new_count))
}

fn parse_range(s: &str) -> Result<(usize, usize), String> {
    if let Some((start_s, count_s)) = s.split_once(',') {
        let start = start_s
            .parse::<usize>()
            .map_err(|_| format!("bad start {s:?}"))?;
        let count = count_s
            .parse::<usize>()
            .map_err(|_| format!("bad count {s:?}"))?;
        Ok((start, count))
    } else {
        let start = s.parse::<usize>().map_err(|_| format!("bad start {s:?}"))?;
        Ok((start, 1))
    }
}

fn split_file_lines(content: &str) -> (Vec<String>, bool) {
    if content.is_empty() {
        return (Vec::new(), true);
    }
    let has_nl = content.ends_with('\n');
    let trimmed = content.strip_suffix('\n').unwrap_or(content);
    let lines = trimmed.split('\n').map(str::to_string).collect();
    (lines, has_nl)
}

fn apply_hunks_to_lines(
    orig: &[String],
    orig_has_nl: bool,
    hunks: &[DiffHunk],
    rel_path: &str,
    is_create: bool,
) -> Result<Vec<u8>, AgentError> {
    let mut lines: Vec<String> = orig.to_vec();
    let mut has_nl = orig_has_nl;
    let mut offset: isize = 0;

    for (hi, h) in hunks.iter().enumerate() {
        let mut old_chunk: Vec<&str> = Vec::new();
        let mut new_chunk: Vec<String> = Vec::new();
        for hl in &h.lines {
            match hl.op {
                b' ' => {
                    old_chunk.push(&hl.text);
                    new_chunk.push(hl.text.clone());
                }
                b'-' => {
                    old_chunk.push(&hl.text);
                }
                b'+' => {
                    new_chunk.push(hl.text.clone());
                }
                _ => {}
            }
        }

        let pos = if old_chunk.is_empty() {
            let raw_pos = if h.old_start == 0 {
                0isize
            } else {
                h.old_start as isize + offset
            };
            raw_pos.clamp(0, lines.len() as isize) as usize
        } else {
            let expected = (h.old_start as isize - 1 + offset).max(0) as usize;
            let Some(matched_pos) = find_hunk_position(&lines, &old_chunk, expected) else {
                return Err(AgentError::new(
                    ERR_PATCH_FAILED,
                    format!(
                        "hunk #{} failed to apply to {rel_path} at line {}",
                        hi + 1,
                        h.old_start
                    ),
                ));
            };
            matched_pos
        };

        let old_len = old_chunk.len();
        let new_len = new_chunk.len();
        lines.splice(pos..pos + old_len, new_chunk);
        offset += new_len as isize - old_len as isize;

        if hi + 1 == hunks.len() {
            if h.new_no_newline {
                has_nl = false;
            } else if (is_create || pos + new_len == lines.len())
                && ((h.old_no_newline && !h.new_no_newline) || is_create)
            {
                has_nl = true;
            }
        }
    }

    if lines.is_empty() {
        return Ok(Vec::new());
    }
    let mut out = lines.join("\n");
    if has_nl {
        out.push('\n');
    }
    Ok(out.into_bytes())
}

fn find_hunk_position(lines: &[String], old_chunk: &[&str], expected: usize) -> Option<usize> {
    if match_slice_at(lines, old_chunk, expected) {
        return Some(expected);
    }
    // Нечёткий поиск в окне ±50 строк при условии единственного совпадения.
    const MAX_DRIFT: usize = 50;
    let mut found: Option<usize> = None;
    for d in 1..=MAX_DRIFT {
        if let Some(pos) = expected.checked_sub(d) {
            if match_slice_at(lines, old_chunk, pos) {
                if found.is_some() {
                    return None;
                }
                found = Some(pos);
            }
        }
        if let Some(pos) = expected.checked_add(d) {
            if pos + old_chunk.len() <= lines.len() && match_slice_at(lines, old_chunk, pos) {
                if found.is_some() {
                    return None;
                }
                found = Some(pos);
            }
        }
    }
    found
}

fn match_slice_at(lines: &[String], needle: &[&str], pos: usize) -> bool {
    if pos + needle.len() > lines.len() {
        return false;
    }
    for (i, &want) in needle.iter().enumerate() {
        if lines[pos + i] != want {
            return false;
        }
    }
    true
}
