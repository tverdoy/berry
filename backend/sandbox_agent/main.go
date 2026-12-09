package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
)

const (
	defaultWorkspaceRoot = "/workspace"
	maxRPCRequestBytes   = 16 * 1024 * 1024 // 16 MiB
)

// Agent хранит нормализованный корень рабочей копии и диспетчеризует RPC-операции.
type Agent struct {
	rootOrig    string
	rootReal    string
	cancelOnEOF bool
}

func newAgent(root string) (*Agent, error) {
	if strings.TrimSpace(root) == "" {
		root = defaultWorkspaceRoot
	}
	absRoot, err := filepath.Abs(root)
	if err != nil {
		return nil, fmt.Errorf("cannot resolve root %q: %w", root, err)
	}
	absRoot = filepath.Clean(absRoot)
	realRoot, err := filepath.EvalSymlinks(absRoot)
	if err != nil {
		return nil, fmt.Errorf("cannot eval symlinks for root %q: %w", absRoot, err)
	}
	info, err := os.Stat(realRoot)
	if err != nil {
		return nil, fmt.Errorf("cannot stat root %q: %w", realRoot, err)
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("root %q is not a directory", realRoot)
	}
	return &Agent{
		rootOrig: absRoot,
		rootReal: realRoot,
	}, nil
}

func (a *Agent) dispatch(ctx context.Context, rawLine []byte, req Request, jw *JSONLineWriter) (any, error) {
	switch req.Op {
	case "read_file":
		var p readFileParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleReadFile(p)

	case "edit_file":
		var p editFileParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleEditFile(p)

	case "apply_patch":
		var p applyPatchParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleApplyPatch(p)

	case "write_file":
		var p writeFileParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleWriteFile(p)

	case "delete_file":
		var p deleteFileParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleDeleteFile(p)

	case "move_file":
		var p moveFileParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleMoveFile(p)

	case "glob_files":
		var p globFilesParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleGlobFiles(p)

	case "grep_search":
		var p grepSearchParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleGrepSearch(p)

	case "git_status":
		return a.handleGitStatus(ctx)

	case "git_diff":
		var p gitDiffParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleGitDiff(ctx, p)

	case "git_log":
		var p gitLogParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleGitLog(ctx, p)

	case "git_commit":
		var p gitCommitParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleGitCommit(ctx, p)

	case "shell_exec":
		var p shellExecParams
		if err := decodeParams(rawLine, req, &p); err != nil {
			return nil, err
		}
		return a.handleShellExec(ctx, req.ID, p, jw)

	default:
		return nil, newAgentError(ErrUnknownOp, "unknown operation: %s", req.Op)
	}
}

type stdinEvent struct {
	data []byte
	eof  bool
	err  error
}

// readBoundedLine читает одну строку из reader с ограничением размера maxBytes.
func readBoundedLine(r *bufio.Reader, maxBytes int) ([]byte, bool, error) {
	var buf bytes.Buffer
	for {
		frag, err := r.ReadSlice('\n')
		if len(frag) > 0 {
			if buf.Len()+len(frag) > maxBytes {
				// Дочитываем остаток чрезмерно длинной строки до '\n', чтобы не сломать поток.
				for errors.Is(err, bufio.ErrBufferFull) {
					_, err = r.ReadSlice('\n')
				}
				return nil, false, newAgentError(ErrInvalidArguments, "RPC request line exceeds %d bytes", maxBytes)
			}
			buf.Write(frag)
		}
		if err == nil {
			return buf.Bytes(), false, nil
		}
		if errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		if errors.Is(err, io.EOF) {
			return buf.Bytes(), true, nil
		}
		return nil, false, err
	}
}

func isCancelMessage(raw []byte) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return false
	}
	var probe struct {
		Op string `json:"op"`
	}
	if err := json.Unmarshal(trimmed, &probe); err != nil {
		return false
	}
	return probe.Op == "cancel"
}

