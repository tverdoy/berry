//! Модульные тесты `berry-sandbox-agent`: все 13 операций, безопасность Linux,
//! нечёткий патч, `.gitignore`, head+tail усечение и управление группами процессов.

use std::collections::VecDeque;
use std::fs;
use std::io::{self, BufReader, Cursor, Read};
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use rand::RngCore;
use serde_json::{Value, json};

use crate::agent::{Agent, CancelToken, StdinReadError, read_bounded_line};
use crate::exec::HeadTailBuffer;
use crate::fs_safe::{create_fifo, posix_clean, process_alive};
use crate::gitignore::{match_glob, match_segment};
use crate::parse_cli_args;
use crate::protocol::{
    ERR_EDIT_AMBIGUOUS, ERR_EDIT_NOT_FOUND, ERR_FILE_NOT_FOUND, ERR_FILE_TOO_LARGE,
    ERR_GIT_NOTHING_TO_COMMIT, ERR_INVALID_ARGUMENTS, ERR_NOT_A_REGULAR_FILE, ERR_PATCH_FAILED,
    ERR_PATH_OUTSIDE_WORKSPACE, ERR_UNKNOWN_OP,
};

struct TempWorkspace {
    path: PathBuf,
}

impl TempWorkspace {
    fn new() -> Self {
        let mut rnd = [0u8; 8];
        rand::thread_rng().fill_bytes(&mut rnd);
        let hex: String = rnd.iter().map(|b| format!("{b:02x}")).collect();
        let path = std::env::temp_dir().join(format!(
            "berry-sandbox-agent-test-{}-{hex}",
            std::process::id()
        ));
        fs::create_dir_all(&path).expect("create temp workspace");
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempWorkspace {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn make_agent() -> (TempWorkspace, Agent) {
    let dir = TempWorkspace::new();
    let ag = Agent::new(dir.path().to_str().expect("utf8 path")).expect("Agent::new");
    (dir, ag)
}

fn run_rpc_raw(ag: &Agent, raw_input: Vec<u8>) -> Vec<Value> {
    let cancel = CancelToken::new();
    let mut out = Vec::new();
    ag.serve(&cancel, Cursor::new(raw_input), &mut out)
        .expect("serve failed");
    let text = String::from_utf8(out).expect("stdout utf8");
    text.lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str::<Value>(l).expect("valid json line"))
        .collect()
}

fn run_rpc(ag: &Agent, req_obj: Value) -> Vec<Value> {
    let mut bytes = serde_json::to_vec(&req_obj).expect("marshal req");
    bytes.push(b'\n');
    run_rpc_raw(ag, bytes)
}

fn run_rpc_single(ag: &Agent, op: &str, params: Value) -> Value {
    let events = run_rpc(
        ag,
        json!({
            "id": "req-1",
            "op": op,
            "params": params,
        }),
    );
    assert_eq!(events.len(), 1, "expected 1 response event, got {events:?}");
    events.into_iter().next().expect("one event")
}

/// Потокобезопасный in-memory канал (аналог `io.Pipe` в Go) для тестирования отмены и EOF.
struct PipeState {
    buf: VecDeque<u8>,
    closed: bool,
}

#[derive(Clone)]
struct MemPipe {
    inner: Arc<(Mutex<PipeState>, Condvar)>,
}

struct MemPipeReader(MemPipe);
struct MemPipeWriter(MemPipe);

fn mem_pipe() -> (MemPipeReader, MemPipeWriter) {
    let pipe = MemPipe {
        inner: Arc::new((
            Mutex::new(PipeState {
                buf: VecDeque::new(),
                closed: false,
            }),
            Condvar::new(),
        )),
    };
    (MemPipeReader(pipe.clone()), MemPipeWriter(pipe))
}

impl MemPipeWriter {
    fn write_str(&self, s: &str) {
        let (lock, cvar) = &*self.0.inner;
        let mut guard = lock.lock().unwrap();
        guard.buf.extend(s.as_bytes());
        cvar.notify_all();
    }

    fn close(self) {
        let (lock, cvar) = &*self.0.inner;
        let mut guard = lock.lock().unwrap();
        guard.closed = true;
        cvar.notify_all();
    }
}

impl Drop for MemPipeWriter {
    fn drop(&mut self) {
        let (lock, cvar) = &*self.0.inner;
        let mut guard = lock.lock().unwrap();
        guard.closed = true;
        cvar.notify_all();
    }
}

impl Read for MemPipeReader {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let (lock, cvar) = &*self.0.inner;
        let mut guard = lock.lock().unwrap();
        while guard.buf.is_empty() && !guard.closed {
            guard = cvar.wait(guard).unwrap();
        }
        if guard.buf.is_empty() {
            return Ok(0);
        }
        let n = out.len().min(guard.buf.len());
        for slot in out.iter_mut().take(n) {
            *slot = guard.buf.pop_front().unwrap();
        }
        Ok(n)
    }
}

#[test]
fn test_cli_arg_parsing() {
    let def = parse_cli_args(["berry-sandbox-agent"]).unwrap();
    assert_eq!(def.root, "/workspace");
    assert!(!def.cancel_on_eof);

    let full = parse_cli_args([
        "berry-sandbox-agent",
        "--root",
        "/tmp/ws",
        "--cancel-on-eof",
    ])
    .unwrap();
    assert_eq!(full.root, "/tmp/ws");
    assert!(full.cancel_on_eof);

    let go_style = parse_cli_args([
        "berry-sandbox-agent",
        "-root=/var/work",
        "-cancel-on-eof=false",
    ])
    .unwrap();
    assert_eq!(go_style.root, "/var/work");
    assert!(!go_style.cancel_on_eof);

    assert!(parse_cli_args(["bin", "--unknown"]).is_err());
    assert!(parse_cli_args(["bin", "--root"]).is_err());
    assert!(parse_cli_args(["bin", "--cancel-on-eof=maybe"]).is_err());
}

#[test]
fn test_posix_clean_cases() {
    assert_eq!(posix_clean(""), ".");
    assert_eq!(posix_clean("/"), "/");
    assert_eq!(posix_clean("/a/b/../c/"), "/a/c");
    assert_eq!(posix_clean("/../../etc/passwd"), "/etc/passwd");
    assert_eq!(posix_clean("sub/../../etc/passwd"), "../etc/passwd");
    assert_eq!(posix_clean("a//b/./c"), "a/b/c");
}

#[test]
fn test_write_and_read_file_with_ranges_and_size_limit() {
    let (_dir, ag) = make_agent();

    let mut content = String::new();
    for i in 1..=50 {
        content.push_str(&format!("line number {i:02} payload\n"));
    }

    let res = run_rpc_single(
        &ag,
        "write_file",
        json!({
            "path": "nested/dir/sample.txt",
            "content": content,
        }),
    );
    assert_eq!(res["ok"], true, "write_file failed: {res}");
    assert_eq!(res["result"]["path"], "nested/dir/sample.txt");

    // Чтение диапазона строк.
    let r = run_rpc_single(
        &ag,
        "read_file",
        json!({
            "path": "nested/dir/sample.txt",
            "offset_line": 10,
            "limit_lines": 5,
        }),
    );
    assert_eq!(r["ok"], true, "read_file range failed: {r}");
    let body = &r["result"];
    assert_eq!(body["total_lines"], 50);
    assert_eq!(body["start_line"], 10);
    assert_eq!(body["end_line"], 14);
    assert_eq!(body["truncated"], true);
    let got_content = body["content"].as_str().unwrap();
    assert!(got_content.starts_with("10: line number 10 payload\n"));
    assert!(got_content.contains("14: line number 14 payload"));

    // Превышение max_bytes без offset_line/limit_lines -> file_too_large с подсказкой.
    let too_large = run_rpc_single(
        &ag,
        "read_file",
        json!({
            "path": "nested/dir/sample.txt",
            "max_bytes": 100,
        }),
    );
    assert_eq!(too_large["ok"], false);
    assert_eq!(too_large["error_code"], ERR_FILE_TOO_LARGE);
    let err_msg = too_large["error"].as_str().unwrap();
    assert!(err_msg.contains("offset_line") && err_msg.contains("limit_lines"));

    // Тот же большой файл с offset_line/limit_lines читается успешно.
    let slice_ok = run_rpc_single(
        &ag,
        "read_file",
        json!({
            "path": "nested/dir/sample.txt",
            "offset_line": 1,
            "limit_lines": 2,
            "max_bytes": 100,
        }),
    );
    assert_eq!(slice_ok["ok"], true);

    // Пустой файл -> total_lines=0, start_line=0, end_line=0.
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "empty.txt", "content": ""}),
    );
    let empty_read = run_rpc_single(&ag, "read_file", json!({"path": "empty.txt"}));
    assert_eq!(empty_read["ok"], true);
    assert_eq!(empty_read["result"]["total_lines"], 0);
    assert_eq!(empty_read["result"]["start_line"], 0);
    assert_eq!(empty_read["result"]["end_line"], 0);
    assert_eq!(empty_read["result"]["truncated"], false);

    // Однострочный UTF-8 файл длиннее max_bytes при указании диапазона -> обрезка без разрыва UTF-8.
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "utf8.txt", "content": "Привет🍓мир🍓тест\n"}),
    );
    let clipped = run_rpc_single(
        &ag,
        "read_file",
        json!({"path": "utf8.txt", "offset_line": 1, "limit_lines": 1, "max_bytes": 16}),
    );
    assert_eq!(clipped["ok"], true);
    assert_eq!(clipped["result"]["truncated"], true);
    assert!(clipped["result"]["content"].as_str().unwrap().len() <= 16);

    // write_file сверх max_bytes -> file_too_large.
    let w_big = run_rpc_single(
        &ag,
        "write_file",
        json!({
            "path": "big.txt",
            "content": "x".repeat(200),
            "max_bytes": 100,
        }),
    );
    assert_eq!(w_big["ok"], false);
    assert_eq!(w_big["error_code"], ERR_FILE_TOO_LARGE);
}

