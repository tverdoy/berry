package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unicode/utf8"
)

const (
	defaultExecTimeoutSeconds = 60.0
	minExecTimeoutSeconds     = 1.0
	maxExecTimeoutSeconds     = 600.0
	defaultExecMaxOutputBytes = 65536
	execChunkReadSize         = 16 * 1024
	minStreamCapBytes         = 512 * 1024
)

type shellExecParams struct {
	Command        string   `json:"command"`
	Cwd            string   `json:"cwd,omitempty"`
	TimeoutSeconds *float64 `json:"timeout_seconds,omitempty"`
	MaxOutputBytes *int     `json:"max_output_bytes,omitempty"`
	Stream         bool     `json:"stream,omitempty"`
}

type shellExecResult struct {
	ExitCode     int    `json:"exit_code"`
	Stdout       string `json:"stdout"`
	Stderr       string `json:"stderr"`
	Truncated    bool   `json:"truncated"`
	OmittedBytes int    `json:"omitted_bytes"`
	TimedOut     bool   `json:"timed_out"`
	DurationMs   int64  `json:"duration_ms"`
}

// HeadTailBuffer хранит первые 40% и последние 60% вывода за O(limit) памяти.
type HeadTailBuffer struct {
	limit    int
	headCap  int
	tailCap  int
	total    int
	head     []byte
	tail     []byte
	tailPos  int
	tailFull bool
}

func newHeadTailBuffer(limit int) *HeadTailBuffer {
	if limit <= 0 {
		limit = defaultExecMaxOutputBytes
	}
	headCap := limit * 40 / 100
	tailCap := limit - headCap
	return &HeadTailBuffer{
		limit:   limit,
		headCap: headCap,
		tailCap: tailCap,
	}
}

func (b *HeadTailBuffer) Write(p []byte) {
	if len(p) == 0 {
		return
	}
	b.total += len(p)

	if len(b.head) < b.headCap {
		need := b.headCap - len(b.head)
		if len(p) <= need {
			b.head = append(b.head, p...)
			return
		}
		b.head = append(b.head, p[:need]...)
		p = p[need:]
	}

	if b.tailCap <= 0 || len(p) == 0 {
		return
	}

	if len(p) >= b.tailCap {
		if len(b.tail) != b.tailCap {
			b.tail = make([]byte, b.tailCap)
		}
		copy(b.tail, p[len(p)-b.tailCap:])
		b.tailPos = 0
		b.tailFull = true
		return
	}

	if !b.tailFull {
		free := b.tailCap - len(b.tail)
		if len(p) <= free {
			b.tail = append(b.tail, p...)
			if len(b.tail) == b.tailCap {
				b.tailFull = true
				b.tailPos = 0
			}
			return
		}
		b.tail = append(b.tail, p[:free]...)
		b.tailFull = true
		b.tailPos = 0
		p = p[free:]
	}

	// Запись в кольцевой буфер хвоста.
	first := b.tailCap - b.tailPos
	if len(p) <= first {
		copy(b.tail[b.tailPos:], p)
		b.tailPos = (b.tailPos + len(p)) % b.tailCap
		return
	}
	copy(b.tail[b.tailPos:], p[:first])
	rem := p[first:]
	copy(b.tail[0:], rem)
	b.tailPos = len(rem)
}

func (b *HeadTailBuffer) orderedTail() []byte {
	if !b.tailFull {
		return b.tail
	}
	out := make([]byte, b.tailCap)
	first := copy(out, b.tail[b.tailPos:])
	copy(out[first:], b.tail[:b.tailPos])
	return out
}

// Finalize возвращает итоговый текст, признак усечения и число пропущенных байт.
func (b *HeadTailBuffer) Finalize() (text string, truncated bool, omitted int) {
	if b.total <= b.limit {
		out := make([]byte, 0, len(b.head)+len(b.tail))
		out = append(out, b.head...)
		out = append(out, b.orderedTail()...)
		return string(out), false, 0
	}

	headBytes := trimIncompleteUTF8Suffix(b.head)
	tailBytes := trimIncompleteUTF8Prefix(b.orderedTail())
	omitted = b.total - len(headBytes) - len(tailBytes)
	if omitted < 0 {
		omitted = 0
	}
	marker := fmt.Sprintf("\n[... omitted %d bytes ...]\n", omitted)
	return string(headBytes) + marker + string(tailBytes), true, omitted
}

func trimIncompleteUTF8Suffix(data []byte) []byte {
	n := len(data)
	if n == 0 {
		return data
	}
	start := n - 1
	limit := n - 4
	if limit < 0 {
		limit = 0
	}
	for start > limit && !utf8.RuneStart(data[start]) {
		start--
	}
	if utf8.RuneStart(data[start]) && !utf8.FullRune(data[start:]) {
		return data[:start]
	}
	return data
}

func trimIncompleteUTF8Prefix(data []byte) []byte {
	i := 0
	for i < len(data) && i < 3 && !utf8.RuneStart(data[i]) {
		i++
	}
	return data[i:]
}

