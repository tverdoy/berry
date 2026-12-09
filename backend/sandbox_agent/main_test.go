package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func mustAgent(t *testing.T) (*Agent, string) {
	t.Helper()
	dir := t.TempDir()
	ag, err := newAgent(dir)
	if err != nil {
		t.Fatalf("newAgent failed: %v", err)
	}
	return ag, ag.rootReal
}

func runRPC(t *testing.T, ag *Agent, reqObj any) []map[string]any {
	t.Helper()
	reqBytes, err := json.Marshal(reqObj)
	if err != nil {
		t.Fatalf("marshal request: %v", err)
	}
	reqBytes = append(reqBytes, '\n')
	var out bytes.Buffer
	if err := ag.serve(context.Background(), bytes.NewReader(reqBytes), &out); err != nil {
		t.Fatalf("serve error: %v", err)
	}
	var events []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		if line == "" {
			continue
		}
		var m map[string]any
		if err := json.Unmarshal([]byte(line), &m); err != nil {
			t.Fatalf("unmarshal response line %q: %v", line, err)
		}
		events = append(events, m)
	}
	return events
}

func runRPCSingle(t *testing.T, ag *Agent, op string, params any) map[string]any {
	t.Helper()
	events := runRPC(t, ag, map[string]any{
		"id":     "req-1",
		"op":     op,
		"params": params,
	})
	if len(events) != 1 {
		t.Fatalf("expected 1 response event, got %d: %v", len(events), events)
	}
	return events[0]
}

func strPtr(s string) *string   { return &s }
func intPtr(i int) *int         { return &i }
func floatPtr(f float64) *float64 { return &f }

func TestWriteAndReadFileWithRangesAndSizeLimit(t *testing.T) {
	ag, _ := mustAgent(t)

	// Создаём файл во вложенном каталоге.
	var sb strings.Builder
	for i := 1; i <= 50; i++ {
		fmt.Fprintf(&sb, "line number %02d payload\n", i)
	}
	content := sb.String()

	res := runRPCSingle(t, ag, "write_file", map[string]any{
		"path":    "nested/dir/sample.txt",
		"content": content,
	})
	if res["ok"] != true {
		t.Fatalf("write_file failed: %v", res)
	}

	// Чтение диапазона строк.
	r := runRPCSingle(t, ag, "read_file", map[string]any{
		"path":        "nested/dir/sample.txt",
		"offset_line": 10,
		"limit_lines": 5,
	})
	if r["ok"] != true {
		t.Fatalf("read_file range failed: %v", r)
	}
	body := r["result"].(map[string]any)
	if int(body["total_lines"].(float64)) != 50 {
		t.Fatalf("expected total_lines=50, got %v", body["total_lines"])
	}
	if int(body["start_line"].(float64)) != 10 || int(body["end_line"].(float64)) != 14 {
		t.Fatalf("unexpected range: %v..%v", body["start_line"], body["end_line"])
	}
	if body["truncated"] != true {
		t.Fatalf("expected truncated=true when reading partial slice")
	}
	gotContent := body["content"].(string)
	if !strings.HasPrefix(gotContent, "10: line number 10 payload\n") || !strings.Contains(gotContent, "14: line number 14 payload") {
		t.Fatalf("unexpected numbered content:\n%s", gotContent)
	}

	// Превышение max_bytes без offset_line/limit_lines -> file_too_large с подсказкой.
	tooLarge := runRPCSingle(t, ag, "read_file", map[string]any{
		"path":      "nested/dir/sample.txt",
		"max_bytes": 100,
	})
	if tooLarge["ok"] != false || tooLarge["error_code"] != ErrFileTooLarge {
		t.Fatalf("expected file_too_large, got %v", tooLarge)
	}
	errMsg := tooLarge["error"].(string)
	if !strings.Contains(errMsg, "offset_line") || !strings.Contains(errMsg, "limit_lines") {
		t.Fatalf("expected hint about offset_line/limit_lines, got %q", errMsg)
	}

	// Тот же большой файл с offset_line/limit_lines читается успешно.
	sliceOK := runRPCSingle(t, ag, "read_file", map[string]any{
		"path":        "nested/dir/sample.txt",
		"offset_line": 1,
		"limit_lines": 2,
		"max_bytes":   100,
	})
	if sliceOK["ok"] != true {
		t.Fatalf("expected ranged read on large file to succeed, got %v", sliceOK)
	}

	// write_file сверх max_bytes -> file_too_large.
	wTooBig := runRPCSingle(t, ag, "write_file", map[string]any{
		"path":      "big.txt",
		"content":   strings.Repeat("x", 200),
		"max_bytes": 100,
	})
	if wTooBig["ok"] != false || wTooBig["error_code"] != ErrFileTooLarge {
		t.Fatalf("expected write file_too_large, got %v", wTooBig)
	}
}

