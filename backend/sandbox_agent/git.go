package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	defaultGitTimeout      = 60 * time.Second
	defaultGitDiffMaxBytes = 256 * 1024
	defaultGitLogLimit     = 20
	maxGitLogLimit         = 200
)

type gitStatusResult struct {
	Branch    string   `json:"branch"`
	Clean     bool     `json:"clean"`
	Staged    []string `json:"staged"`
	Unstaged  []string `json:"unstaged"`
	Untracked []string `json:"untracked"`
	Output    string   `json:"output"`
}

type gitDiffParams struct {
	Staged   bool   `json:"staged,omitempty"`
	Path     string `json:"path,omitempty"`
	BaseRef  string `json:"base_ref,omitempty"`
	MaxBytes *int   `json:"max_bytes,omitempty"`
}

type gitDiffResult struct {
	Diff      string `json:"diff"`
	Truncated bool   `json:"truncated"`
}

type gitLogParams struct {
	Limit   *int   `json:"limit,omitempty"`
	BaseRef string `json:"base_ref,omitempty"`
}

type gitCommitEntry struct {
	SHA      string `json:"sha"`
	ShortSHA string `json:"short_sha"`
	Author   string `json:"author"`
	Date     string `json:"date"`
	Subject  string `json:"subject"`
}

type gitLogResult struct {
	Commits []gitCommitEntry `json:"commits"`
	Output  string           `json:"output"`
}

type gitCommitParams struct {
	Message     string   `json:"message"`
	Paths       []string `json:"paths,omitempty"`
	AuthorName  string   `json:"author_name,omitempty"`
	AuthorEmail string   `json:"author_email,omitempty"`
}

type gitCommitResult struct {
	CommitSHA string   `json:"commit_sha"`
	Message   string   `json:"message"`
	Paths     []string `json:"paths"`
}

// safeGitBaseArgs отключает хуки, fsmonitor, внешний diff и небезопасные протоколы git.
func safeGitBaseArgs(rootReal string) []string {
	return []string{
		"-c", "safe.directory=" + rootReal,
		"-c", "core.hooksPath=/dev/null",
		"-c", "core.fsmonitor=false",
		"-c", "diff.external=",
		"-c", "core.pager=cat",
		"-c", "protocol.ext.allow=never",
	}
}

func validateGitRef(ref string) error {
	if ref == "" {
		return nil
	}
	if strings.HasPrefix(ref, "-") {
		return newAgentError(ErrInvalidArguments, "git ref must not start with '-': %s", ref)
	}
	if strings.Contains(ref, "..") || strings.Contains(ref, "@{") || strings.ContainsRune(ref, '\x00') {
		return newAgentError(ErrInvalidArguments, "invalid git ref: %s", ref)
	}
	for _, r := range ref {
		if r <= 0x20 || r == 0x7f || r == '\\' || r == ':' || r == '?' || r == '*' || r == '[' {
			return newAgentError(ErrInvalidArguments, "invalid character in git ref: %s", ref)
		}
	}
	return nil
}

func (a *Agent) validateGitPath(rawPath string) (string, error) {
	if rawPath == "" {
		return "", newAgentError(ErrInvalidArguments, "git path must not be empty")
	}
	if strings.HasPrefix(rawPath, "-") {
		return "", newAgentError(ErrInvalidArguments, "git path must not start with '-': %s", rawPath)
	}
	_, relPath, err := validateRelPath(a.rootOrig, a.rootReal, rawPath, false)
	if err != nil {
		return "", err
	}
	if strings.HasPrefix(relPath, "-") {
		return "", newAgentError(ErrInvalidArguments, "git path must not start with '-': %s", relPath)
	}
	return relPath, nil
}