func (a *Agent) handleShellExec(ctx context.Context, reqID string, params shellExecParams, jw *JSONLineWriter) (any, error) {
	if params.Command == "" {
		return nil, newAgentError(ErrInvalidArguments, "command must not be empty")
	}

	timeoutSec := defaultExecTimeoutSeconds
	if params.TimeoutSeconds != nil {
		timeoutSec = *params.TimeoutSeconds
	}
	if timeoutSec < minExecTimeoutSeconds || timeoutSec > maxExecTimeoutSeconds {
		return nil, newAgentError(
			ErrInvalidArguments,
			"timeout_seconds must be between %.0f and %.0f",
			minExecTimeoutSeconds,
			maxExecTimeoutSeconds,
		)
	}

	maxOutputBytes := defaultExecMaxOutputBytes
	if params.MaxOutputBytes != nil {
		if *params.MaxOutputBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_output_bytes must be >= 1")
		}
		maxOutputBytes = *params.MaxOutputBytes
	}

	workDir := a.rootReal
	if params.Cwd != "" {
		cwdParts, _, err := validateRelPath(a.rootOrig, a.rootReal, params.Cwd, true)
		if err != nil {
			return nil, err
		}
		workDir, err = verifySafeDir(a.rootReal, cwdParts)
		if err != nil {
			return nil, err
		}
	}

	rOut, wOut, err := os.Pipe()
	if err != nil {
		return nil, newAgentError(ErrExecFailed, "cannot create stdout pipe: %v", err)
	}
	rErr, wErr, err := os.Pipe()
	if err != nil {
		_ = rOut.Close()
		_ = wOut.Close()
		return nil, newAgentError(ErrExecFailed, "cannot create stderr pipe: %v", err)
	}

	cmd := exec.Command("sh", "-c", params.Command)
	cmd.Dir = workDir
	cmd.Stdin = nil
	cmd.Stdout = wOut
	cmd.Stderr = wErr
	// Запускаем в отдельной группе процессов, чтобы гарантированно убивать всю ветку -pgid.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	started := time.Now()
	if startErr := cmd.Start(); startErr != nil {
		_ = rOut.Close()
		_ = wOut.Close()
		_ = rErr.Close()
		_ = wErr.Close()
		return nil, newAgentError(ErrExecFailed, "failed to start command: %v", startErr)
	}
	// Закрываем писателей в родителе, чтобы читатели увидели EOF после завершения группы.
	_ = wOut.Close()
	_ = wErr.Close()

	pgid := cmd.Process.Pid
	runCtx, cancel := context.WithTimeout(ctx, time.Duration(timeoutSec*float64(time.Second)))
	defer cancel()

	var timedOut atomic.Bool
	waitDone := make(chan struct{})
	go func() {
		select {
		case <-runCtx.Done():
			if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
				timedOut.Store(true)
			}
			_ = syscall.Kill(-pgid, syscall.SIGKILL)
		case <-waitDone:
		}
	}()

	stdoutBuf := newHeadTailBuffer(maxOutputBytes)
	stderrBuf := newHeadTailBuffer(maxOutputBytes)

	streamCap := maxOutputBytes * 4
	if streamCap < minStreamCapBytes {
		streamCap = minStreamCapBytes
	}
	var streamedBytes atomic.Int64

	readPipe := func(r *os.File, streamName string, ht *HeadTailBuffer) {
		defer r.Close()
		buf := make([]byte, execChunkReadSize)
		var carry []byte
		for {
			n, readErr := r.Read(buf)
			if n > 0 {
				chunk := buf[:n]
				ht.Write(chunk)
				if params.Stream && jw != nil {
					prev := streamedBytes.Add(int64(n))
					if prev-int64(n) < int64(streamCap) {
						combined := chunk
						if len(carry) > 0 {
							combined = append(carry, chunk...)
							carry = nil
						}
						emit := trimIncompleteUTF8Suffix(combined)
						if len(emit) < len(combined) {
							carry = append([]byte(nil), combined[len(emit):]...)
						}
						if len(emit) > 0 {
							if wErr := jw.WriteChunk(reqID, streamName, string(emit)); wErr != nil {
								// Канал вывода закрыт клиентом: прерываем процессную группу.
								cancel()
							}
						}
					}
				}
			}
			if readErr != nil {
				if params.Stream && jw != nil && len(carry) > 0 {
					_ = jw.WriteChunk(reqID, streamName, string(carry))
				}
				return
			}
		}
	}

	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		readPipe(rOut, "stdout", stdoutBuf)
	}()
	go func() {
		defer wg.Done()
		readPipe(rErr, "stderr", stderrBuf)
	}()

	waitErr := cmd.Wait()
	close(waitDone)
	// Добиваем оставшихся фоновых потомков в группе, чтобы не было утечек и зависаний pipe.
	_ = syscall.Kill(-pgid, syscall.SIGKILL)
	wg.Wait()

	durationMs := time.Since(started).Milliseconds()
	wasTimedOut := timedOut.Load()

	exitCode := 0
	if wasTimedOut {
		exitCode = 124
	} else if waitErr != nil {
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			if ws, ok := exitErr.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
				exitCode = 128 + int(ws.Signal())
			} else {
				exitCode = exitErr.ExitCode()
			}
		} else {
			exitCode = -1
		}
	}

	stdoutStr, stdoutTrunc, stdoutOmitted := stdoutBuf.Finalize()
	stderrStr, stderrTrunc, stderrOmitted := stderrBuf.Finalize()

	return shellExecResult{
		ExitCode:     exitCode,
		Stdout:       stdoutStr,
		Stderr:       stderrStr,
		Truncated:    stdoutTrunc || stderrTrunc,
		OmittedBytes: stdoutOmitted + stderrOmitted,
		TimedOut:     wasTimedOut,
		DurationMs:   durationMs,
	}, nil
}
