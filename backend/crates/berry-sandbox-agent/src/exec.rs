//! Исполнение команд `shell_exec` с отдельной группой процессов, head+tail буфером и стримингом.

use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::os::unix::process::{CommandExt, ExitStatusExt};

use serde::{Deserialize, Serialize};

use crate::agent::{Agent, CancelToken};
use crate::fs_safe::{kill_process_group, validate_rel_path, verify_safe_dir};
use crate::protocol::{
    AgentError, ERR_EXEC_FAILED, ERR_INVALID_ARGUMENTS, JsonLineWriter, deserialize_null_default,
};

/// Таймаут `shell_exec` по умолчанию (60 секунд).
pub const DEFAULT_EXEC_TIMEOUT_SECONDS: f64 = 60.0;
/// Минимальный допустимый таймаут `shell_exec` (1 секунда).
pub const MIN_EXEC_TIMEOUT_SECONDS: f64 = 1.0;
/// Максимальный допустимый таймаут `shell_exec` (600 секунд).
pub const MAX_EXEC_TIMEOUT_SECONDS: f64 = 600.0;
/// Лимит сохранённого вывода на каждый поток (stdout/stderr) по умолчанию (64 KiB).
pub const DEFAULT_EXEC_MAX_OUTPUT_BYTES: usize = 65536;
/// Размер буфера чтения чанка pipe для `shell_exec` (16 KiB).
pub const EXEC_CHUNK_READ_SIZE: usize = 16 * 1024;
/// Минимальный потолок объёма потокового стриминга (512 KiB).
pub const MIN_STREAM_CAP_BYTES: usize = 512 * 1024;

/// Параметры операции `shell_exec`.
#[derive(Debug, Deserialize)]
pub struct ShellExecParams {
    /// Команда, передаваемая в `sh -c`.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub command: String,
    /// Необязательный рабочий каталог внутри рабочей копии.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub cwd: String,
    /// Таймаут выполнения в секундах (от 1 до 600).
    #[serde(default)]
    pub timeout_seconds: Option<f64>,
    /// Максимальный размер сохранённого вывода (в байтах на поток).
    #[serde(default)]
    pub max_output_bytes: Option<i64>,
    /// Включить отправку промежуточных событий `chunk` в stdout агента.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub stream: bool,
}

/// Результат операции `shell_exec`.
#[derive(Debug, Serialize)]
pub struct ShellExecResult {
    /// Код возврата процесса (`124` при таймауте, `128 + sig` при сигнале).
    pub exit_code: i32,
    /// Итоговый текст stdout (с head+tail усечением при превышении лимита).
    pub stdout: String,
    /// Итоговый текст stderr (с head+tail усечением при превышении лимита).
    pub stderr: String,
    /// Признак усечения stdout или stderr.
    pub truncated: bool,
    /// Суммарное количество пропущенных байт по обоим потокам.
    pub omitted_bytes: usize,
    /// Признак принудительного завершения по таймауту.
    pub timed_out: bool,
    /// Длительность выполнения команды в миллисекундах.
    pub duration_ms: i64,
}

/// Буфер фиксированной памяти `O(limit)`, сохраняющий первые 40% и последние 60% вывода.
#[derive(Debug)]
pub struct HeadTailBuffer {
    limit: usize,
    head_cap: usize,
    tail_cap: usize,
    total: usize,
    head: Vec<u8>,
    tail: Vec<u8>,
    tail_pos: usize,
    tail_full: bool,
}

impl HeadTailBuffer {
    /// Создаёт новый head+tail буфер с заданным лимитом (если `limit == 0`, берётся 64 KiB).
    pub fn new(limit: usize) -> Self {
        let limit = if limit == 0 {
            DEFAULT_EXEC_MAX_OUTPUT_BYTES
        } else {
            limit
        };
        let head_cap = limit * 40 / 100;
        let tail_cap = limit - head_cap;
        Self {
            limit,
            head_cap,
            tail_cap,
            total: 0,
            head: Vec::new(),
            tail: Vec::new(),
            tail_pos: 0,
            tail_full: false,
        }
    }