func (a *Agent) runGit(ctx context.Context, subArgs ...string) (stdout, stderr string, exitCode int, err error) {
	runCtx, cancel := context.WithTimeout(ctx, defaultGitTimeout)
	defer cancel()

	args := append(safeGitBaseArgs(a.rootReal), subArgs...)
	cmd := exec.Command("git", args...)
	cmd.Dir = a.rootReal
	cmd.Env = append(os.Environ(),
		"GIT_OPTIONAL_LOCKS=0",
		"GIT_TERMINAL_PROMPT=0",
	)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf

	if startErr := cmd.Start(); startErr != nil {
		return "", "", -1, newAgentError(ErrGitFailed, "failed to start git: %v", startErr)
	}

	pgid := cmd.Process.Pid
	done := make(chan struct{})
	go func() {
		select {
		case <-runCtx.Done():
			_ = syscall.Kill(-pgid, syscall.SIGKILL)
		case <-done:
		}
	}()

	waitErr := cmd.Wait()
	close(done)
	_ = syscall.Kill(-pgid, syscall.SIGKILL)

	if runCtx.Err() != nil {
		return outBuf.String(), errBuf.String(), 124, newAgentError(ErrGitFailed, "git command timed out")
	}

	code := 0
	if waitErr != nil {
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			code = exitErr.ExitCode()
		} else {
			return outBuf.String(), errBuf.String(), -1, newAgentError(ErrGitFailed, "git command failed: %v", waitErr)
		}
	}
	return outBuf.String(), errBuf.String(), code, nil
}

func (a *Agent) handleGitStatus(ctx context.Context) (any, error) {
	stdout, stderr, code, err := a.runGit(ctx, "status", "--porcelain=v1", "--branch", "-uall")
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git status failed: %s", strings.TrimSpace(stderr))
	}

	branch := ""
	staged := make([]string, 0)
	unstaged := make([]string, 0)
	untracked := make([]string, 0)

	for _, line := range strings.Split(stdout, "\n") {
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "## ") {
			b := strings.TrimPrefix(line, "## ")
			if idx := strings.Index(b, "..."); idx >= 0 {
				b = b[:idx]
			}
			b = strings.TrimPrefix(b, "No commits yet on ")
			b = strings.TrimPrefix(b, "Initial commit on ")
			branch = strings.TrimSpace(b)
			continue
		}
		if len(line) < 4 {
			continue
		}
		x := line[0]
		y := line[1]
		filePath := line[3:]
		if x == '?' && y == '?' {
			untracked = append(untracked, filePath)
			continue
		}
		if x != ' ' && x != '?' {
			staged = append(staged, filePath)
		}
		if y != ' ' && y != '?' {
			unstaged = append(unstaged, filePath)
		}
	}

	clean := len(staged) == 0 && len(unstaged) == 0 && len(untracked) == 0
	return gitStatusResult{
		Branch:    branch,
		Clean:     clean,
		Staged:    staged,
		Unstaged:  unstaged,
		Untracked: untracked,
		Output:    stdout,
	}, nil
}

func (a *Agent) handleGitDiff(ctx context.Context, params gitDiffParams) (any, error) {
	if err := validateGitRef(params.BaseRef); err != nil {
		return nil, err
	}
	var relPath string
	if params.Path != "" {
		var err error
		relPath, err = a.validateGitPath(params.Path)
		if err != nil {
			return nil, err
		}
	}
	maxBytes := defaultGitDiffMaxBytes
	if params.MaxBytes != nil {
		if *params.MaxBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_bytes must be >= 1")
		}
		maxBytes = *params.MaxBytes
	}

	args := []string{"diff", "--no-ext-diff", "--no-textconv"}
	if params.Staged {
		args = append(args, "--staged")
	}
	if params.BaseRef != "" {
		args = append(args, params.BaseRef)
	}
	if relPath != "" {
		args = append(args, "--", relPath)
	}

	stdout, stderr, code, err := a.runGit(ctx, args...)
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git diff failed: %s", strings.TrimSpace(stderr))
	}

	truncated := false
	if len(stdout) > maxBytes {
		stdout = truncateUTF8Prefix(stdout, maxBytes)
		truncated = true
	}
	return gitDiffResult{
		Diff:      stdout,
		Truncated: truncated,
	}, nil
}

