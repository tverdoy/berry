package main

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"path"
	"strconv"
	"strings"
	"syscall"
	"unicode/utf8"
)

const (
	defaultReadLimitLines = 200
	maxReadLimitLines     = 2000
	defaultReadMaxBytes   = 100 * 1024  // 100 KiB
	defaultWriteMaxBytes  = 1024 * 1024 // 1 MiB
)

type readFileParams struct {
	Path       string `json:"path"`
	OffsetLine *int   `json:"offset_line,omitempty"`
	LimitLines *int   `json:"limit_lines,omitempty"`
	MaxBytes   *int   `json:"max_bytes,omitempty"`
}

type readFileResult struct {
	Path       string `json:"path"`
	Content    string `json:"content"`
	TotalLines int    `json:"total_lines"`
	StartLine  int    `json:"start_line"`
	EndLine    int    `json:"end_line"`
	Truncated  bool   `json:"truncated"`
}

type editFileParams struct {
	Path       string  `json:"path"`
	OldText    *string `json:"old_text,omitempty"`
	NewText    *string `json:"new_text,omitempty"`
	OldString  *string `json:"old_string,omitempty"`
	NewString  *string `json:"new_string,omitempty"`
	ReplaceAll bool    `json:"replace_all,omitempty"`
	MaxBytes   *int    `json:"max_bytes,omitempty"`
}

type editFileResult struct {
	Path         string `json:"path"`
	Replacements int    `json:"replacements"`
	BytesWritten int    `json:"bytes_written"`
}

type writeFileParams struct {
	Path     string  `json:"path"`
	Content  *string `json:"content,omitempty"`
	MaxBytes *int    `json:"max_bytes,omitempty"`
}

type writeFileResult struct {
	Path         string `json:"path"`
	BytesWritten int    `json:"bytes_written"`
}

type deleteFileParams struct {
	Path string `json:"path"`
}

type deleteFileResult struct {
	Path    string `json:"path"`
	Deleted bool   `json:"deleted"`
}

type moveFileParams struct {
	Src string `json:"src"`
	Dst string `json:"dst"`
}

type moveFileResult struct {
	Src   string `json:"src"`
	Dst   string `json:"dst"`
	Moved bool   `json:"moved"`
}

// mapOpenError преобразует системную ошибку открытия файла в структурированную ошибку агента.
func mapOpenError(err error, relPath string) error {
	if errors.Is(err, syscall.ELOOP) {
		return newAgentError(ErrPathOutsideWorkspace, "symlink is not allowed: %s", relPath)
	}
	if errors.Is(err, syscall.ENOENT) {
		return newAgentError(ErrFileNotFound, "file not found: %s", relPath)
	}
	if errors.Is(err, syscall.EISDIR) || errors.Is(err, syscall.ENOTDIR) || errors.Is(err, syscall.ENXIO) {
		return newAgentError(ErrNotARegularFile, "path is not a regular file: %s", relPath)
	}
	return newAgentError(ErrExecFailed, "cannot open file %s: %v", relPath, err)
}

