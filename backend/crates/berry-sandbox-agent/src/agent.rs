//! Ядро агента песочницы: токен отмены, ограниченный построчный чтения stdin и цикл диспетчеризации RPC.

use std::collections::VecDeque;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, Weak};
use std::thread;
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::Value;

use crate::exec::ShellExecParams;
use crate::fs_ops::{
    DeleteFileParams, EditFileParams, MoveFileParams, ReadFileParams, WriteFileParams,
};
use crate::fs_safe::posix_clean;
use crate::git::{GitCommitParams, GitDiffParams, GitLogParams};
use crate::gitignore::{GlobFilesParams, GrepSearchParams};
use crate::patch::ApplyPatchParams;
use crate::protocol::{
    AgentError, ERR_INVALID_ARGUMENTS, ERR_UNKNOWN_OP, JsonLineWriter, Request, decode_params,
};

/// Корневой каталог рабочей копии по умолчанию.
pub const DEFAULT_WORKSPACE_ROOT: &str = "/workspace";
/// Максимальный размер одной строки JSON-RPC запроса (16 MiB).
pub const MAX_RPC_REQUEST_BYTES: usize = 16 * 1024 * 1024;

const EVENT_QUEUE_CAPACITY: usize = 16;

type CancelCallback = Box<dyn Fn() + Send + Sync>;

struct CancelState {
    cancelled: bool,
    children: Vec<Weak<CancelInner>>,
    callbacks: Vec<CancelCallback>,
}

struct CancelInner {
    state: Mutex<CancelState>,
    cvar: Condvar,
}

/// Иерархический потокобезопасный токен отмены (аналог `context.Context` в Go).
#[derive(Clone)]
pub struct CancelToken {
    inner: Arc<CancelInner>,
}

impl Default for CancelToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancelToken {
    /// Создаёт новый корневой токен отмены.
    pub fn new() -> Self {
        Self {
            inner: Arc::new(CancelInner {
                state: Mutex::new(CancelState {
                    cancelled: false,
                    children: Vec::new(),
                    callbacks: Vec::new(),
                }),
                cvar: Condvar::new(),
            }),
        }
    }

    /// Создаёт дочерний токен, автоматически отменяемый при отмене родителя.
    pub fn child(&self) -> Self {
        let child = Self::new();
        let mut guard = self
            .inner
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if guard.cancelled {
            drop(guard);
            child.cancel();
        } else {
            guard.children.push(Arc::downgrade(&child.inner));
        }
        child
    }

    /// Проверяет, отменён ли токен.
    pub fn is_cancelled(&self) -> bool {
        self.inner
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .cancelled
    }

    /// Регистрирует обработчик, вызываемый немедленно при отмене токена.
    pub fn on_cancel<F>(&self, callback: F)
    where
        F: Fn() + Send + Sync + 'static,
    {
        let mut guard = self
            .inner
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if guard.cancelled {
            drop(guard);
            callback();
        } else {
            guard.callbacks.push(Box::new(callback));
        }
    }

    /// Отменяет токен, оповещает все ожидания и рекурсивно отменяет дочерние токены.
    pub fn cancel(&self) {
        let (children, callbacks) = {
            let mut guard = self
                .inner
                .state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if guard.cancelled {
                return;
            }
            guard.cancelled = true;
            let children = std::mem::take(&mut guard.children);
            let callbacks = std::mem::take(&mut guard.callbacks);
            self.inner.cvar.notify_all();
            (children, callbacks)
        };
        for cb in callbacks {
            cb();
        }
        for weak in children {
            if let Some(child_inner) = weak.upgrade() {
                Self { inner: child_inner }.cancel();
            }
        }
    }