func (a *Agent) handleGitLog(ctx context.Context, params gitLogParams) (any, error) {
	limit := defaultGitLogLimit
	if params.Limit != nil {
		if *params.Limit < 1 {
			return nil, newAgentError(ErrInvalidArguments, "limit must be >= 1")
		}
		limit = *params.Limit
		if limit > maxGitLogLimit {
			limit = maxGitLogLimit
		}
	}
	if err := validateGitRef(params.BaseRef); err != nil {
		return nil, err
	}

	// Пустой репозиторий без коммитов не должен завершаться ошибкой.
	_, _, headCode, err := a.runGit(ctx, "rev-parse", "--verify", "HEAD")
	if err != nil {
		return nil, err
	}
	if headCode != 0 {
		return gitLogResult{
			Commits: []gitCommitEntry{},
			Output:  "",
		}, nil
	}

	args := []string{
		"log",
		"-n", strconv.Itoa(limit),
		"--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s",
	}
	if params.BaseRef != "" {
		args = append(args, params.BaseRef+"..HEAD")
	}

	stdout, stderr, code, err := a.runGit(ctx, args...)
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git log failed: %s", strings.TrimSpace(stderr))
	}

	commits := make([]gitCommitEntry, 0)
	var outLines []string
	for _, line := range strings.Split(strings.TrimRight(stdout, "\n"), "\n") {
		if line == "" {
			continue
		}
		fields := strings.Split(line, "\x1f")
		if len(fields) < 5 {
			continue
		}
		entry := gitCommitEntry{
			SHA:      fields[0],
			ShortSHA: fields[1],
			Author:   fields[2],
			Date:     fields[3],
			Subject:  fields[4],
		}
		commits = append(commits, entry)
		outLines = append(outLines, entry.ShortSHA+" "+entry.Subject)
	}

	return gitLogResult{
		Commits: commits,
		Output:  strings.Join(outLines, "\n"),
	}, nil
}

func (a *Agent) handleGitCommit(ctx context.Context, params gitCommitParams) (any, error) {
	msg := strings.TrimSpace(params.Message)
	if msg == "" {
		return nil, newAgentError(ErrInvalidArguments, "commit message must not be empty")
	}
	if strings.ContainsRune(msg, '\x00') {
		return nil, newAgentError(ErrInvalidArguments, "commit message must not contain NUL")
	}

	validatedPaths := make([]string, 0, len(params.Paths))
	for _, raw := range params.Paths {
		rel, err := a.validateGitPath(raw)
		if err != nil {
			return nil, err
		}
		validatedPaths = append(validatedPaths, rel)
	}

	// Индексируем либо выбранные пути, либо всю рабочую копию.
	addArgs := []string{"add", "-A", "--"}
	if len(validatedPaths) > 0 {
		addArgs = append(addArgs, validatedPaths...)
	} else {
		addArgs = append(addArgs, ".")
	}
	_, stderr, code, err := a.runGit(ctx, addArgs...)
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git add failed: %s", strings.TrimSpace(stderr))
	}

	// Проверяем наличие изменений в индексе.
	diffCheckArgs := []string{"diff", "--cached", "--quiet"}
	if len(validatedPaths) > 0 {
		diffCheckArgs = append(diffCheckArgs, "--")
		diffCheckArgs = append(diffCheckArgs, validatedPaths...)
	}
	_, _, diffCode, err := a.runGit(ctx, diffCheckArgs...)
	if err != nil {
		return nil, err
	}
	if diffCode == 0 {
		return nil, newAgentError(ErrGitNothingToCommit, "nothing to commit")
	}

	authorName := strings.TrimSpace(params.AuthorName)
	if authorName == "" {
		authorName = "berry-agent"
	}
	authorEmail := strings.TrimSpace(params.AuthorEmail)
	if authorEmail == "" {
		authorEmail = "berry-agent@localhost"
	}

	commitArgs := []string{
		"-c", "user.name=" + authorName,
		"-c", "user.email=" + authorEmail,
		"commit",
		"--no-verify",
		"-m", msg,
	}
	if len(validatedPaths) > 0 {
		commitArgs = append(commitArgs, "--")
		commitArgs = append(commitArgs, validatedPaths...)
	}

	_, stderr, code, err = a.runGit(ctx, commitArgs...)
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git commit failed: %s", strings.TrimSpace(stderr))
	}

	shaOut, stderr, code, err := a.runGit(ctx, "rev-parse", "HEAD")
	if err != nil {
		return nil, err
	}
	if code != 0 {
		return nil, newAgentError(ErrGitFailed, "git rev-parse HEAD failed: %s", strings.TrimSpace(stderr))
	}

	return gitCommitResult{
		CommitSHA: strings.TrimSpace(shaOut),
		Message:   msg,
		Paths:     validatedPaths,
	}, nil
}