    /// Дописывает очередной фрагмент байт в head и кольцевой буфер tail.
    pub fn write(&mut self, mut p: &[u8]) {
        if p.is_empty() {
            return;
        }
        self.total = self.total.saturating_add(p.len());

        if self.head.len() < self.head_cap {
            let need = self.head_cap - self.head.len();
            if p.len() <= need {
                self.head.extend_from_slice(p);
                return;
            }
            self.head.extend_from_slice(&p[..need]);
            p = &p[need..];
        }

        if self.tail_cap == 0 || p.is_empty() {
            return;
        }

        if p.len() >= self.tail_cap {
            self.tail.clear();
            self.tail.extend_from_slice(&p[p.len() - self.tail_cap..]);
            self.tail_pos = 0;
            self.tail_full = true;
            return;
        }

        if !self.tail_full {
            let free = self.tail_cap - self.tail.len();
            if p.len() <= free {
                self.tail.extend_from_slice(p);
                if self.tail.len() == self.tail_cap {
                    self.tail_full = true;
                    self.tail_pos = 0;
                }
                return;
            }
            self.tail.extend_from_slice(&p[..free]);
            self.tail_full = true;
            self.tail_pos = 0;
            p = &p[free..];
        }

        // Запись в кольцевой буфер хвоста.
        let first = self.tail_cap - self.tail_pos;
        if p.len() <= first {
            self.tail[self.tail_pos..self.tail_pos + p.len()].copy_from_slice(p);
            self.tail_pos = (self.tail_pos + p.len()) % self.tail_cap;
            return;
        }
        self.tail[self.tail_pos..].copy_from_slice(&p[..first]);
        let rem = &p[first..];
        self.tail[..rem.len()].copy_from_slice(rem);
        self.tail_pos = rem.len();
    }

    fn ordered_tail(&self) -> Vec<u8> {
        if !self.tail_full {
            return self.tail.clone();
        }
        let mut out = Vec::with_capacity(self.tail_cap);
        out.extend_from_slice(&self.tail[self.tail_pos..]);
        out.extend_from_slice(&self.tail[..self.tail_pos]);
        out
    }

    /// Возвращает итоговый текст UTF-8, признак усечения и число пропущенных байт.
    pub fn finalize(&self) -> (String, bool, usize) {
        if self.total <= self.limit {
            let tail = self.ordered_tail();
            let mut out = Vec::with_capacity(self.head.len() + tail.len());
            out.extend_from_slice(&self.head);
            out.extend_from_slice(&tail);
            return (String::from_utf8_lossy(&out).into_owned(), false, 0);
        }

        let head_bytes = trim_incomplete_utf8_suffix(&self.head);
        let ordered_tail = self.ordered_tail();
        let tail_bytes = trim_incomplete_utf8_prefix(&ordered_tail);
        let omitted = self
            .total
            .saturating_sub(head_bytes.len().saturating_add(tail_bytes.len()));
        let head_str = String::from_utf8_lossy(head_bytes);
        let tail_str = String::from_utf8_lossy(tail_bytes);
        let text = format!("{head_str}\n[... omitted {omitted} bytes ...]\n{tail_str}");
        (text, true, omitted)
    }
}

#[inline]
fn is_utf8_char_start(b: u8) -> bool {
    (b & 0xC0) != 0x80
}

/// Убирает оборванную многобайтовую последовательность UTF-8 в конце среза.
pub fn trim_incomplete_utf8_suffix(data: &[u8]) -> &[u8] {
    let n = data.len();
    if n == 0 {
        return data;
    }
    let mut start = n - 1;
    let limit = n.saturating_sub(4);
    while start > limit && !is_utf8_char_start(data[start]) {
        start -= 1;
    }
    let lead = data[start];
    let expected = if lead < 0x80 {
        1
    } else if (lead & 0xE0) == 0xC0 {
        2
    } else if (lead & 0xF0) == 0xE0 {
        3
    } else if (lead & 0xF8) == 0xF0 {
        4
    } else {
        return data;
    };
    if n - start < expected {
        &data[..start]
    } else {
        data
    }
}

/// Пропускает ведущие continuation-байты UTF-8 в начале хвоста.
pub fn trim_incomplete_utf8_prefix(data: &[u8]) -> &[u8] {
    let mut i = 0usize;
    while i < data.len() && i < 3 && !is_utf8_char_start(data[i]) {
        i += 1;
    }
    &data[i..]
}