    /// Блокирует поток до отмены токена либо истечения `timeout`.
    ///
    /// Возвращает `true`, если истёк таймаут без отмены, и `false`, если токен был отменён.
    pub fn wait_until_cancelled_or_timeout(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut guard = self
            .inner
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        while !guard.cancelled {
            let now = Instant::now();
            if now >= deadline {
                return true;
            }
            let remaining = deadline - now;
            let (next_guard, wait_res) = self
                .inner
                .cvar
                .wait_timeout(guard, remaining)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            guard = next_guard;
            if wait_res.timed_out() && !guard.cancelled {
                return true;
            }
        }
        false
    }
}

/// Агент песочницы с нормализованным корнем рабочей копии и диспетчером RPC-операций.
#[derive(Debug, Clone)]
pub struct Agent {
    /// Очищенный исходный абсолютный путь к корню рабочей копии.
    pub root_orig: String,
    /// Канонический путь к корню рабочей копии (после разрешения симлинков).
    pub root_real: String,
    /// Отменять активный `shell_exec` при достижении EOF на stdin.
    pub cancel_on_eof: bool,
}

impl Agent {
    /// Создаёт экземпляр агента, проверяя существование и канонический путь каталога `root`.
    pub fn new(root: &str) -> Result<Self, String> {
        let effective = if root.trim().is_empty() {
            DEFAULT_WORKSPACE_ROOT
        } else {
            root
        };
        let raw_path = PathBuf::from(effective);
        let abs_path = if raw_path.is_absolute() {
            raw_path
        } else {
            let cwd = std::env::current_dir()
                .map_err(|e| format!("cannot resolve root {effective:?}: {e}"))?;
            cwd.join(raw_path)
        };
        let abs_str = abs_path
            .to_str()
            .ok_or_else(|| format!("non-utf8 root path {effective:?}"))?;
        let root_orig = posix_clean(abs_str);

        let real_path = std::fs::canonicalize(&root_orig)
            .map_err(|e| format!("cannot eval symlinks for root {root_orig:?}: {e}"))?;
        let meta = std::fs::metadata(&real_path)
            .map_err(|e| format!("cannot stat root {:?}: {e}", real_path))?;
        if !meta.is_dir() {
            return Err(format!("root {:?} is not a directory", real_path));
        }
        let real_str = real_path
            .to_str()
            .ok_or_else(|| format!("non-utf8 canonical root {:?}", real_path))?;
        let root_real = posix_clean(real_str);

        Ok(Self {
            root_orig,
            root_real,
            cancel_on_eof: false,
        })
    }

