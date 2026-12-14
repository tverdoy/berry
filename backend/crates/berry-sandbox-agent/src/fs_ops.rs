//! Обработчики файловых RPC-операций: `read_file`, `edit_file`, `write_file`, `delete_file`, `move_file`.

use std::io::{BufRead, BufReader, Read};

use serde::{Deserialize, Serialize};

use crate::agent::Agent;
use crate::fs_safe::{
    atomic_write_regular, delete_regular, move_regular, open_regular_for_read, read_full_regular,
    truncate_utf8_prefix, validate_rel_path,
};
use crate::protocol::{
    AgentError, ERR_EDIT_AMBIGUOUS, ERR_EDIT_NOT_FOUND, ERR_EXEC_FAILED, ERR_FILE_TOO_LARGE,
    ERR_INVALID_ARGUMENTS, deserialize_null_default,
};

/// Число строк по умолчанию для `read_file`.
pub const DEFAULT_READ_LIMIT_LINES: usize = 200;
/// Максимальное число строк для `read_file`.
pub const MAX_READ_LIMIT_LINES: usize = 2000;
/// Лимит байт по умолчанию для `read_file` (100 KiB).
pub const DEFAULT_READ_MAX_BYTES: usize = 100 * 1024;
/// Лимит байт по умолчанию для операций записи и редактирования (1 MiB).
pub const DEFAULT_WRITE_MAX_BYTES: usize = 1024 * 1024;

/// Параметры операции `read_file`.
#[derive(Debug, Deserialize)]
pub struct ReadFileParams {
    /// Путь к файлу относительно рабочей копии.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Номер первой строки (1-based).
    #[serde(default)]
    pub offset_line: Option<i64>,
    /// Максимальное число строк для возврата.
    #[serde(default)]
    pub limit_lines: Option<i64>,
    /// Максимальный размер чтения в байтах.
    #[serde(default)]
    pub max_bytes: Option<i64>,
}

/// Результат операции `read_file`.
#[derive(Debug, Serialize)]
pub struct ReadFileResult {
    /// Нормализованный относительный путь файла.
    pub path: String,
    /// Пронумерованное содержимое диапазона строк.
    pub content: String,
    /// Общее число строк в файле.
    pub total_lines: usize,
    /// Номер первой возвращённой строки (1-based или 0 для пустого файла).
    pub start_line: usize,
    /// Номер последней возвращённой строки (1-based или 0 для пустого файла).
    pub end_line: usize,
    /// Признак усечения вывода по строкам или байтам.
    pub truncated: bool,
}

/// Параметры операции `edit_file`.
#[derive(Debug, Deserialize)]
pub struct EditFileParams {
    /// Путь к редактируемому файлу.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Искомый фрагмент текста (`old_text`).
    #[serde(default)]
    pub old_text: Option<String>,
    /// Заменяющий фрагмент текста (`new_text`).
    #[serde(default)]
    pub new_text: Option<String>,
    /// Алиас `old_string` для совместимости клиентов.
    #[serde(default)]
    pub old_string: Option<String>,
    /// Алиас `new_string` для совместимости клиентов.
    #[serde(default)]
    pub new_string: Option<String>,
    /// Заменить все вхождения вместо требования уникальности.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub replace_all: bool,
    /// Максимальный допустимый размер файла в байтах.
    #[serde(default)]
    pub max_bytes: Option<i64>,
}

/// Результат операции `edit_file`.
#[derive(Debug, Serialize)]
pub struct EditFileResult {
    /// Нормализованный относительный путь файла.
    pub path: String,
    /// Количество выполненных замен.
    pub replacements: usize,
    /// Число записанных байт.
    pub bytes_written: usize,
}

/// Параметры операции `write_file`.
#[derive(Debug, Deserialize)]
pub struct WriteFileParams {
    /// Путь к записываемому файлу.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
    /// Содержимое файла.
    #[serde(default)]
    pub content: Option<String>,
    /// Максимальный допустимый размер содержимого в байтах.
    #[serde(default)]
    pub max_bytes: Option<i64>,
}

/// Результат операции `write_file`.
#[derive(Debug, Serialize)]
pub struct WriteFileResult {
    /// Нормализованный относительный путь файла.
    pub path: String,
    /// Число записанных байт.
    pub bytes_written: usize,
}

/// Параметры операции `delete_file`.
#[derive(Debug, Deserialize)]
pub struct DeleteFileParams {
    /// Путь к удаляемому файлу.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub path: String,
}

/// Результат операции `delete_file`.
#[derive(Debug, Serialize)]
pub struct DeleteFileResult {
    /// Нормализованный относительный путь файла.
    pub path: String,
    /// Признак удаления.
    pub deleted: bool,
}

/// Параметры операции `move_file`.
#[derive(Debug, Deserialize)]
pub struct MoveFileParams {
    /// Исходный путь файла.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub src: String,
    /// Целевой путь файла.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub dst: String,
}