impl Agent {
    /// Обрабатывает операцию `shell_exec`.
    pub fn handle_shell_exec<W: Write + Send>(
        &self,
        cancel: &CancelToken,
        req_id: &str,
        params: ShellExecParams,
        jw: Option<&JsonLineWriter<W>>,
    ) -> Result<ShellExecResult, AgentError> {
        if params.command.is_empty() {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                "command must not be empty",
            ));
        }

        let timeout_sec = params
            .timeout_seconds
            .unwrap_or(DEFAULT_EXEC_TIMEOUT_SECONDS);
        if !timeout_sec.is_finite()
            || !(MIN_EXEC_TIMEOUT_SECONDS..=MAX_EXEC_TIMEOUT_SECONDS).contains(&timeout_sec)
        {
            return Err(AgentError::new(
                ERR_INVALID_ARGUMENTS,
                format!(
                    "timeout_seconds must be between {:.0} and {:.0}",
                    MIN_EXEC_TIMEOUT_SECONDS, MAX_EXEC_TIMEOUT_SECONDS
                ),
            ));
        }

        let max_output_bytes = match params.max_output_bytes {
            Some(v) if v < 1 => {
                return Err(AgentError::new(
                    ERR_INVALID_ARGUMENTS,
                    "max_output_bytes must be >= 1",
                ));
            }
            Some(v) => v as usize,
            None => DEFAULT_EXEC_MAX_OUTPUT_BYTES,
        };

        let work_dir = if !params.cwd.is_empty() {
            let (cwd_parts, _) =
                validate_rel_path(&self.root_orig, &self.root_real, &params.cwd, true)?;
            verify_safe_dir(&self.root_real, &cwd_parts)?
        } else {
            std::path::PathBuf::from(&self.root_real)
        };

        let mut cmd = Command::new("sh");
        cmd.arg("-c")
            .arg(&params.command)
            .current_dir(&work_dir)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        // Запускаем в отдельной группе процессов, чтобы гарантированно убивать всю ветку `-pgid`.
        #[cfg(unix)]
        cmd.process_group(0);

        let started = Instant::now();
        let mut child = cmd.spawn().map_err(|e| {
            AgentError::new(ERR_EXEC_FAILED, format!("failed to start command: {e}"))
        })?;

        let pgid = child.id() as i32;
        let stdout_pipe = child.stdout.take();
        let stderr_pipe = child.stderr.take();

        let run_cancel = cancel.child();
        let watch_token = run_cancel.child();
        let finished = Arc::new(AtomicBool::new(false));
        let timed_out = Arc::new(AtomicBool::new(false));

        let stream_cap = max_output_bytes.saturating_mul(4).max(MIN_STREAM_CAP_BYTES);
        let streamed_bytes = AtomicUsize::new(0);
        let stream_enabled = params.stream && jw.is_some();
        let timeout_dur = Duration::from_secs_f64(timeout_sec);

        let (wait_res, stdout_buf, stderr_buf) = thread::scope(|scope| {
            let watch_token_bg = watch_token.clone();
            let run_cancel_bg = run_cancel.clone();
            let finished_bg = Arc::clone(&finished);
            let timed_out_bg = Arc::clone(&timed_out);
            let watch_handle = scope.spawn(move || {
                let expired = watch_token_bg.wait_until_cancelled_or_timeout(timeout_dur);
                if !finished_bg.load(Ordering::SeqCst) {
                    if expired && !run_cancel_bg.is_cancelled() {
                        timed_out_bg.store(true, Ordering::SeqCst);
                    }
                    kill_process_group(pgid);
                }
            });

            let streamed_ref = &streamed_bytes;
            let run_cancel_ref = &run_cancel;
            let read_pipe =
                |pipe: Option<std::process::ChildStdout>, stream_name: &str| -> HeadTailBuffer {
                    let mut ht = HeadTailBuffer::new(max_output_bytes);
                    let Some(mut r) = pipe else {
                        return ht;
                    };
                    drain_pipe(
                        &mut r,
                        stream_name,
                        &mut ht,
                        stream_enabled,
                        stream_cap,
                        streamed_ref,
                        req_id,
                        jw,
                        run_cancel_ref,
                    );
                    ht
                };

            let read_err_pipe =
                |pipe: Option<std::process::ChildStderr>, stream_name: &str| -> HeadTailBuffer {
                    let mut ht = HeadTailBuffer::new(max_output_bytes);
                    let Some(mut r) = pipe else {
                        return ht;
                    };
                    drain_pipe(
                        &mut r,
                        stream_name,
                        &mut ht,
                        stream_enabled,
                        stream_cap,
                        streamed_ref,
                        req_id,
                        jw,
                        run_cancel_ref,
                    );
                    ht
                };

            let out_handle = scope.spawn(move || read_pipe(stdout_pipe, "stdout"));
            let err_handle = scope.spawn(move || read_err_pipe(stderr_pipe, "stderr"));

            let wait_res = child.wait();
            finished.store(true, Ordering::SeqCst);
            watch_token.cancel();
            // Добиваем оставшихся фоновых потомков в группе, чтобы не было утечек и зависаний pipe.
            kill_process_group(pgid);

            let _ = watch_handle.join();
            let stdout_buf = out_handle
                .join()
                .unwrap_or_else(|_| HeadTailBuffer::new(max_output_bytes));
            let stderr_buf = err_handle
                .join()
                .unwrap_or_else(|_| HeadTailBuffer::new(max_output_bytes));

            (wait_res, stdout_buf, stderr_buf)
        });

        let duration_ms = started.elapsed().as_millis() as i64;
        let was_timed_out = timed_out.load(Ordering::SeqCst);

        let exit_code = if was_timed_out {
            124
        } else {
            match wait_res {
                Ok(status) => {
                    if let Some(code) = status.code() {
                        code
                    } else {
                        #[cfg(unix)]
                        {
                            status.signal().map_or(-1, |sig| 128 + sig)
                        }
                        #[cfg(not(unix))]
                        {
                            -1
                        }
                    }
                }
                Err(_) => -1,
            }
        };

        let (stdout_str, stdout_trunc, stdout_omitted) = stdout_buf.finalize();
        let (stderr_str, stderr_trunc, stderr_omitted) = stderr_buf.finalize();

        Ok(ShellExecResult {
            exit_code,
            stdout: stdout_str,
            stderr: stderr_str,
            truncated: stdout_trunc || stderr_trunc,
            omitted_bytes: stdout_omitted.saturating_add(stderr_omitted),
            timed_out: was_timed_out,
            duration_ms,
        })
    }
}