#[test]
fn test_edit_file_exact_not_found_ambiguous_replace_all_and_mode() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({
            "path": "app.py",
            "content": "foo = 1\nbar = 2\nfoo = 3\n",
        }),
    );
    // Устанавливаем права 0o750 и проверяем, что edit_file их сохраняет.
    fs::set_permissions(root.join("app.py"), fs::Permissions::from_mode(0o750)).unwrap();

    // Не найдено.
    let not_found = run_rpc_single(
        &ag,
        "edit_file",
        json!({
            "path": "app.py",
            "old_text": "missing",
            "new_text": "x",
        }),
    );
    assert_eq!(not_found["ok"], false);
    assert_eq!(not_found["error_code"], ERR_EDIT_NOT_FOUND);

    // Неоднозначно при replace_all=false.
    let ambig = run_rpc_single(
        &ag,
        "edit_file",
        json!({
            "path": "app.py",
            "old_text": "foo",
            "new_text": "baz",
        }),
    );
    assert_eq!(ambig["ok"], false);
    assert_eq!(ambig["error_code"], ERR_EDIT_AMBIGUOUS);

    // Точное совпадение через алиасы old_string / new_string.
    let ok_edit = run_rpc_single(
        &ag,
        "edit_file",
        json!({
            "path": "app.py",
            "old_string": "bar = 2",
            "new_string": "bar = 42",
        }),
    );
    assert_eq!(ok_edit["ok"], true);
    assert_eq!(ok_edit["result"]["replacements"], 1);

    // replace_all=true.
    let all_edit = run_rpc_single(
        &ag,
        "edit_file",
        json!({
            "path": "app.py",
            "old_text": "foo",
            "new_text": "qux",
            "replace_all": true,
        }),
    );
    assert_eq!(all_edit["ok"], true);
    assert_eq!(all_edit["result"]["replacements"], 2);

    let data = fs::read_to_string(root.join("app.py")).unwrap();
    assert_eq!(data, "qux = 1\nbar = 42\nqux = 3\n");
    let mode = fs::metadata(root.join("app.py"))
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode, 0o750);

    // Отсутствуют осиротевшие временные файлы .berry-tmp-*.
    for entry in fs::read_dir(root).unwrap().flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        assert!(
            !name.starts_with(".berry-tmp-"),
            "leftover temp file: {name}"
        );
    }
}