// validateRelPath проверяет путь на выход за пределы root, наличие NUL, .. и доступ к .git.
func validateRelPath(rootOrig, rootReal, rawPath string, allowRoot bool) ([]string, string, error) {
	if strings.ContainsRune(rawPath, '\x00') {
		return nil, "", newAgentError(ErrPathOutsideWorkspace, "NUL byte in path is not allowed")
	}
	if rawPath == "" {
		if allowRoot {
			return nil, ".", nil
		}
		return nil, "", newAgentError(ErrInvalidArguments, "path must not be empty")
	}

	var relRaw string
	if strings.HasPrefix(rawPath, "/") {
		cleanedAbs := path.Clean(rawPath)
		switch {
		case cleanedAbs == rootOrig || cleanedAbs == rootReal:
			if allowRoot {
				return nil, ".", nil
			}
			return nil, "", newAgentError(ErrNotARegularFile, "path points to workspace root directory")
		case strings.HasPrefix(cleanedAbs, rootOrig+"/"):
			relRaw = strings.TrimPrefix(cleanedAbs, rootOrig+"/")
		case strings.HasPrefix(cleanedAbs, rootReal+"/"):
			relRaw = strings.TrimPrefix(cleanedAbs, rootReal+"/")
		default:
			return nil, "", newAgentError(ErrPathOutsideWorkspace, "path is outside workspace: %s", rawPath)
		}
	} else {
		relRaw = rawPath
	}

	// Проверяем исходные сегменты до Clean, чтобы пресечь обход через .git/../...
	for _, seg := range strings.Split(relRaw, "/") {
		if strings.EqualFold(seg, ".git") {
			return nil, "", newAgentError(ErrPathOutsideWorkspace, "access to .git is forbidden")
		}
	}

	cleaned := path.Clean(relRaw)
	if cleaned == ".." || strings.HasPrefix(cleaned, "../") {
		return nil, "", newAgentError(ErrPathOutsideWorkspace, "path escapes workspace: %s", rawPath)
	}
	if cleaned == "." {
		if allowRoot {
			return nil, ".", nil
		}
		return nil, "", newAgentError(ErrNotARegularFile, "path points to workspace root directory")
	}

	rawParts := strings.Split(cleaned, "/")
	parts := make([]string, 0, len(rawParts))
	for _, p := range rawParts {
		if p == "" || p == "." {
			continue
		}
		if p == ".." {
			return nil, "", newAgentError(ErrPathOutsideWorkspace, "path escapes workspace: %s", rawPath)
		}
		if strings.EqualFold(p, ".git") {
			return nil, "", newAgentError(ErrPathOutsideWorkspace, "access to .git is forbidden")
		}
		parts = append(parts, p)
	}
	if len(parts) == 0 {
		if allowRoot {
			return nil, ".", nil
		}
		return nil, "", newAgentError(ErrNotARegularFile, "path points to workspace root directory")
	}
	return parts, strings.Join(parts, "/"), nil
}