    /// Диспетчеризует один распарсенный RPC-запрос и возвращает JSON-результат.
    pub fn dispatch<W: Write + Send>(
        &self,
        cancel: &CancelToken,
        raw_line: &[u8],
        req: &Request,
        jw: &JsonLineWriter<W>,
    ) -> Result<Value, AgentError> {
        let to_value = |res: Result<Value, serde_json::Error>| {
            res.map_err(|e| AgentError::new(ERR_INVALID_ARGUMENTS, format!("encode result: {e}")))
        };

        match req.op.as_str() {
            "read_file" => {
                let p: ReadFileParams = decode_params(raw_line, req)?;
                let out = self.handle_read_file(p)?;
                to_value(serde_json::to_value(out))
            }
            "edit_file" => {
                let p: EditFileParams = decode_params(raw_line, req)?;
                let out = self.handle_edit_file(p)?;
                to_value(serde_json::to_value(out))
            }
            "apply_patch" => {
                let p: ApplyPatchParams = decode_params(raw_line, req)?;
                let out = self.handle_apply_patch(p)?;
                to_value(serde_json::to_value(out))
            }
            "write_file" => {
                let p: WriteFileParams = decode_params(raw_line, req)?;
                let out = self.handle_write_file(p)?;
                to_value(serde_json::to_value(out))
            }
            "delete_file" => {
                let p: DeleteFileParams = decode_params(raw_line, req)?;
                let out = self.handle_delete_file(p)?;
                to_value(serde_json::to_value(out))
            }
            "move_file" => {
                let p: MoveFileParams = decode_params(raw_line, req)?;
                let out = self.handle_move_file(p)?;
                to_value(serde_json::to_value(out))
            }
            "glob_files" => {
                let p: GlobFilesParams = decode_params(raw_line, req)?;
                let out = self.handle_glob_files(p)?;
                to_value(serde_json::to_value(out))
            }
            "grep_search" => {
                let p: GrepSearchParams = decode_params(raw_line, req)?;
                let out = self.handle_grep_search(p)?;
                to_value(serde_json::to_value(out))
            }
            "git_status" => {
                let out = self.handle_git_status(cancel)?;
                to_value(serde_json::to_value(out))
            }
            "git_diff" => {
                let p: GitDiffParams = decode_params(raw_line, req)?;
                let out = self.handle_git_diff(cancel, p)?;
                to_value(serde_json::to_value(out))
            }
            "git_log" => {
                let p: GitLogParams = decode_params(raw_line, req)?;
                let out = self.handle_git_log(cancel, p)?;
                to_value(serde_json::to_value(out))
            }
            "git_commit" => {
                let p: GitCommitParams = decode_params(raw_line, req)?;
                let out = self.handle_git_commit(cancel, p)?;
                to_value(serde_json::to_value(out))
            }
            "shell_exec" => {
                let p: ShellExecParams = decode_params(raw_line, req)?;
                let out = self.handle_shell_exec(cancel, &req.id, p, Some(jw))?;
                to_value(serde_json::to_value(out))
            }
            other => Err(AgentError::new(
                ERR_UNKNOWN_OP,
                format!("unknown operation: {other}"),
            )),
        }
    }