#[test]
fn test_apply_patch_multi_file_two_phase_fuzzy_drift_and_safety() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "a.txt", "content": "one\ntwo\nthree\n"}),
    );
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "obsolete.txt", "content": "bye\n"}),
    );

    let patch = [
        "diff --git a/a.txt b/a.txt",
        "--- a/a.txt\t2026-01-01 00:00:00",
        "+++ b/a.txt\t2026-01-01 00:00:01",
        "@@ -1,3 +1,3 @@",
        " one",
        "-two",
        "+TWO",
        " three",
        "diff --git a/newdir/b.txt b/newdir/b.txt",
        "--- /dev/null",
        "+++ b/newdir/b.txt",
        "@@ -0,0 +1,2 @@",
        "+alpha",
        "+beta",
        "diff --git a/obsolete.txt b/obsolete.txt",
        "--- a/obsolete.txt",
        "+++ /dev/null",
        "@@ -1 +0,0 @@",
        "-bye",
        "",
    ]
    .join("\n");

    let res = run_rpc_single(&ag, "apply_patch", json!({"patch": patch}));
    assert_eq!(res["ok"], true, "apply_patch failed: {res}");
    assert_eq!(res["result"]["created"], json!(["newdir/b.txt"]));
    assert_eq!(res["result"]["modified"], json!(["a.txt"]));
    assert_eq!(res["result"]["deleted"], json!(["obsolete.txt"]));
    assert_eq!(
        fs::read_to_string(root.join("a.txt")).unwrap(),
        "one\nTWO\nthree\n"
    );
    assert_eq!(
        fs::read_to_string(root.join("newdir/b.txt")).unwrap(),
        "alpha\nbeta\n"
    );
    assert!(!root.join("obsolete.txt").exists());

    // Двухфазная атомарность: если второй файл в патче провалился, первый НЕ меняется.
    let partial_fail = [
        "--- a/a.txt",
        "+++ b/a.txt",
        "@@ -1,3 +1,3 @@",
        " one",
        "-TWO",
        "+SHOULD_NOT_APPLY",
        " three",
        "--- a/newdir/b.txt",
        "+++ b/newdir/b.txt",
        "@@ -1,2 +1,2 @@",
        " WRONG_CONTEXT",
        "-beta",
        "+BETA",
        "",
    ]
    .join("\n");
    let fail_res = run_rpc_single(&ag, "apply_patch", json!({"patch": partial_fail}));
    assert_eq!(fail_res["ok"], false);
    assert_eq!(fail_res["error_code"], ERR_PATCH_FAILED);
    assert_eq!(
        fs::read_to_string(root.join("a.txt")).unwrap(),
        "one\nTWO\nthree\n"
    );

    // Нечёткий сдвиг ханка в пределах ±50 строк (сдвиг на +20 строк).
    let mut drifted = String::new();
    for i in 1..=25 {
        drifted.push_str(&format!("filler {i}\n"));
    }
    drifted.push_str("anchor_before\ntarget_line\nanchor_after\n");
    for i in 26..=40 {
        drifted.push_str(&format!("tail {i}\n"));
    }
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "drift.txt", "content": drifted}),
    );

    let fuzzy_patch = [
        "--- a/drift.txt",
        "+++ b/drift.txt",
        "@@ -6,3 +6,3 @@",
        " anchor_before",
        "-target_line",
        "+TARGET_UPDATED",
        " anchor_after",
        "",
    ]
    .join("\n");
    let fuzzy_res = run_rpc_single(&ag, "apply_patch", json!({"diff": fuzzy_patch}));
    assert_eq!(fuzzy_res["ok"], true, "fuzzy patch failed: {fuzzy_res}");
    assert!(
        fs::read_to_string(root.join("drift.txt"))
            .unwrap()
            .contains("TARGET_UPDATED")
    );

    // Неоднозначный нечёткий сдвиг в окне ±50 строк -> patch_failed.
    let dup = "header\nmatch_me\nmid\nmatch_me\nfooter\n";
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "dup.txt", "content": dup}),
    );
    let ambig_patch = "--- a/dup.txt\n+++ b/dup.txt\n@@ -10,1 +10,1 @@\n-match_me\n+replaced\n";
    let ambig_res = run_rpc_single(&ag, "apply_patch", json!({"patch": ambig_patch}));
    assert_eq!(ambig_res["ok"], false);
    assert_eq!(ambig_res["error_code"], ERR_PATCH_FAILED);

    // Патч с побегом за workspace -> path_outside_workspace.
    let escape_patch = "--- /dev/null\n+++ b/../escaped.txt\n@@ -0,0 +1 @@\n+pwned\n";
    let esc_res = run_rpc_single(&ag, "apply_patch", json!({"patch": escape_patch}));
    assert_eq!(esc_res["ok"], false);
    assert_eq!(esc_res["error_code"], ERR_PATH_OUTSIDE_WORKSPACE);

    // Обработка `\ No newline at end of file`.
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "nonl.txt", "content": "hello\n"}),
    );
    let nonl_patch = "--- a/nonl.txt\n+++ b/nonl.txt\n@@ -1 +1 @@\n-hello\n+world\n\\ No newline at end of file\n";
    let nonl_res = run_rpc_single(&ag, "apply_patch", json!({"patch": nonl_patch}));
    assert_eq!(nonl_res["ok"], true);
    assert_eq!(fs::read_to_string(root.join("nonl.txt")).unwrap(), "world");
}