func (a *Agent) serve(ctx context.Context, in io.Reader, out io.Writer) error {
	reader := bufio.NewReaderSize(in, 64*1024)
	jw := newJSONLineWriter(out)

	events := make(chan stdinEvent, 16)
	go func() {
		defer close(events)
		for {
			line, eof, err := readBoundedLine(reader, maxRPCRequestBytes)
			events <- stdinEvent{data: line, eof: eof, err: err}
			if eof || (err != nil && !isAgentError(err)) {
				return
			}
		}
	}()

	var pending []stdinEvent
	nextEvent := func() (stdinEvent, bool) {
		if len(pending) > 0 {
			ev := pending[0]
			pending = pending[1:]
			return ev, true
		}
		select {
		case ev, ok := <-events:
			return ev, ok
		case <-ctx.Done():
			return stdinEvent{}, false
		}
	}

	for {
		ev, ok := nextEvent()
		if !ok {
			return nil
		}
		if ev.err != nil {
			if writeErr := jw.WriteError("", ev.err); writeErr != nil {
				return writeErr
			}
			if ev.eof {
				return nil
			}
			continue
		}

		trimmed := bytes.TrimSpace(ev.data)
		if len(trimmed) == 0 {
			if ev.eof {
				return nil
			}
			continue
		}

		var req Request
		if err := json.Unmarshal(trimmed, &req); err != nil {
			_ = jw.WriteError("", newAgentError(ErrInvalidArguments, "invalid JSON request: %v", err))
			if ev.eof {
				return nil
			}
			continue
		}
		if req.Op == "cancel" {
			// Запрос cancel вне активной команды безопасно игнорируется.
			if ev.eof {
				return nil
			}
			continue
		}

		opCtx, opCancel := context.WithCancel(ctx)
		var watchDone chan struct{}
		var watchExited chan struct{}
		if req.Op == "shell_exec" && !ev.eof {
			watchDone = make(chan struct{})
			watchExited = make(chan struct{})
			go func() {
				defer close(watchExited)
				for {
					select {
					case <-watchDone:
						return
					case nextEv, chOK := <-events:
						if !chOK {
							if a.cancelOnEOF {
								opCancel()
							}
							return
						}
						if nextEv.err == nil && isCancelMessage(nextEv.data) {
							opCancel()
							if nextEv.eof {
								return
							}
							continue
						}
						if nextEv.eof && len(bytes.TrimSpace(nextEv.data)) == 0 {
							if a.cancelOnEOF {
								opCancel()
							}
							return
						}
						pending = append(pending, nextEv)
						if nextEv.eof {
							if a.cancelOnEOF {
								opCancel()
							}
							return
						}
					}
				}
			}()
		}

		result, err := a.dispatch(opCtx, trimmed, req, jw)
		if watchDone != nil {
			close(watchDone)
			<-watchExited
		}
		opCancel()

		var writeErr error
		if err != nil {
			writeErr = jw.WriteError(req.ID, err)
		} else {
			writeErr = jw.WriteResult(req.ID, result)
		}
		if writeErr != nil {
			return writeErr
		}
		if ev.eof {
			return nil
		}
	}
}

func isAgentError(err error) bool {
	var ae *AgentError
	return errors.As(err, &ae)
}

func main() {
	rootFlag := flag.String("root", defaultWorkspaceRoot, "workspace root directory")
	cancelOnEOFFlag := flag.Bool("cancel-on-eof", false, "cancel running shell_exec if stdin reaches EOF")
	flag.Parse()

	agent, err := newAgent(*rootFlag)
	if err != nil {
		jw := newJSONLineWriter(os.Stdout)
		_ = jw.WriteError("", newAgentError(ErrPathOutsideWorkspace, "%v", err))
		os.Exit(1)
	}
	agent.cancelOnEOF = *cancelOnEOFFlag

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()

	if err := agent.serve(ctx, os.Stdin, os.Stdout); err != nil {
		os.Exit(1)
	}
}