/// Результат операции `move_file`.
#[derive(Debug, Serialize)]
pub struct MoveFileResult {
    /// Нормализованный исходный путь.
    pub src: String,
    /// Нормализованный целевой путь.
    pub dst: String,
    /// Признак успешного перемещения.
    pub moved: bool,
}

impl Agent {
    /// Обрабатывает операцию `read_file`.
    pub fn handle_read_file(&self, params: ReadFileParams) -> Result<ReadFileResult, AgentError> {
        let (parts, rel_path) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, false)?;

        let range_specified = params.offset_line.is_some() || params.limit_lines.is_some();
        let offset_line = match params.offset_line {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "offset_line must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => 1,
        };
        let limit_lines = match params.limit_lines {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "limit_lines must be >= 1",
                ));
            }
            Some(v) => (v as usize).min(MAX_READ_LIMIT_LINES),
            None => DEFAULT_READ_LIMIT_LINES,
        };
        let max_bytes = match params.max_bytes {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_bytes must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => DEFAULT_READ_MAX_BYTES,
        };

        let (file, size, _) = open_regular_for_read(&self.root_real, &parts)?;

        if !range_specified && size > max_bytes as u64 {
            return Err(AgentError::new(
                ERR_FILE_TOO_LARGE,
                format!(
                    "file is too large ({size} bytes > {max_bytes} bytes limit); specify offset_line and limit_lines to read a line range"
                ),
            ));
        }

        if size == 0 {
            return Ok(ReadFileResult {
                path: rel_path,
                content: String::new(),
                total_lines: 0,
                start_line: 0,
                end_line: 0,
                truncated: false,
            });
        }

        let mut reader = BufReader::with_capacity(32 * 1024, file);
        let mut out = String::new();
        let mut total_lines = 0usize;
        let mut start_line = 0usize;
        let mut end_line = 0usize;
        let mut collected_bytes = 0usize;
        let mut byte_truncated = false;
        let target_end = offset_line.saturating_add(limit_lines).saturating_sub(1);
        let mut line_buf = Vec::new();

        loop {
            line_buf.clear();
            let n = reader
                .read_until(b'\n', &mut line_buf)
                .map_err(|e| AgentError::new(ERR_EXEC_FAILED, format!("read failed: {e}")))?;
            if n == 0 {
                break;
            }
            let hit_eof = line_buf.last() != Some(&b'\n');

            total_lines += 1;
            if !byte_truncated && total_lines >= offset_line && total_lines <= target_end {
                let mut slice = line_buf.as_slice();
                if slice.ends_with(b"\n") {
                    slice = &slice[..slice.len() - 1];
                }
                if slice.ends_with(b"\r") {
                    slice = &slice[..slice.len() - 1];
                }
                let line_str = String::from_utf8_lossy(slice);
                let prefix = format!("{total_lines}: ");
                let sep_len = usize::from(!out.is_empty());
                let needed = sep_len + prefix.len() + line_str.len();
                if collected_bytes + needed > max_bytes {
                    if out.is_empty() {
                        // Даже первая строка длиннее max_bytes: аккуратно обрезаем по границе UTF-8.
                        let budget = max_bytes.saturating_sub(prefix.len());
                        let clipped = truncate_utf8_prefix(&line_str, budget);
                        out.push_str(&prefix);
                        out.push_str(clipped);
                        start_line = total_lines;
                        end_line = total_lines;
                        collected_bytes = out.len();
                    }
                    byte_truncated = true;
                } else {
                    if !out.is_empty() {
                        out.push('\n');
                    }
                    out.push_str(&prefix);
                    out.push_str(&line_str);
                    if start_line == 0 {
                        start_line = total_lines;
                    }
                    end_line = total_lines;
                    collected_bytes += needed;
                }
            }

            if hit_eof {
                break;
            }
            if byte_truncated || total_lines >= target_end {
                let rem = count_remaining_lines(&mut reader)
                    .map_err(|e| AgentError::new(ERR_EXEC_FAILED, format!("read failed: {e}")))?;
                total_lines += rem;
                break;
            }
        }

        let truncated = byte_truncated || (end_line > 0 && end_line < total_lines);
        if start_line == 0 && offset_line <= total_lines {
            start_line = offset_line;
        }

        Ok(ReadFileResult {
            path: rel_path,
            content: out,
            total_lines,
            start_line,
            end_line,
            truncated,
        })
    }

    /// Обрабатывает операцию `edit_file`.
    pub fn handle_edit_file(&self, params: EditFileParams) -> Result<EditFileResult, AgentError> {
        let (parts, rel_path) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, false)?;

        let old_opt = params.old_text.or(params.old_string);
        let new_opt = params.new_text.or(params.new_string);

        let old_text = match old_opt {
            Some(s) if !s.is_empty() => s,
            _ => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "old_text must not be empty",
                ));
            }
        };
        let Some(new_text) = new_opt else {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "new_text is required",
            ));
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

        let (data, mode) = read_full_regular(&self.root_real, &parts, max_bytes)?;
        let old_bytes = old_text.as_bytes();
        let new_bytes = new_text.as_bytes();

        let count = count_bytes_non_overlapping(&data, old_bytes);
        if count == 0 {
            return Err(AgentError::new(
                ERR_EDIT_NOT_FOUND,
                format!("old_text was not found in {rel_path}"),
            ));
        }
        if count > 1 && !params.replace_all {
            return Err(AgentError::new(
                ERR_EDIT_AMBIGUOUS,
                format!(
                    "old_text matched {count} times in {rel_path}; provide more context or set replace_all=true"
                ),
            ));
        }

        let (updated, replacements) = if params.replace_all {
            (
                replace_bytes(&data, old_bytes, new_bytes, usize::MAX),
                count,
            )
        } else {
            (replace_bytes(&data, old_bytes, new_bytes, 1), 1)
        };

        if updated.len() > max_bytes {
            return Err(AgentError::new(
                ERR_FILE_TOO_LARGE,
                format!(
                    "edited file size {} exceeds limit {max_bytes} bytes",
                    updated.len()
                ),
            ));
        }

        atomic_write_regular(&self.root_real, &parts, &updated, false, mode)?;

        Ok(EditFileResult {
            path: rel_path,
            replacements,
            bytes_written: updated.len(),
        })
    }

    /// Обрабатывает операцию `write_file`.
    pub fn handle_write_file(
        &self,
        params: WriteFileParams,
    ) -> Result<WriteFileResult, AgentError> {
        let (parts, rel_path) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, false)?;
        let Some(content) = params.content else {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "content is required",
            ));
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

        let data = content.as_bytes();
        if data.len() > max_bytes {
            return Err(AgentError::new(
                ERR_FILE_TOO_LARGE,
                format!(
                    "content size {} exceeds limit {max_bytes} bytes",
                    data.len()
                ),
            ));
        }

        atomic_write_regular(&self.root_real, &parts, data, true, 0)?;

        Ok(WriteFileResult {
            path: rel_path,
            bytes_written: data.len(),
        })
    }

    /// Обрабатывает операцию `delete_file`.
    pub fn handle_delete_file(
        &self,
        params: DeleteFileParams,
    ) -> Result<DeleteFileResult, AgentError> {
        let (parts, rel_path) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.path, false)?;
        delete_regular(&self.root_real, &parts)?;
        Ok(DeleteFileResult {
            path: rel_path,
            deleted: true,
        })
    }

    /// Обрабатывает операцию `move_file`.
    pub fn handle_move_file(&self, params: MoveFileParams) -> Result<MoveFileResult, AgentError> {
        let (src_parts, src_rel) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.src, false)?;
        let (dst_parts, dst_rel) =
            validate_rel_path(&self.root_orig, &self.root_real, &params.dst, false)?;
        move_regular(&self.root_real, &src_parts, &dst_parts)?;
        Ok(MoveFileResult {
            src: src_rel,
            dst: dst_rel,
            moved: true,
        })
    }
}