#[test]
fn test_delete_and_move_file() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "src.txt", "content": "hello"}),
    );

    let mv = run_rpc_single(
        &ag,
        "move_file",
        json!({"src": "src.txt", "dst": "sub/dst.txt"}),
    );
    assert_eq!(mv["ok"], true);
    assert_eq!(mv["result"]["moved"], true);
    assert!(!root.join("src.txt").exists());
    assert_eq!(
        fs::read_to_string(root.join("sub/dst.txt")).unwrap(),
        "hello"
    );

    let del = run_rpc_single(&ag, "delete_file", json!({"path": "sub/dst.txt"}));
    assert_eq!(del["ok"], true);
    assert_eq!(del["result"]["deleted"], true);
    assert!(!root.join("sub/dst.txt").exists());

    // Повторное удаление -> file_not_found.
    let del_missing = run_rpc_single(&ag, "delete_file", json!({"path": "sub/dst.txt"}));
    assert_eq!(del_missing["ok"], false);
    assert_eq!(del_missing["error_code"], ERR_FILE_NOT_FOUND);
}

#[test]
fn test_security_path_escape_git_symlink_and_fifo() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);
    let outside = TempWorkspace::new();
    let outside_file = outside.path().join("secret.txt");
    fs::write(&outside_file, "topsecret").unwrap();

    // Создаём `.git/config`, симлинки, каталог и FIFO внутри root.
    fs::create_dir_all(root.join(".git")).unwrap();
    fs::write(root.join(".git/config"), "[core]\n").unwrap();
    symlink(&outside_file, root.join("link_out.txt")).unwrap();
    symlink(outside.path(), root.join("dir_out")).unwrap();
    symlink(&outside_file, root.join("file_link")).unwrap();
    create_fifo(&root.join("pipe.fifo"), 0o600).unwrap();
    fs::create_dir(root.join("adir")).unwrap();
    fs::write(root.join("normal.txt"), "ok").unwrap();

    let outside_paths = [
        "../secret.txt",
        "/etc/passwd",
        "sub/../../etc/passwd",
        ".git",
        ".git/config",
        ".GIT/config",
        ".git/../normal.txt",
        ".git/hooks/pre-commit",
        "link_out.txt",
        "dir_out/secret.txt",
        "file_link/child.txt",
    ];
    for p in outside_paths {
        let r = run_rpc_single(&ag, "read_file", json!({"path": p}));
        assert_eq!(r["ok"], false, "read_file({p:?}) unexpectedly ok: {r}");
        assert_eq!(
            r["error_code"], ERR_PATH_OUTSIDE_WORKSPACE,
            "read_file({p:?}): {r}"
        );

        let w = run_rpc_single(&ag, "write_file", json!({"path": p, "content": "x"}));
        assert_eq!(w["ok"], false, "write_file({p:?}) unexpectedly ok: {w}");
        assert_eq!(
            w["error_code"], ERR_PATH_OUTSIDE_WORKSPACE,
            "write_file({p:?}): {w}"
        );

        let d = run_rpc_single(&ag, "delete_file", json!({"path": p}));
        assert_eq!(d["ok"], false, "delete_file({p:?}) unexpectedly ok: {d}");
        assert_eq!(
            d["error_code"], ERR_PATH_OUTSIDE_WORKSPACE,
            "delete_file({p:?}): {d}"
        );
    }

    // move_file не может перезаписать симлинк или перенести симлинк.
    let mv_sym = run_rpc_single(
        &ag,
        "move_file",
        json!({"src": "link_out.txt", "dst": "x.txt"}),
    );
    assert_eq!(mv_sym["ok"], false);
    assert_eq!(mv_sym["error_code"], ERR_PATH_OUTSIDE_WORKSPACE);
    let mv_to_sym = run_rpc_single(
        &ag,
        "move_file",
        json!({"src": "normal.txt", "dst": "link_out.txt"}),
    );
    assert_eq!(mv_to_sym["ok"], false);
    assert_eq!(mv_to_sym["error_code"], ERR_PATH_OUTSIDE_WORKSPACE);
    // Внешний файл не должен быть повреждён.
    assert_eq!(fs::read_to_string(&outside_file).unwrap(), "topsecret");

    // FIFO и каталог не должны вешать процесс и обязаны возвращать `not_a_regular_file`.
    let start = Instant::now();
    let cases = [
        ("read_file", json!({"path": "pipe.fifo"})),
        ("write_file", json!({"path": "pipe.fifo", "content": "x"})),
        ("delete_file", json!({"path": "pipe.fifo"})),
        ("grep_search", json!({"pattern": "x", "path": "pipe.fifo"})),
        ("read_file", json!({"path": "adir"})),
        ("delete_file", json!({"path": "adir"})),
    ];
    for (op, params) in cases {
        let r = run_rpc_single(&ag, op, params.clone());
        assert_eq!(r["ok"], false, "{op}({params}) unexpectedly ok: {r}");
        assert_eq!(
            r["error_code"], ERR_NOT_A_REGULAR_FILE,
            "{op}({params}): {r}"
        );
    }
    assert!(
        start.elapsed() < Duration::from_secs(2),
        "FIFO operations took too long: {:?}",
        start.elapsed()
    );
}