    /// Запускает цикл обработки NDJSON-запросов из `input` с записью ответов в `output`.
    pub fn serve<R, W>(&self, cancel: &CancelToken, input: R, output: W) -> io::Result<()>
    where
        R: Read + Send + 'static,
        W: Write + Send,
    {
        let jw = JsonLineWriter::new(output);
        let queue = Arc::new(EventQueue::new());

        // Пробуждаем очередь при внешней отмене (`SIGINT`/`SIGTERM`/`SIGHUP`).
        {
            let queue_cancel = Arc::clone(&queue);
            cancel.on_cancel(move || queue_cancel.notify_all());
        }

        // Фоновый читатель stdin с ограничением размера строки `MAX_RPC_REQUEST_BYTES`.
        {
            let queue_reader = Arc::clone(&queue);
            thread::spawn(move || {
                let mut reader = BufReader::with_capacity(64 * 1024, input);
                loop {
                    let (data, eof, err) = read_bounded_line(&mut reader, MAX_RPC_REQUEST_BYTES);
                    let fatal_err = matches!(&err, Some(StdinReadError::Io(_)));
                    queue_reader.push(StdinEvent { data, eof, err });
                    if eof || fatal_err {
                        queue_reader.close();
                        return;
                    }
                }
            });
        }

        let mut pending: VecDeque<StdinEvent> = VecDeque::new();

        loop {
            let ev = if let Some(ev) = pending.pop_front() {
                ev
            } else {
                match queue.pop_or_cancel(cancel) {
                    Some(ev) => ev,
                    None => return Ok(()),
                }
            };

            if let Some(read_err) = ev.err {
                let agent_err = match read_err {
                    StdinReadError::Agent(ae) => ae,
                    StdinReadError::Io(io_err) => {
                        AgentError::new("internal_error", io_err.to_string())
                    }
                };
                jw.write_error("", &agent_err)?;
                if ev.eof {
                    return Ok(());
                }
                continue;
            }

            let trimmed = trim_ascii_whitespace(&ev.data);
            if trimmed.is_empty() {
                if ev.eof {
                    return Ok(());
                }
                continue;
            }

            let req: Request = match serde_json::from_slice(trimmed) {
                Ok(r) => r,
                Err(e) => {
                    let _ = jw.write_error(
                        "",
                        &AgentError::new(
                            ERR_INVALID_ARGUMENTS,
                            format!("invalid JSON request: {e}"),
                        ),
                    );
                    if ev.eof {
                        return Ok(());
                    }
                    continue;
                }
            };

            if req.op == "cancel" {
                // Запрос `cancel` вне активной команды безопасно игнорируется.
                if ev.eof {
                    return Ok(());
                }
                continue;
            }

            let op_cancel = cancel.child();
            let result = if req.op == "shell_exec" && !ev.eof {
                let watch_stop = Arc::new(AtomicBool::new(false));
                let watch_stop_bg = Arc::clone(&watch_stop);
                let queue_bg = Arc::clone(&queue);
                let op_cancel_bg = op_cancel.clone();
                let cancel_on_eof = self.cancel_on_eof;

                let (res, deferred) = thread::scope(|scope| {
                    let watch_handle = scope.spawn(move || {
                        let mut deferred = Vec::new();
                        loop {
                            match queue_bg.pop_with_stop(&watch_stop_bg) {
                                WatchPop::Stopped => return deferred,
                                WatchPop::Closed => {
                                    if cancel_on_eof {
                                        op_cancel_bg.cancel();
                                    }
                                    return deferred;
                                }
                                WatchPop::Event(next_ev) => {
                                    if next_ev.err.is_none() && is_cancel_message(&next_ev.data) {
                                        op_cancel_bg.cancel();
                                        if next_ev.eof {
                                            return deferred;
                                        }
                                        continue;
                                    }
                                    if next_ev.eof
                                        && next_ev.err.is_none()
                                        && trim_ascii_whitespace(&next_ev.data).is_empty()
                                    {
                                        if cancel_on_eof {
                                            op_cancel_bg.cancel();
                                        }
                                        return deferred;
                                    }
                                    let was_eof = next_ev.eof;
                                    deferred.push(next_ev);
                                    if was_eof {
                                        if cancel_on_eof {
                                            op_cancel_bg.cancel();
                                        }
                                        return deferred;
                                    }
                                }
                            }
                        }
                    });

                    let res = self.dispatch(&op_cancel, trimmed, &req, &jw);
                    watch_stop.store(true, Ordering::SeqCst);
                    queue.notify_all();
                    let deferred = watch_handle.join().unwrap_or_default();
                    (res, deferred)
                });
                pending.extend(deferred);
                res
            } else {
                self.dispatch(&op_cancel, trimmed, &req, &jw)
            };

            op_cancel.cancel();

            match result {
                Ok(val) => jw.write_result(&req.id, &val)?,
                Err(err) => jw.write_error(&req.id, &err)?,
            }

            if ev.eof {
                return Ok(());
            }
        }
    }
}

/// Ошибка чтения одной строки из stdin.
pub enum StdinReadError {
    /// Превышен лимит строки RPC (`AgentError`).
    Agent(AgentError),
    /// Системная ошибка ввода-вывода.
    Io(io::Error),
}

struct StdinEvent {
    data: Vec<u8>,
    eof: bool,
    err: Option<StdinReadError>,
}

struct QueueState {
    incoming: VecDeque<StdinEvent>,
    closed: bool,
}

struct EventQueue {
    state: Mutex<QueueState>,
    not_empty_or_closed: Condvar,
    not_full: Condvar,
}

enum WatchPop {
    Event(StdinEvent),
    Closed,
    Stopped,
}

impl EventQueue {
    fn new() -> Self {
        Self {
            state: Mutex::new(QueueState {
                incoming: VecDeque::new(),
                closed: false,
            }),
            not_empty_or_closed: Condvar::new(),
            not_full: Condvar::new(),
        }
    }