/// Быстро подсчитывает оставшиеся строки в потоке после прочитанного окна.
fn count_remaining_lines<R: Read>(reader: &mut R) -> std::io::Result<usize> {
    let mut buf = [0u8; 32 * 1024];
    let mut lines = 0usize;
    let mut last_byte = 0u8;
    let mut saw_any = false;
    loop {
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        saw_any = true;
        let chunk = &buf[..n];
        lines += chunk.iter().filter(|&&b| b == b'\n').count();
        last_byte = chunk[n - 1];
    }
    if saw_any && last_byte != b'\n' {
        lines += 1;
    }
    Ok(lines)
}

fn count_bytes_non_overlapping(haystack: &[u8], needle: &[u8]) -> usize {
    if needle.is_empty() || needle.len() > haystack.len() {
        return 0;
    }
    let mut count = 0usize;
    let mut i = 0usize;
    let limit = haystack.len() - needle.len();
    while i <= limit {
        if &haystack[i..i + needle.len()] == needle {
            count += 1;
            i += needle.len();
        } else {
            i += 1;
        }
    }
    count
}

fn replace_bytes(haystack: &[u8], needle: &[u8], replacement: &[u8], max_repl: usize) -> Vec<u8> {
    if needle.is_empty() || needle.len() > haystack.len() || max_repl == 0 {
        return haystack.to_vec();
    }
    let mut out = Vec::with_capacity(haystack.len());
    let mut i = 0usize;
    let mut replaced = 0usize;
    let limit = haystack.len() - needle.len();
    while i <= limit && replaced < max_repl {
        if &haystack[i..i + needle.len()] == needle {
            out.extend_from_slice(replacement);
            i += needle.len();
            replaced += 1;
        } else {
            out.push(haystack[i]);
            i += 1;
        }
    }
    out.extend_from_slice(&haystack[i..]);
    out
}