#[test]
fn test_glob_files_and_grep_search_with_gitignore_and_redos() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let files = [
        (".gitignore", "*.log\n!keep.log\nbuild/\n/root_only.tmp\n"),
        ("main.py", "def hello_world():\n    return 'Hello'\n"),
        ("keep.log", "hello keep\n"),
        ("drop.log", "hello drop\n"),
        ("root_only.tmp", "hello root tmp\n"),
        ("sub/.gitignore", "secret.txt\n"),
        ("sub/app.py", "VALUE = 'hello from sub'\n"),
        ("sub/secret.txt", "hello secret\n"),
        ("sub/root_only.tmp", "hello sub tmp\n"),
        ("build/output.py", "hello build\n"),
        ("binary.bin", "hello\0world\n"),
    ];
    for (rel, body) in files {
        let full = root.join(rel);
        fs::create_dir_all(full.parent().unwrap()).unwrap();
        fs::write(&full, body).unwrap();
    }
    fs::write(root.join("redos.txt"), format!("{}b\n", "a".repeat(10_000))).unwrap();
    fs::create_dir_all(root.join(".git")).unwrap();
    fs::write(root.join(".git/hello.py"), "hello git\n").unwrap();

    // glob_files по **/*.py (уважает .gitignore и пропускает build/ и .git).
    let g_res = run_rpc_single(&ag, "glob_files", json!({"pattern": "**/*.py"}));
    assert_eq!(g_res["ok"], true, "glob_files failed: {g_res}");
    assert_eq!(g_res["result"]["files"], json!(["main.py", "sub/app.py"]));
    assert_eq!(g_res["result"]["total_matched"], 2);
    assert_eq!(g_res["result"]["truncated"], false);

    // Проверка negation !keep.log, anchored /root_only.tmp и вложенного sub/.gitignore.
    let g_all = run_rpc_single(&ag, "glob_files", json!({"pattern": "**/*"}));
    let all_files: Vec<String> = g_all["result"]["files"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    assert!(all_files.contains(&"keep.log".to_string()));
    assert!(!all_files.contains(&"drop.log".to_string()));
    assert!(!all_files.contains(&"root_only.tmp".to_string()));
    assert!(all_files.contains(&"sub/root_only.tmp".to_string()));
    assert!(!all_files.contains(&"sub/secret.txt".to_string()));

    // Лимит max_results усекает выдачу.
    let g_lim = run_rpc_single(
        &ag,
        "glob_files",
        json!({"pattern": "**/*.py", "max_results": 1}),
    );
    assert_eq!(g_lim["result"]["files"], json!(["main.py"]));
    assert_eq!(g_lim["result"]["truncated"], true);

    // grep_search: case_insensitive + glob фильтр + пропуск .git и игнорируемых.
    let s_res = run_rpc_single(
        &ag,
        "grep_search",
        json!({
            "pattern": "hello",
            "case_insensitive": true,
            "glob": "*.py",
        }),
    );
    assert_eq!(s_res["ok"], true, "grep_search failed: {s_res}");
    assert_eq!(s_res["result"]["total_matches"], 3);

    // Проверка пропуска binary.bin (NUL в первых 8 KiB).
    let bin_res = run_rpc_single(
        &ag,
        "grep_search",
        json!({"pattern": "world", "glob": "*.bin"}),
    );
    assert_eq!(bin_res["result"]["total_matches"], 0);

    // ReDoS-паттерн (a+)+$ на 10000 'a' + 'b' работает за линейное время.
    let t0 = Instant::now();
    let redos_res = run_rpc_single(
        &ag,
        "grep_search",
        json!({"pattern": "(a+)+$", "path": "redos.txt"}),
    );
    assert_eq!(redos_res["ok"], true);
    assert_eq!(redos_res["result"]["total_matches"], 0);
    assert!(t0.elapsed() < Duration::from_millis(500));

    // Полиномиальный glob DP не взрывается на патологических шаблонах.
    let t1 = Instant::now();
    assert!(!match_segment("*a*a*a*a*a*a*a*a*b", &"a".repeat(200)));
    assert!(match_glob("a/**/b/**/c", "a/x/y/b/c"));
    assert!(match_segment("file_[0-9][!a-z].rs", "file_7X.rs"));
    assert!(!match_segment("file_[0-9][!a-z].rs", "file_7z.rs"));
    assert!(t1.elapsed() < Duration::from_millis(100));
}