    fn push(&self, ev: StdinEvent) {
        let mut guard = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        while guard.incoming.len() >= EVENT_QUEUE_CAPACITY && !guard.closed {
            guard = self
                .not_full
                .wait(guard)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
        guard.incoming.push_back(ev);
        self.not_empty_or_closed.notify_all();
    }

    fn close(&self) {
        let mut guard = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.closed = true;
        self.not_empty_or_closed.notify_all();
        self.not_full.notify_all();
    }

    fn notify_all(&self) {
        self.not_empty_or_closed.notify_all();
    }

    fn pop_or_cancel(&self, cancel: &CancelToken) -> Option<StdinEvent> {
        let mut guard = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        loop {
            if cancel.is_cancelled() {
                return None;
            }
            if let Some(ev) = guard.incoming.pop_front() {
                self.not_full.notify_one();
                return Some(ev);
            }
            if guard.closed {
                return None;
            }
            guard = self
                .not_empty_or_closed
                .wait(guard)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
    }

    fn pop_with_stop(&self, stop: &AtomicBool) -> WatchPop {
        let mut guard = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        loop {
            if stop.load(Ordering::SeqCst) {
                return WatchPop::Stopped;
            }
            if let Some(ev) = guard.incoming.pop_front() {
                self.not_full.notify_one();
                return WatchPop::Event(ev);
            }
            if guard.closed {
                return WatchPop::Closed;
            }
            guard = self
                .not_empty_or_closed
                .wait(guard)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
    }
}

/// Читает одну строку из буферизованного потока с ограничением `max_bytes`.
///
/// При превышении лимита дочитывает остаток строки до `'\n'`, чтобы не нарушить границы
/// последующих JSON-RPC сообщений в том же потоке.
pub fn read_bounded_line<R: BufRead>(
    reader: &mut R,
    max_bytes: usize,
) -> (Vec<u8>, bool, Option<StdinReadError>) {
    let mut buf = Vec::new();
    let mut exceeded = false;
    loop {
        let available = match reader.fill_buf() {
            Ok(slice) => slice,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return (Vec::new(), false, Some(StdinReadError::Io(e))),
        };
        if available.is_empty() {
            if exceeded {
                return (
                    Vec::new(),
                    true,
                    Some(StdinReadError::Agent(AgentError::new(
                        ERR_INVALID_ARGUMENTS,
                        format!("RPC request line exceeds {max_bytes} bytes"),
                    ))),
                );
            }
            return (buf, true, None);
        }
        let (chunk_len, found_nl) = match available.iter().position(|&b| b == b'\n') {
            Some(pos) => (pos + 1, true),
            None => (available.len(), false),
        };
        if !exceeded {
            if buf.len().saturating_add(chunk_len) > max_bytes {
                exceeded = true;
                buf.clear();
            } else {
                buf.extend_from_slice(&available[..chunk_len]);
            }
        }
        reader.consume(chunk_len);
        if found_nl {
            if exceeded {
                return (
                    Vec::new(),
                    false,
                    Some(StdinReadError::Agent(AgentError::new(
                        ERR_INVALID_ARGUMENTS,
                        format!("RPC request line exceeds {max_bytes} bytes"),
                    ))),
                );
            }
            return (buf, false, None);
        }
    }
}

fn trim_ascii_whitespace(data: &[u8]) -> &[u8] {
    let start = data
        .iter()
        .position(|b| !b.is_ascii_whitespace())
        .unwrap_or(data.len());
    let end = data
        .iter()
        .rposition(|b| !b.is_ascii_whitespace())
        .map_or(start, |i| i + 1);
    &data[start..end]
}

fn is_cancel_message(raw: &[u8]) -> bool {
    let trimmed = trim_ascii_whitespace(raw);
    if trimmed.is_empty() {
        return false;
    }
    #[derive(Deserialize)]
    struct Probe {
        #[serde(default)]
        op: String,
    }
    serde_json::from_slice::<Probe>(trimmed).is_ok_and(|p| p.op == "cancel")
}