func TestEditFileExactNotFoundAmbiguousAndReplaceAll(t *testing.T) {
	ag, root := mustAgent(t)

	_ = runRPCSingle(t, ag, "write_file", map[string]any{
		"path":    "app.py",
		"content": "foo = 1\nbar = 2\nfoo = 3\n",
	})

	// Не найдено.
	notFound := runRPCSingle(t, ag, "edit_file", map[string]any{
		"path":     "app.py",
		"old_text": "missing",
		"new_text": "x",
	})
	if notFound["ok"] != false || notFound["error_code"] != ErrEditNotFound {
		t.Fatalf("expected edit_not_found, got %v", notFound)
	}

	// Неоднозначно при replace_all=false.
	ambig := runRPCSingle(t, ag, "edit_file", map[string]any{
		"path":     "app.py",
		"old_text": "foo",
		"new_text": "baz",
	})
	if ambig["ok"] != false || ambig["error_code"] != ErrEditAmbiguous {
		t.Fatalf("expected edit_ambiguous, got %v", ambig)
	}

	// Точное совпадение.
	okEdit := runRPCSingle(t, ag, "edit_file", map[string]any{
		"path":     "app.py",
		"old_text": "bar = 2",
		"new_text": "bar = 42",
	})
	if okEdit["ok"] != true {
		t.Fatalf("expected edit success, got %v", okEdit)
	}

	// replace_all=true.
	allEdit := runRPCSingle(t, ag, "edit_file", map[string]any{
		"path":        "app.py",
		"old_text":    "foo",
		"new_text":    "qux",
		"replace_all": true,
	})
	if allEdit["ok"] != true {
		t.Fatalf("expected replace_all success, got %v", allEdit)
	}
	resObj := allEdit["result"].(map[string]any)
	if int(resObj["replacements"].(float64)) != 2 {
		t.Fatalf("expected 2 replacements, got %v", resObj["replacements"])
	}

	data, err := os.ReadFile(filepath.Join(root, "app.py"))
	if err != nil {
		t.Fatalf("read back: %v", err)
	}
	if string(data) != "qux = 1\nbar = 42\nqux = 3\n" {
		t.Fatalf("unexpected edited content: %q", string(data))
	}

	// Проверяем отсутствие осиротевших временных файлов .berry-tmp-*.
	entries, _ := os.ReadDir(root)
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), ".berry-tmp-") {
			t.Fatalf("leftover temp file: %s", e.Name())
		}
	}
}

func TestApplyPatchMultiFileAndSafety(t *testing.T) {
	ag, root := mustAgent(t)

	_ = runRPCSingle(t, ag, "write_file", map[string]any{
		"path":    "a.txt",
		"content": "one\ntwo\nthree\n",
	})
	_ = runRPCSingle(t, ag, "write_file", map[string]any{
		"path":    "obsolete.txt",
		"content": "bye\n",
	})

	patch := strings.Join([]string{
		"diff --git a/a.txt b/a.txt",
		"--- a/a.txt",
		"+++ b/a.txt",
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
	}, "\n")

	res := runRPCSingle(t, ag, "apply_patch", map[string]any{"patch": patch})
	if res["ok"] != true {
		t.Fatalf("apply_patch failed: %v", res)
	}
	aData, _ := os.ReadFile(filepath.Join(root, "a.txt"))
	if string(aData) != "one\nTWO\nthree\n" {
		t.Fatalf("unexpected a.txt: %q", string(aData))
	}
	bData, _ := os.ReadFile(filepath.Join(root, "newdir/b.txt"))
	if string(bData) != "alpha\nbeta\n" {
		t.Fatalf("unexpected newdir/b.txt: %q", string(bData))
	}
	if _, err := os.Stat(filepath.Join(root, "obsolete.txt")); !os.IsNotExist(err) {
		t.Fatalf("expected obsolete.txt deleted")
	}

	// Некорректный контекст -> patch_failed, файл не меняется.
	badPatch := "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n WRONG\n-TWO\n+X\n"
	failRes := runRPCSingle(t, ag, "apply_patch", map[string]any{"patch": badPatch})
	if failRes["ok"] != false || failRes["error_code"] != ErrPatchFailed {
		t.Fatalf("expected patch_failed, got %v", failRes)
	}

	// Патч с побегом за workspace -> path_outside_workspace.
	escapePatch := "--- /dev/null\n+++ b/../escaped.txt\n@@ -0,0 +1 @@\n+pwned\n"
	escRes := runRPCSingle(t, ag, "apply_patch", map[string]any{"patch": escapePatch})
	if escRes["ok"] != false || escRes["error_code"] != ErrPathOutsideWorkspace {
		t.Fatalf("expected path_outside_workspace for escape patch, got %v", escRes)
	}
}