#[test]
fn test_git_operations_and_hook_protection() {
    if Command::new("git").arg("--version").output().is_err() {
        return;
    }
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let init = Command::new("git")
        .args(["init", "-b", "main"])
        .current_dir(root)
        .output()
        .expect("git init");
    assert!(init.status.success());

    // Пустой репозиторий: git_log не падает.
    let empty_log = run_rpc_single(&ag, "git_log", json!({"limit": 10}));
    assert_eq!(empty_log["ok"], true);
    assert_eq!(empty_log["result"]["commits"], json!([]));

    // Вредоносный pre-commit хук НЕ должен исполняться.
    let marker_path = root.join("hook_executed.txt");
    let hook_path = root.join(".git/hooks/pre-commit");
    fs::create_dir_all(hook_path.parent().unwrap()).unwrap();
    fs::write(
        &hook_path,
        format!(
            "#!/bin/sh\necho pwned > \"{}\"\nexit 1\n",
            marker_path.display()
        ),
    )
    .unwrap();
    fs::set_permissions(&hook_path, fs::Permissions::from_mode(0o755)).unwrap();

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "a.txt", "content": "one\n"}),
    );
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "b.txt", "content": "two\n"}),
    );

    // Запрет ведущих '-' и path traversal в git_commit и git_diff.
    let bad_flag = run_rpc_single(
        &ag,
        "git_commit",
        json!({"message": "bad", "paths": ["--amend"]}),
    );
    assert_eq!(bad_flag["ok"], false);
    assert_eq!(bad_flag["error_code"], ERR_INVALID_ARGUMENTS);

    let bad_ref = run_rpc_single(&ag, "git_diff", json!({"base_ref": "--output=/tmp/pwn"}));
    assert_eq!(bad_ref["ok"], false);
    assert_eq!(bad_ref["error_code"], ERR_INVALID_ARGUMENTS);

    let bad_trav = run_rpc_single(
        &ag,
        "git_commit",
        json!({"message": "bad", "paths": ["../escape.txt"]}),
    );
    assert_eq!(bad_trav["ok"], false);
    assert_eq!(bad_trav["error_code"], ERR_PATH_OUTSIDE_WORKSPACE);

    // Выборочный коммит только a.txt.
    let c1 = run_rpc_single(
        &ag,
        "git_commit",
        json!({"message": "feat: add a", "paths": ["a.txt"]}),
    );
    assert_eq!(c1["ok"], true, "git_commit failed: {c1}");
    assert!(!c1["result"]["commit_sha"].as_str().unwrap().is_empty());
    assert!(!marker_path.exists(), "pre-commit hook must NOT execute");

    // Повторный коммит тех же файлов без изменений -> git_nothing_to_commit.
    let nothing = run_rpc_single(
        &ag,
        "git_commit",
        json!({"message": "empty", "paths": ["a.txt"]}),
    );
    assert_eq!(nothing["ok"], false);
    assert_eq!(nothing["error_code"], ERR_GIT_NOTHING_TO_COMMIT);

    // b.txt всё ещё untracked.
    let st = run_rpc_single(&ag, "git_status", json!({}));
    assert_eq!(st["ok"], true);
    assert_eq!(st["result"]["branch"], "main");
    assert_eq!(st["result"]["clean"], false);
    assert_eq!(st["result"]["untracked"], json!(["b.txt"]));

    // Изменяем a.txt и проверяем git_diff (включая усечение по max_bytes).
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "a.txt", "content": "one\nupdated\n"}),
    );
    let diff_res = run_rpc_single(&ag, "git_diff", json!({"path": "a.txt"}));
    assert_eq!(diff_res["ok"], true);
    assert!(
        diff_res["result"]["diff"]
            .as_str()
            .unwrap()
            .contains("+updated")
    );
    assert_eq!(diff_res["result"]["truncated"], false);

    let diff_trunc = run_rpc_single(&ag, "git_diff", json!({"path": "a.txt", "max_bytes": 15}));
    assert_eq!(diff_trunc["ok"], true);
    assert_eq!(diff_trunc["result"]["truncated"], true);
    assert!(diff_trunc["result"]["diff"].as_str().unwrap().len() <= 15);

    // git_log возвращает 1 коммит.
    let log_res = run_rpc_single(&ag, "git_log", json!({"limit": 5}));
    assert_eq!(log_res["ok"], true);
    let commits = log_res["result"]["commits"].as_array().unwrap();
    assert_eq!(commits.len(), 1);
    assert_eq!(commits[0]["subject"], "feat: add a");
}

#[test]
fn test_head_tail_buffer_truncation_and_utf8_boundaries() {
    // 1. Классическое 40% head / 60% tail усечение.
    let mut ht = HeadTailBuffer::new(100);
    let payload = format!("{}{}{}", "H".repeat(40), "M".repeat(500), "T".repeat(60));
    ht.write(payload.as_bytes());
    let (text, trunc, omitted) = ht.finalize();
    assert!(trunc);
    assert_eq!(omitted, 500);
    assert!(text.starts_with(&"H".repeat(40)));
    assert!(text.ends_with(&"T".repeat(60)));
    assert!(text.contains("[... omitted 500 bytes ...]"));

    // 2. Многократные мелкие записи через кольцевой буфер.
    let mut ring = HeadTailBuffer::new(20); // head=8, tail=12
    for ch in b"01234567abcdefghijklmnopqrstuvwxyz0123456789AB" {
        ring.write(&[*ch]);
    }
    let (rtext, rtrunc, romitted) = ring.finalize();
    assert!(rtrunc);
    assert_eq!(romitted, 26);
    assert!(rtext.starts_with("01234567"));
    assert!(rtext.ends_with("0123456789AB"));

    // 3. Многобайтовый UTF-8 (эмодзи 4 байта) на границе разреза head и tail.
    let mut utf8_ht = HeadTailBuffer::new(25); // head=10 (разрезает 3-й эмодзи), tail=15 (разрезает эмодзи)
    let emojis = "🍓".repeat(20); // 80 байт
    utf8_ht.write(emojis.as_bytes());
    let (utext, utrunc, uomitted) = utf8_ht.finalize();
    assert!(utrunc);
    assert!(
        !utext.contains('\u{FFFD}'),
        "must not contain replacement char: {utext:?}"
    );
    // head помещает ровно 2 эмодзи (8 байт), tail помещает ровно 3 эмодзи (12 байт), omitted = 60.
    assert!(utext.starts_with("🍓🍓\n"));
    assert!(utext.ends_with("\n🍓🍓🍓"));
    assert_eq!(uomitted, 60);
}