#[allow(clippy::too_many_arguments)]
fn drain_pipe<R: Read, W: Write + Send>(
    reader: &mut R,
    stream_name: &str,
    ht: &mut HeadTailBuffer,
    stream_enabled: bool,
    stream_cap: usize,
    streamed_bytes: &AtomicUsize,
    req_id: &str,
    jw: Option<&JsonLineWriter<W>>,
    run_cancel: &CancelToken,
) {
    let mut buf = vec![0u8; EXEC_CHUNK_READ_SIZE];
    let mut carry: Vec<u8> = Vec::new();
    loop {
        match reader.read(&mut buf) {
            Ok(0) => {
                if stream_enabled && !carry.is_empty() {
                    if let Some(writer) = jw {
                        let text = String::from_utf8_lossy(&carry);
                        let _ = writer.write_chunk(req_id, stream_name, &text);
                    }
                }
                return;
            }
            Ok(n) => {
                let chunk = &buf[..n];
                ht.write(chunk);
                if stream_enabled {
                    let prev = streamed_bytes.fetch_add(n, Ordering::SeqCst);
                    if prev < stream_cap {
                        let combined: Vec<u8> = if carry.is_empty() {
                            chunk.to_vec()
                        } else {
                            let mut c = std::mem::take(&mut carry);
                            c.extend_from_slice(chunk);
                            c
                        };
                        let emit_len = trim_incomplete_utf8_suffix(&combined).len();
                        if emit_len < combined.len() {
                            carry.extend_from_slice(&combined[emit_len..]);
                        }
                        if emit_len > 0 {
                            if let Some(writer) = jw {
                                let text = String::from_utf8_lossy(&combined[..emit_len]);
                                if writer.write_chunk(req_id, stream_name, &text).is_err() {
                                    // Канал вывода закрыт клиентом: прерываем процессную группу.
                                    run_cancel.cancel();
                                }
                            }
                        }
                    }
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => {
                if stream_enabled && !carry.is_empty() {
                    if let Some(writer) = jw {
                        let text = String::from_utf8_lossy(&carry);
                        let _ = writer.write_chunk(req_id, stream_name, &text);
                    }
                }
                return;
            }
        }
    }
}
