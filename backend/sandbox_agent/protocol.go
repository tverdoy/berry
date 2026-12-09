package main

import (
	"encoding/json"
	"fmt"
	"io"
	"sync"
)

// Стандартные коды ошибок агента песочницы.
const (
	ErrPathOutsideWorkspace = "path_outside_workspace"
	ErrNotARegularFile      = "not_a_regular_file"
	ErrFileNotFound         = "file_not_found"
	ErrFileTooLarge         = "file_too_large"
	ErrEditNotFound         = "edit_not_found"
	ErrEditAmbiguous        = "edit_ambiguous"
	ErrPatchFailed          = "patch_failed"
	ErrInvalidArguments     = "invalid_arguments"
	ErrGitFailed            = "git_failed"
	ErrGitNothingToCommit   = "git_nothing_to_commit"
	ErrExecFailed           = "exec_failed"
	ErrUnknownOp            = "unknown_op"
)

// AgentError представляет структурированную ошибку операции агента.
type AgentError struct {
	Code    string
	Message string
}

func (e *AgentError) Error() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}

func newAgentError(code, format string, args ...any) *AgentError {
	return &AgentError{
		Code:    code,
		Message: fmt.Sprintf(format, args...),
	}
}

// Request описывает один JSON-RPC запрос из stdin.
type Request struct {
	ID     string          `json:"id,omitempty"`
	Op     string          `json:"op"`
	Params json.RawMessage `json:"params,omitempty"`
}

// ResultResponse описывает финальный JSON-ответ операции.
type ResultResponse struct {
	Type      string `json:"type"`
	ID        string `json:"id,omitempty"`
	OK        bool   `json:"ok"`
	Result    any    `json:"result,omitempty"`
	ErrorCode string `json:"error_code,omitempty"`
	Error     string `json:"error,omitempty"`
}

// ChunkEvent описывает промежуточный чанк потокового вывода shell_exec.
type ChunkEvent struct {
	Type   string `json:"type"`
	ID     string `json:"id,omitempty"`
	Stream string `json:"stream"`
	Data   string `json:"data"`
}

// JSONLineWriter потокобезопасно пишет JSON-строки в stdout.
type JSONLineWriter struct {
	mu sync.Mutex
	w  io.Writer
}

func newJSONLineWriter(w io.Writer) *JSONLineWriter {
	return &JSONLineWriter{w: w}
}

func (jw *JSONLineWriter) WriteJSON(v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	data = append(data, '\n')
	jw.mu.Lock()
	defer jw.mu.Unlock()
	_, err = jw.w.Write(data)
	return err
}

func (jw *JSONLineWriter) WriteResult(id string, result any) error {
	return jw.WriteJSON(ResultResponse{
		Type:   "result",
		ID:     id,
		OK:     true,
		Result: result,
	})
}

func (jw *JSONLineWriter) WriteError(id string, err error) error {
	code := "internal_error"
	msg := err.Error()
	if ae, ok := err.(*AgentError); ok {
		code = ae.Code
		msg = ae.Message
	}
	return jw.WriteJSON(ResultResponse{
		Type:      "result",
		ID:        id,
		OK:        false,
		ErrorCode: code,
		Error:     msg,
	})
}

func (jw *JSONLineWriter) WriteChunk(id, stream, data string) error {
	return jw.WriteJSON(ChunkEvent{
		Type:   "chunk",
		ID:     id,
		Stream: stream,
		Data:   data,
	})
}

// decodeParams декодирует параметры из req.Params либо из плоского JSON-объекта запроса.
func decodeParams(rawLine []byte, req Request, dst any) error {
	payload := req.Params
	if len(payload) == 0 || string(payload) == "null" {
		payload = rawLine
	}
	if len(payload) == 0 {
		return nil
	}
	if err := json.Unmarshal(payload, dst); err != nil {
		return newAgentError(ErrInvalidArguments, "invalid parameters: %v", err)
	}
	return nil
}