#[test]
fn test_shell_exec_stream_timeout_kills_process_group_and_validation() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    // 1. Потоковый вывод с разделением stdout и stderr.
    let events = run_rpc(
        &ag,
        json!({
            "id": "s1",
            "op": "shell_exec",
            "params": {
                "command": "echo out_line; echo err_line >&2",
                "stream": true,
            }
        }),
    );
    let mut saw_stdout = false;
    let mut saw_stderr = false;
    let mut saw_result = false;
    for ev in &events {
        match ev["type"].as_str() {
            Some("chunk") => {
                if ev["stream"] == "stdout"
                    && ev["data"].as_str().unwrap_or("").contains("out_line")
                {
                    saw_stdout = true;
                }
                if ev["stream"] == "stderr"
                    && ev["data"].as_str().unwrap_or("").contains("err_line")
                {
                    saw_stderr = true;
                }
            }
            Some("result") => {
                saw_result = true;
                assert_eq!(ev["ok"], true);
                assert_eq!(ev["result"]["exit_code"], 0);
                assert_eq!(ev["result"]["timed_out"], false);
            }
            _ => {}
        }
    }
    assert!(saw_stdout && saw_stderr && saw_result, "events={events:?}");

    // 2. Таймаут убивает всю группу процессов (включая фоновый дочерний sleep).
    let pid_file = root.join("child.pid");
    let cmd = format!("sleep 30 & echo $! > \"{}\"; wait", pid_file.display());
    let t0 = Instant::now();
    let to_res = run_rpc_single(
        &ag,
        "shell_exec",
        json!({
            "command": cmd,
            "timeout_seconds": 1,
        }),
    );
    let elapsed = t0.elapsed();
    assert_eq!(to_res["ok"], true, "timeout error: {to_res}");
    assert_eq!(to_res["result"]["timed_out"], true);
    assert_eq!(to_res["result"]["exit_code"], 124);
    assert!(
        elapsed < Duration::from_secs(5),
        "took too long: {elapsed:?}"
    );

    if let Ok(pid_txt) = fs::read_to_string(&pid_file) {
        if let Ok(pid) = pid_txt.trim().parse::<i32>() {
            thread::sleep(Duration::from_millis(60));
            assert!(
                !process_alive(pid),
                "child process {pid} survived process-group SIGKILL"
            );
        }
    }

    // 3. Недопустимый timeout_seconds и выход cwd за workspace.
    let bad_timeout = run_rpc_single(
        &ag,
        "shell_exec",
        json!({"command": "echo hi", "timeout_seconds": 601}),
    );
    assert_eq!(bad_timeout["ok"], false);
    assert_eq!(bad_timeout["error_code"], ERR_INVALID_ARGUMENTS);

    let bad_cwd = run_rpc_single(
        &ag,
        "shell_exec",
        json!({"command": "pwd", "cwd": "../outside"}),
    );
    assert_eq!(bad_cwd["ok"], false);
    assert_eq!(bad_cwd["error_code"], ERR_PATH_OUTSIDE_WORKSPACE);
}

#[test]
fn test_shell_exec_cancel_on_eof_and_explicit_cancel_message() {
    // 1. Отмена при закрытии stdin (`--cancel-on-eof`).
    {
        let (_dir, mut ag) = make_agent();
        ag.cancel_on_eof = true;

        let (reader, writer) = mem_pipe();
        let cancel = CancelToken::new();
        let ag_bg = ag.clone();
        let cancel_bg = cancel.clone();
        let handle = thread::spawn(move || {
            let mut out = Vec::new();
            let res = ag_bg.serve(&cancel_bg, reader, &mut out);
            (res, out)
        });

        writer.write_str(
            r#"{"id":"c1","op":"shell_exec","params":{"command":"sleep 30","timeout_seconds":30}}"#,
        );
        writer.write_str("\n");
        thread::sleep(Duration::from_millis(150));
        let t0 = Instant::now();
        writer.close();

        let (serve_res, out) = handle.join().expect("serve thread");
        assert!(serve_res.is_ok());
        assert!(
            t0.elapsed() < Duration::from_secs(3),
            "EOF cancel took too long: {:?}",
            t0.elapsed()
        );
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("\"id\":\"c1\""));
    }

    // 2. Явная отмена `{"op":"cancel"}` во время `shell_exec` при cancel_on_eof=false.
    {
        let (_dir, ag) = make_agent();
        let (reader, writer) = mem_pipe();
        let cancel = CancelToken::new();
        let ag_bg = ag.clone();
        let cancel_bg = cancel.clone();
        let handle = thread::spawn(move || {
            let mut out = Vec::new();
            let res = ag_bg.serve(&cancel_bg, reader, &mut out);
            (res, out)
        });

        writer.write_str(
            r#"{"id":"c2","op":"shell_exec","params":{"command":"sleep 30","timeout_seconds":30}}"#,
        );
        writer.write_str("\n");
        thread::sleep(Duration::from_millis(150));
        let t0 = Instant::now();
        writer.write_str("{\"op\":\"cancel\"}\n");
        writer.close();

        let (serve_res, out) = handle.join().expect("serve thread");
        assert!(serve_res.is_ok());
        assert!(
            t0.elapsed() < Duration::from_secs(3),
            "explicit cancel took too long: {:?}",
            t0.elapsed()
        );
        let line: Value = serde_json::from_str(String::from_utf8(out).unwrap().trim()).unwrap();
        assert_eq!(line["ok"], true);
        assert_eq!(line["result"]["timed_out"], false);
        assert_ne!(line["result"]["exit_code"], 0);
    }
}