func (a *Agent) handleReadFile(params readFileParams) (any, error) {
	parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, false)
	if err != nil {
		return nil, err
	}

	rangeSpecified := params.OffsetLine != nil || params.LimitLines != nil
	offsetLine := 1
	if params.OffsetLine != nil {
		if *params.OffsetLine < 1 {
			return nil, newAgentError(ErrInvalidArguments, "offset_line must be >= 1")
		}
		offsetLine = *params.OffsetLine
	}
	limitLines := defaultReadLimitLines
	if params.LimitLines != nil {
		if *params.LimitLines < 1 {
			return nil, newAgentError(ErrInvalidArguments, "limit_lines must be >= 1")
		}
		limitLines = *params.LimitLines
		if limitLines > maxReadLimitLines {
			limitLines = maxReadLimitLines
		}
	}
	maxBytes := defaultReadMaxBytes
	if params.MaxBytes != nil {
		if *params.MaxBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_bytes must be >= 1")
		}
		maxBytes = *params.MaxBytes
	}

	f, size, _, err := openRegularForRead(a.rootReal, parts)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	if !rangeSpecified && size > int64(maxBytes) {
		return nil, newAgentError(
			ErrFileTooLarge,
			"file is too large (%d bytes > %d bytes limit); specify offset_line and limit_lines to read a line range",
			size,
			maxBytes,
		)
	}

	if size == 0 {
		return readFileResult{
			Path:       relPath,
			Content:    "",
			TotalLines: 0,
			StartLine:  0,
			EndLine:    0,
			Truncated:  false,
		}, nil
	}

	reader := bufio.NewReaderSize(f, 32*1024)
	var out strings.Builder
	totalLines := 0
	startLine := 0
	endLine := 0
	collectedBytes := 0
	byteTruncated := false
	targetEnd := offsetLine + limitLines - 1

	for {
		lineBytes, readErr := reader.ReadBytes('\n')
		if len(lineBytes) == 0 && errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil && !errors.Is(readErr, io.EOF) {
			return nil, newAgentError(ErrExecFailed, "read failed: %v", readErr)
		}

		totalLines++
		if !byteTruncated && totalLines >= offsetLine && totalLines <= targetEnd {
			trimmed := bytes.TrimSuffix(lineBytes, []byte{'\n'})
			trimmed = bytes.TrimSuffix(trimmed, []byte{'\r'})
			lineStr := string(trimmed)
			prefix := strconv.Itoa(totalLines) + ": "
			sepLen := 0
			if out.Len() > 0 {
				sepLen = 1
			}
			needed := sepLen + len(prefix) + len(lineStr)
			if collectedBytes+needed > maxBytes {
				if out.Len() == 0 {
					// Даже первая строка длиннее max_bytes: аккуратно обрезаем по границе UTF-8.
					budget := maxBytes - len(prefix)
					if budget < 0 {
						budget = 0
					}
					lineStr = truncateUTF8Prefix(lineStr, budget)
					out.WriteString(prefix)
					out.WriteString(lineStr)
					startLine = totalLines
					endLine = totalLines
					collectedBytes = out.Len()
				}
				byteTruncated = true
			} else {
				if out.Len() > 0 {
					out.WriteByte('\n')
				}
				out.WriteString(prefix)
				out.WriteString(lineStr)
				if startLine == 0 {
					startLine = totalLines
				}
				endLine = totalLines
				collectedBytes += needed
			}
		}

		if errors.Is(readErr, io.EOF) {
			break
		}
		// После завершения нужного окна быстро досчитываем оставшиеся строки блоками.
		if byteTruncated || totalLines >= targetEnd {
			rem, countErr := countRemainingLines(reader)
			if countErr != nil {
				return nil, newAgentError(ErrExecFailed, "read failed: %v", countErr)
			}
			totalLines += rem
			break
		}
	}

	truncated := byteTruncated || (endLine > 0 && endLine < totalLines)
	if startLine == 0 && offsetLine <= totalLines {
		startLine = offsetLine
	}

	return readFileResult{
		Path:       relPath,
		Content:    out.String(),
		TotalLines: totalLines,
		StartLine:  startLine,
		EndLine:    endLine,
		Truncated:  truncated,
	}, nil
}

// countRemainingLines быстро считает оставшиеся строки в потоке после прочитанного окна.
func countRemainingLines(r *bufio.Reader) (int, error) {
	buf := make([]byte, 32*1024)
	lines := 0
	var lastByte byte
	sawAny := false
	for {
		n, err := r.Read(buf)
		if n > 0 {
			sawAny = true
			chunk := buf[:n]
			lines += bytes.Count(chunk, []byte{'\n'})
			lastByte = chunk[n-1]
		}
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return 0, err
		}
	}
	if sawAny && lastByte != '\n' {
		lines++
	}
	return lines, nil
}

