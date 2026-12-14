//! Интеграционный тест CLI-бинарника `berry-sandbox-agent` через stdin/stdout NDJSON.

use std::fs;
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

use serde_json::Value;

struct TempDirGuard(PathBuf);

impl TempDirGuard {
    fn new() -> Self {
        let dir =
            std::env::temp_dir().join(format!("berry-sandbox-agent-cli-it-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn test_cli_binary_end_to_end_ndjson_roundtrip() {
    let ws = TempDirGuard::new();
    let bin = env!("CARGO_BIN_EXE_berry-sandbox-agent");

    let mut child = Command::new(bin)
        .args(["--root", ws.0.to_str().expect("utf8 path")])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn berry-sandbox-agent");

    {
        let mut stdin = child.stdin.take().expect("stdin");
        stdin
            .write_all(
                br#"{"id":"w1","op":"write_file","params":{"path":"hello.txt","content":"rust\n"}}
{"id":"r1","op":"read_file","params":{"path":"hello.txt"}}
{"id":"e1","op":"read_file","params":{"path":".git/config"}}
"#,
            )
            .expect("write stdin");
    }

    let output = child.wait_with_output().expect("wait child");
    assert!(
        output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );

    let stdout = String::from_utf8(output.stdout).expect("utf8 stdout");
    let lines: Vec<Value> = stdout
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str(l).expect("json line"))
        .collect();
    assert_eq!(lines.len(), 3);
    assert_eq!(lines[0]["id"], "w1");
    assert_eq!(lines[0]["ok"], true);
    assert_eq!(lines[1]["id"], "r1");
    assert_eq!(lines[1]["ok"], true);
    assert_eq!(lines[1]["result"]["content"], "1: rust");
    assert_eq!(lines[2]["id"], "e1");
    assert_eq!(lines[2]["ok"], false);
    assert_eq!(lines[2]["error_code"], "path_outside_workspace");
}

#[test]
fn test_cli_binary_rejects_nonexistent_root() {
    let bin = env!("CARGO_BIN_EXE_berry-sandbox-agent");
    let output = Command::new(bin)
        .args(["--root", "/nonexistent/berry/workspace/path/xyz"])
        .output()
        .expect("run berry-sandbox-agent");
    assert!(!output.status.success());
    let stdout = String::from_utf8(output.stdout).expect("utf8 stdout");
    let v: Value = serde_json::from_str(stdout.trim()).expect("error json");
    assert_eq!(v["ok"], false);
    assert_eq!(v["error_code"], "path_outside_workspace");
}