#[test]
fn test_protocol_flat_params_pipelining_invalid_json_unknown_op_and_bounded_line() {
    let (_dir, ag) = make_agent();

    // Плоские параметры, неизвестная операция, битый JSON и конвейер после shell_exec.
    let batch = [
        r#"{"id":"1","op":"write_file","path":"flat.txt","content":"hello"}"#,
        r#"not valid json"#,
        r#"{"id":"2","op":"nope"}"#,
        r#"{"id":"3","op":"shell_exec","params":{"command":"echo ok"}}"#,
        r#"{"id":"4","op":"read_file","params":{"path":"flat.txt"}}"#,
    ]
    .join("\n")
        + "\n";
    let events = run_rpc_raw(&ag, batch.into_bytes());
    assert_eq!(events.len(), 5, "events={events:?}");
    assert_eq!(events[0]["ok"], true);
    assert_eq!(events[1]["ok"], false);
    assert_eq!(events[1]["error_code"], ERR_INVALID_ARGUMENTS);
    assert_eq!(events[2]["ok"], false);
    assert_eq!(events[2]["error_code"], ERR_UNKNOWN_OP);
    assert_eq!(events[3]["ok"], true);
    assert_eq!(events[4]["ok"], true);
    assert_eq!(events[4]["result"]["content"], "1: hello");

    // read_bounded_line корректно дочитывает чрезмерно длинную строку и не ломает следующую.
    let stream = format!("{}\nok\n", "x".repeat(128));
    let mut reader = BufReader::new(Cursor::new(stream.into_bytes()));
    let (_d1, eof1, err1) = read_bounded_line(&mut reader, 32);
    assert!(!eof1);
    assert!(matches!(err1, Some(StdinReadError::Agent(e)) if e.code == ERR_INVALID_ARGUMENTS));
    let (d2, eof2, err2) = read_bounded_line(&mut reader, 32);
    assert!(!eof2);
    assert!(err2.is_none());
    assert_eq!(d2, b"ok\n");
}

#[test]
fn test_git_diff_staged_and_log_base_ref() {
    if Command::new("git").arg("--version").output().is_err() {
        return;
    }
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);

    let init = Command::new("git")
        .args(["init", "-b", "main"])
        .current_dir(root)
        .output()
        .expect("git init");
    assert!(init.status.success());

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "f.txt", "content": "v1\n"}),
    );
    let c1 = run_rpc_single(&ag, "git_commit", json!({"message": "c1"}));
    assert_eq!(c1["ok"], true);
    let sha1 = c1["result"]["commit_sha"].as_str().unwrap().to_string();

    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "f.txt", "content": "v2\n"}),
    );
    let c2 = run_rpc_single(&ag, "git_commit", json!({"message": "c2"}));
    assert_eq!(c2["ok"], true);

    // git_log с base_ref возвращает только коммиты после sha1.
    let log_range = run_rpc_single(&ag, "git_log", json!({"base_ref": sha1}));
    assert_eq!(log_range["ok"], true);
    let commits = log_range["result"]["commits"].as_array().unwrap();
    assert_eq!(commits.len(), 1);
    assert_eq!(commits[0]["subject"], "c2");

    // git_diff с staged=true показывает проиндексированные изменения.
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "f.txt", "content": "v3\n"}),
    );
    let add = Command::new("git")
        .args(["add", "f.txt"])
        .current_dir(root)
        .output()
        .expect("git add");
    assert!(add.status.success());

    let staged_diff = run_rpc_single(&ag, "git_diff", json!({"staged": true}));
    assert_eq!(staged_diff["ok"], true);
    assert!(
        staged_diff["result"]["diff"]
            .as_str()
            .unwrap()
            .contains("+v3")
    );

    let st = run_rpc_single(&ag, "git_status", json!({}));
    assert_eq!(st["result"]["staged"], json!(["f.txt"]));
}

#[test]
fn test_grep_single_file_long_line_invalid_regex_and_symlink_gitignore() {
    let (_dir, ag) = make_agent();
    let root = Path::new(&ag.root_real);
    let outside = TempWorkspace::new();
    let outside_ignore = outside.path().join("evil.gitignore");
    fs::write(&outside_ignore, "*.rs\n").unwrap();

    // Симлинк на .gitignore не должен читаться (игнорируется безопасно).
    symlink(&outside_ignore, root.join(".gitignore")).unwrap();
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "sub/lib.rs", "content": "fn ok() {}\n"}),
    );

    // glob_files с подкаталогом path="sub".
    let g_sub = run_rpc_single(&ag, "glob_files", json!({"pattern": "*.rs", "path": "sub"}));
    assert_eq!(g_sub["ok"], true);
    assert_eq!(g_sub["result"]["files"], json!(["sub/lib.rs"]));

    // grep_search на одном файле с очень длинной строкой (>4096 байт).
    let long_line = format!("needle_{}\n", "z".repeat(5000));
    let _ = run_rpc_single(
        &ag,
        "write_file",
        json!({"path": "long.txt", "content": long_line}),
    );
    let g_long = run_rpc_single(
        &ag,
        "grep_search",
        json!({"pattern": "needle", "path": "long.txt"}),
    );
    assert_eq!(g_long["ok"], true);
    let text = g_long["result"]["matches"][0]["text"].as_str().unwrap();
    assert!(text.ends_with("..."));
    assert!(text.len() <= 4099);

    // Невалидное регулярное выражение -> invalid_arguments.
    let bad_re = run_rpc_single(&ag, "grep_search", json!({"pattern": "[unclosed"}));
    assert_eq!(bad_re["ok"], false);
    assert_eq!(bad_re["error_code"], ERR_INVALID_ARGUMENTS);
}