func TestDeleteAndMoveFile(t *testing.T) {
	ag, root := mustAgent(t)

	_ = runRPCSingle(t, ag, "write_file", map[string]any{
		"path":    "src.txt",
		"content": "hello",
	})

	mv := runRPCSingle(t, ag, "move_file", map[string]any{
		"src": "src.txt",
		"dst": "sub/dst.txt",
	})
	if mv["ok"] != true {
		t.Fatalf("move_file failed: %v", mv)
	}
	if _, err := os.Stat(filepath.Join(root, "src.txt")); !os.IsNotExist(err) {
		t.Fatalf("expected src.txt gone")
	}
	data, err := os.ReadFile(filepath.Join(root, "sub/dst.txt"))
	if err != nil || string(data) != "hello" {
		t.Fatalf("unexpected dst content: %q err=%v", string(data), err)
	}

	del := runRPCSingle(t, ag, "delete_file", map[string]any{
		"path": "sub/dst.txt",
	})
	if del["ok"] != true {
		t.Fatalf("delete_file failed: %v", del)
	}
	if _, err := os.Stat(filepath.Join(root, "sub/dst.txt")); !os.IsNotExist(err) {
		t.Fatalf("expected sub/dst.txt deleted")
	}
}

func TestSecurityPathEscapeGitSymlinkAndFIFO(t *testing.T) {
	ag, root := mustAgent(t)
	outsideDir := t.TempDir()
	outsideFile := filepath.Join(outsideDir, "secret.txt")
	if err := os.WriteFile(outsideFile, []byte("topsecret"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Создаём .git/config, симлинки и FIFO внутри root.
	if err := os.MkdirAll(filepath.Join(root, ".git"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, ".git", "config"), []byte("[core]\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideFile, filepath.Join(root, "link_out.txt")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideDir, filepath.Join(root, "dir_out")); err != nil {
		t.Fatal(err)
	}
	fifoPath := filepath.Join(root, "pipe.fifo")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}
	if err := os.Mkdir(filepath.Join(root, "adir"), 0o755); err != nil {
		t.Fatal(err)
	}

	outsidePaths := []string{
		"../secret.txt",
		"/etc/passwd",
		"sub/../../etc/passwd",
		".git",
		".git/config",
		".git/hooks/pre-commit",
		"link_out.txt",
		"dir_out/secret.txt",
	}
	for _, p := range outsidePaths {
		r := runRPCSingle(t, ag, "read_file", map[string]any{"path": p})
		if r["ok"] != false || r["error_code"] != ErrPathOutsideWorkspace {
			t.Fatalf("read_file(%q): expected path_outside_workspace, got %v", p, r)
		}
		w := runRPCSingle(t, ag, "write_file", map[string]any{"path": p, "content": "x"})
		if w["ok"] != false || w["error_code"] != ErrPathOutsideWorkspace {
			t.Fatalf("write_file(%q): expected path_outside_workspace, got %v", p, w)
		}
		d := runRPCSingle(t, ag, "delete_file", map[string]any{"path": p})
		if d["ok"] != false || d["error_code"] != ErrPathOutsideWorkspace {
			t.Fatalf("delete_file(%q): expected path_outside_workspace, got %v", p, d)
		}
	}

	// FIFO не должен вешать процесс ни на read, ни на write, ни на delete.
	start := time.Now()
	for _, tc := range []struct {
		op     string
		params map[string]any
	}{
		{"read_file", map[string]any{"path": "pipe.fifo"}},
		{"write_file", map[string]any{"path": "pipe.fifo", "content": "x"}},
		{"delete_file", map[string]any{"path": "pipe.fifo"}},
		{"read_file", map[string]any{"path": "adir"}},
		{"delete_file", map[string]any{"path": "adir"}},
	} {
		r := runRPCSingle(t, ag, tc.op, tc.params)
		if r["ok"] != false || r["error_code"] != ErrNotARegularFile {
			t.Fatalf("%s(%v): expected not_a_regular_file, got %v", tc.op, tc.params, r)
		}
	}
	if time.Since(start) > 2*time.Second {
		t.Fatalf("FIFO operations took too long: %v", time.Since(start))
	}
}

func TestGlobFilesAndGrepSearchWithGitignoreAndReDoS(t *testing.T) {
	ag, root := mustAgent(t)

	files := map[string]string{
		".gitignore":           "*.log\n!keep.log\nbuild/\n/root_only.tmp\n",
		"main.py":              "def hello_world():\n    return 'Hello'\n",
		"keep.log":             "hello keep\n",
		"drop.log":             "hello drop\n",
		"root_only.tmp":        "hello root tmp\n",
		"sub/.gitignore":       "secret.txt\n",
		"sub/app.py":           "VALUE = 'hello from sub'\n",
		"sub/secret.txt":       "hello secret\n",
		"sub/root_only.tmp":    "hello sub tmp\n",
		"build/output.py":      "hello build\n",
		"redos.txt":            strings.Repeat("a", 10000) + "b\n",
		"binary.bin":           "hello\x00world\n",
	}
	for rel, body := range files {
		full := filepath.Join(root, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// Файл внутри .git всегда игнорируется.
	_ = os.MkdirAll(filepath.Join(root, ".git"), 0o755)
	_ = os.WriteFile(filepath.Join(root, ".git", "hello.py"), []byte("hello git\n"), 0o644)

	// glob_files по **/*.py (уважает .gitignore и пропускает build/ и .git).
	gRes := runRPCSingle(t, ag, "glob_files", map[string]any{
		"pattern": "**/*.py",
	})
	if gRes["ok"] != true {
		t.Fatalf("glob_files failed: %v", gRes)
	}
	gotFiles := toStringSlice(gRes["result"].(map[string]any)["files"].([]any))
	if strings.Join(gotFiles, ",") != "main.py,sub/app.py" {
		t.Fatalf("unexpected glob **/*.py: %v", gotFiles)
	}

	// Проверка negation !keep.log и anchored /root_only.tmp.
	gAll := runRPCSingle(t, ag, "glob_files", map[string]any{
		"pattern": "**/*",
	})
	allFiles := toStringSlice(gAll["result"].(map[string]any)["files"].([]any))
	has := func(target string) bool {
		for _, f := range allFiles {
			if f == target {
				return true
			}
		}
		return false
	}
	if !has("keep.log") || has("drop.log") || has("root_only.tmp") || !has("sub/root_only.tmp") || has("sub/secret.txt") {
		t.Fatalf(".gitignore rules failed; files=%v", allFiles)
	}

	// grep_search: case_insensitive + пропуск binary.bin, .git и игнорируемых.
	sRes := runRPCSingle(t, ag, "grep_search", map[string]any{
		"pattern":          "hello",
		"case_insensitive": true,
		"glob":             "*.py",
	})
	if sRes["ok"] != true {
		t.Fatalf("grep_search failed: %v", sRes)
	}
	matches := sRes["result"].(map[string]any)["matches"].([]any)
	if len(matches) != 3 {
		t.Fatalf("expected 3 matches across main.py and sub/app.py, got %d: %v", len(matches), matches)
	}

	// Проверка пропуска binary.bin.
	binRes := runRPCSingle(t, ag, "grep_search", map[string]any{
		"pattern": "world",
		"glob":    "*.bin",
	})
	if len(binRes["result"].(map[string]any)["matches"].([]any)) != 0 {
		t.Fatalf("expected binary file skipped, got %v", binRes)
	}

	// ReDoS-паттерн (a+)+$ на 10000 'a' + 'b' должен отработать мгновенно в RE2.
	t0 := time.Now()
	redosRes := runRPCSingle(t, ag, "grep_search", map[string]any{
		"pattern": `(a+)+$`,
		"path":    "redos.txt",
	})
	if redosRes["ok"] != true {
		t.Fatalf("ReDoS grep failed: %v", redosRes)
	}
	if time.Since(t0) > 500*time.Millisecond {
		t.Fatalf("ReDoS grep was too slow: %v", time.Since(t0))
	}
}

func TestGitOperationsAndHookProtection(t *testing.T) {
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git binary not found")
	}
	ag, root := mustAgent(t)

	runHostGit := func(args ...string) {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = root
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v failed: %v\n%s", args, err, string(out))
		}
	}
	runHostGit("init", "-b", "main")

	// Пустой репозиторий: git_log не падает.
	emptyLog := runRPCSingle(t, ag, "git_log", map[string]any{"limit": 10})
	if emptyLog["ok"] != true {
		t.Fatalf("git_log on empty repo failed: %v", emptyLog)
	}

	// Устанавливаем вредоносный pre-commit хук: он НЕ должен исполняться.
	markerPath := filepath.Join(root, "hook_executed.txt")
	hookPath := filepath.Join(root, ".git", "hooks", "pre-commit")
	_ = os.MkdirAll(filepath.Dir(hookPath), 0o755)
	hookScript := fmt.Sprintf("#!/bin/sh\necho pwned > %q\nexit 1\n", markerPath)
	if err := os.WriteFile(hookPath, []byte(hookScript), 0o755); err != nil {
		t.Fatal(err)
	}

	_ = runRPCSingle(t, ag, "write_file", map[string]any{"path": "a.txt", "content": "one\n"})
	_ = runRPCSingle(t, ag, "write_file", map[string]any{"path": "b.txt", "content": "two\n"})

	// Запрет ведущих '-' и path traversal в git_commit.
	badFlag := runRPCSingle(t, ag, "git_commit", map[string]any{
		"message": "bad",
		"paths":   []string{"--amend"},
	})
	if badFlag["ok"] != false || badFlag["error_code"] != ErrInvalidArguments {
		t.Fatalf("expected invalid_arguments for leading dash, got %v", badFlag)
	}
	badTrav := runRPCSingle(t, ag, "git_commit", map[string]any{
		"message": "bad",
		"paths":   []string{"../escape.txt"},
	})
	if badTrav["ok"] != false || badTrav["error_code"] != ErrPathOutsideWorkspace {
		t.Fatalf("expected path_outside_workspace for traversal, got %v", badTrav)
	}

	// Выборочный коммит только a.txt.
	c1 := runRPCSingle(t, ag, "git_commit", map[string]any{
		"message": "feat: add a",
		"paths":   []string{"a.txt"},
	})
	if c1["ok"] != true {
		t.Fatalf("git_commit failed: %v", c1)
	}
	if _, err := os.Stat(markerPath); !os.IsNotExist(err) {
		t.Fatalf("pre-commit hook was executed!")
	}

	// b.txt всё ещё untracked.
	st := runRPCSingle(t, ag, "git_status", map[string]any{})
	if st["ok"] != true {
		t.Fatalf("git_status failed: %v", st)
	}
	stRes := st["result"].(map[string]any)
	untracked := toStringSlice(stRes["untracked"].([]any))
	if len(untracked) != 1 || untracked[0] != "b.txt" {
		t.Fatalf("expected only b.txt untracked, got %v", untracked)
	}

	// Изменяем a.txt и проверяем git_diff.
	_ = runRPCSingle(t, ag, "write_file", map[string]any{"path": "a.txt", "content": "one\nupdated\n"})
	diffRes := runRPCSingle(t, ag, "git_diff", map[string]any{"path": "a.txt"})
	if diffRes["ok"] != true || !strings.Contains(diffRes["result"].(map[string]any)["diff"].(string), "+updated") {
		t.Fatalf("unexpected git_diff: %v", diffRes)
	}

	// git_log возвращает 1 коммит.
	logRes := runRPCSingle(t, ag, "git_log", map[string]any{"limit": 5})
	commits := logRes["result"].(map[string]any)["commits"].([]any)
	if len(commits) != 1 {
		t.Fatalf("expected 1 commit, got %v", commits)
	}
}

func TestShellExecStreamHeadTailAndTimeoutKillsProcessGroup(t *testing.T) {
	ag, root := mustAgent(t)

	// 1. Потоковый вывод с разделением stdout и stderr.
	events := runRPC(t, ag, map[string]any{
		"id": "s1",
		"op": "shell_exec",
		"params": map[string]any{
			"command": "echo out_line; echo err_line >&2",
			"stream":  true,
		},
	})
	var sawStdoutChunk, sawStderrChunk, sawResult bool
	for _, ev := range events {
		switch ev["type"] {
		case "chunk":
			if ev["stream"] == "stdout" && strings.Contains(ev["data"].(string), "out_line") {
				sawStdoutChunk = true
			}
			if ev["stream"] == "stderr" && strings.Contains(ev["data"].(string), "err_line") {
				sawStderrChunk = true
			}
		case "result":
			sawResult = true
			res := ev["result"].(map[string]any)
			if int(res["exit_code"].(float64)) != 0 || res["timed_out"] != false {
				t.Fatalf("unexpected result: %v", res)
			}
		}
	}
	if !sawStdoutChunk || !sawStderrChunk || !sawResult {
		t.Fatalf("missing stream events: out=%v err=%v res=%v events=%v", sawStdoutChunk, sawStderrChunk, sawResult, events)
	}

	// 2. Head+tail усечение (40% + маркер + 60%).
	ht := newHeadTailBuffer(100)
	payload := strings.Repeat("H", 40) + strings.Repeat("M", 500) + strings.Repeat("T", 60)
	ht.Write([]byte(payload))
	text, trunc, omitted := ht.Finalize()
	if !trunc || omitted != 500 {
		t.Fatalf("expected truncated=true omitted=500, got trunc=%v omitted=%d", trunc, omitted)
	}
	if !strings.HasPrefix(text, strings.Repeat("H", 40)) {
		t.Fatalf("missing 40%% head: %q", text)
	}
	if !strings.HasSuffix(text, strings.Repeat("T", 60)) {
		t.Fatalf("missing 60%% tail: %q", text)
	}
	if !strings.Contains(text, "[... omitted 500 bytes ...]") {
		t.Fatalf("missing omitted marker: %q", text)
	}

	// 3. Таймаут убивает всю группу процессов (включая дочерний sleep).
	pidFile := filepath.Join(root, "child.pid")
	cmd := fmt.Sprintf("sleep 30 & echo $! > %q; wait", pidFile)
	t0 := time.Now()
	toRes := runRPCSingle(t, ag, "shell_exec", map[string]any{
		"command":         cmd,
		"timeout_seconds": 1,
	})
	elapsed := time.Since(t0)
	if toRes["ok"] != true {
		t.Fatalf("timeout shell_exec error: %v", toRes)
	}
	resBody := toRes["result"].(map[string]any)
	if resBody["timed_out"] != true {
		t.Fatalf("expected timed_out=true, got %v", resBody)
	}
	if elapsed > 5*time.Second {
		t.Fatalf("timeout took too long: %v", elapsed)
	}
	if pidData, err := os.ReadFile(pidFile); err == nil {
		if pid, err := strconv.Atoi(strings.TrimSpace(string(pidData))); err == nil && pid > 0 {
			time.Sleep(50 * time.Millisecond)
			// Сигнал 0 проверяет, жив ли процесс: должен вернуть ESRCH.
			if killErr := syscall.Kill(pid, 0); killErr == nil {
				_ = syscall.Kill(pid, syscall.SIGKILL)
				t.Fatalf("child process %d survived process-group SIGKILL", pid)
			}
		}
	}

	// 4. Недопустимый timeout_seconds -> invalid_arguments.
	badTimeout := runRPCSingle(t, ag, "shell_exec", map[string]any{
		"command":         "echo hi",
		"timeout_seconds": 601,
	})
	if badTimeout["ok"] != false || badTimeout["error_code"] != ErrInvalidArguments {
		t.Fatalf("expected invalid_arguments for timeout 601, got %v", badTimeout)
	}
}

func TestShellExecCancelOnEOF(t *testing.T) {
	ag, _ := mustAgent(t)
	ag.cancelOnEOF = true

	pr, pw := io.Pipe()
	var out bytes.Buffer
	done := make(chan error, 1)
	go func() {
		done <- ag.serve(context.Background(), pr, &out)
	}()

	req := `{"id":"c1","op":"shell_exec","params":{"command":"sleep 30","timeout_seconds":30}}` + "\n"
	if _, err := pw.Write([]byte(req)); err != nil {
		t.Fatal(err)
	}
	time.Sleep(150 * time.Millisecond)
	t0 := time.Now()
	_ = pw.Close()

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serve returned error: %v", err)
		}
		if time.Since(t0) > 3*time.Second {
			t.Fatalf("EOF cancel took too long: %v", time.Since(t0))
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("serve did not terminate after stdin EOF")
	}
}

func toStringSlice(in []any) []string {
	out := make([]string, 0, len(in))
	for _, v := range in {
		out = append(out, v.(string))
	}
	return out
}