// truncateUTF8Prefix обрезает строку не длиннее maxBytes без разрыва руны UTF-8.
func truncateUTF8Prefix(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	if maxBytes <= 0 {
		return ""
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}

// readFullRegular читает регулярный файл целиком с проверкой лимита maxBytes.
func readFullRegular(rootReal string, parts []string, maxBytes int) ([]byte, uint32, error) {
	f, size, mode, err := openRegularForRead(rootReal, parts)
	if err != nil {
		return nil, 0, err
	}
	defer f.Close()

	if size > int64(maxBytes) {
		return nil, 0, newAgentError(ErrFileTooLarge, "file size %d exceeds limit %d bytes", size, maxBytes)
	}
	data, err := io.ReadAll(io.LimitReader(f, int64(maxBytes)+1))
	if err != nil {
		return nil, 0, newAgentError(ErrExecFailed, "read failed: %v", err)
	}
	if len(data) > maxBytes {
		return nil, 0, newAgentError(ErrFileTooLarge, "file exceeds limit %d bytes", maxBytes)
	}
	return data, mode, nil
}

func (a *Agent) handleEditFile(params editFileParams) (any, error) {
	parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, false)
	if err != nil {
		return nil, err
	}

	oldPtr := params.OldText
	if oldPtr == nil {
		oldPtr = params.OldString
	}
	newPtr := params.NewText
	if newPtr == nil {
		newPtr = params.NewString
	}
	if oldPtr == nil || *oldPtr == "" {
		return nil, newAgentError(ErrInvalidArguments, "old_text must not be empty")
	}
	if newPtr == nil {
		return nil, newAgentError(ErrInvalidArguments, "new_text is required")
	}

	maxBytes := defaultWriteMaxBytes
	if params.MaxBytes != nil {
		if *params.MaxBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_bytes must be >= 1")
		}
		maxBytes = *params.MaxBytes
	}

	data, mode, err := readFullRegular(a.rootReal, parts, maxBytes)
	if err != nil {
		return nil, err
	}

	content := string(data)
	oldText := *oldPtr
	newText := *newPtr
	count := strings.Count(content, oldText)
	if count == 0 {
		return nil, newAgentError(ErrEditNotFound, "old_text was not found in %s", relPath)
	}
	if count > 1 && !params.ReplaceAll {
		return nil, newAgentError(
			ErrEditAmbiguous,
			"old_text matched %d times in %s; provide more context or set replace_all=true",
			count,
			relPath,
		)
	}

	var updated string
	var replacements int
	if params.ReplaceAll {
		updated = strings.ReplaceAll(content, oldText, newText)
		replacements = count
	} else {
		updated = strings.Replace(content, oldText, newText, 1)
		replacements = 1
	}

	updatedBytes := []byte(updated)
	if len(updatedBytes) > maxBytes {
		return nil, newAgentError(ErrFileTooLarge, "edited file size %d exceeds limit %d bytes", len(updatedBytes), maxBytes)
	}

	if err := atomicWriteRegular(a.rootReal, parts, updatedBytes, false, mode); err != nil {
		return nil, err
	}

	return editFileResult{
		Path:         relPath,
		Replacements: replacements,
		BytesWritten: len(updatedBytes),
	}, nil
}

func (a *Agent) handleWriteFile(params writeFileParams) (any, error) {
	parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, false)
	if err != nil {
		return nil, err
	}
	if params.Content == nil {
		return nil, newAgentError(ErrInvalidArguments, "content is required")
	}
	maxBytes := defaultWriteMaxBytes
	if params.MaxBytes != nil {
		if *params.MaxBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_bytes must be >= 1")
		}
		maxBytes = *params.MaxBytes
	}

	data := []byte(*params.Content)
	if len(data) > maxBytes {
		return nil, newAgentError(ErrFileTooLarge, "content size %d exceeds limit %d bytes", len(data), maxBytes)
	}

	if err := atomicWriteRegular(a.rootReal, parts, data, true, 0); err != nil {
		return nil, err
	}

	return writeFileResult{
		Path:         relPath,
		BytesWritten: len(data),
	}, nil
}

func (a *Agent) handleDeleteFile(params deleteFileParams) (any, error) {
	parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, false)
	if err != nil {
		return nil, err
	}
	if err := deleteRegular(a.rootReal, parts); err != nil {
		return nil, err
	}
	return deleteFileResult{
		Path:    relPath,
		Deleted: true,
	}, nil
}

func (a *Agent) handleMoveFile(params moveFileParams) (any, error) {
	srcParts, srcRel, err := validateRelPath(a.rootOrig, a.rootReal, params.Src, false)
	if err != nil {
		return nil, err
	}
	dstParts, dstRel, err := validateRelPath(a.rootOrig, a.rootReal, params.Dst, false)
	if err != nil {
		return nil, err
	}
	if err := moveRegular(a.rootReal, srcParts, dstParts); err != nil {
		return nil, err
	}
	return moveFileResult{
		Src:   srcRel,
		Dst:   dstRel,
		Moved: true,
	}, nil
}
