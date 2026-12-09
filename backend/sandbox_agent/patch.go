package main

import (
	"fmt"
	"strconv"
	"strings"
)

type applyPatchParams struct {
	Patch    *string `json:"patch,omitempty"`
	Diff     *string `json:"diff,omitempty"`
	MaxBytes *int    `json:"max_bytes,omitempty"`
}

type applyPatchResult struct {
	Files    []string `json:"files"`
	Created  []string `json:"created"`
	Modified []string `json:"modified"`
	Deleted  []string `json:"deleted"`
}

type diffHunkLine struct {
	op   byte // ' ', '-', '+'
	text string
}

type diffHunk struct {
	oldStart      int
	oldCount      int
	newStart      int
	newCount      int
	lines         []diffHunkLine
	oldNoNewline  bool
	newNoNewline  bool
}

type fileDiff struct {
	oldPath       string
	newPath       string
	hasDiffGitHdr bool
	hunks         []diffHunk
}

type plannedPatchOp struct {
	relPath string
	parts   []string
	kind    string // "create", "modify", "delete"
	data    []byte
	mode    uint32
}

func (a *Agent) handleApplyPatch(params applyPatchParams) (any, error) {
	patchPtr := params.Patch
	if patchPtr == nil {
		patchPtr = params.Diff
	}
	if patchPtr == nil || strings.TrimSpace(*patchPtr) == "" {
		return nil, newAgentError(ErrPatchFailed, "patch must not be empty")
	}
	maxBytes := defaultWriteMaxBytes
	if params.MaxBytes != nil {
		if *params.MaxBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_bytes must be >= 1")
		}
		maxBytes = *params.MaxBytes
	}

	diffs, err := parseUnifiedDiff(*patchPtr)
	if err != nil {
		return nil, err
	}
	if len(diffs) == 0 {
		return nil, newAgentError(ErrPatchFailed, "no file diffs found in patch")
	}

	// Фаза 1: проверяем все пути и рассчитываем все изменения в памяти до любой записи на диск.
	ops := make([]plannedPatchOp, 0, len(diffs))
	for _, fd := range diffs {
		op, err := a.planFileDiff(fd, maxBytes)
		if err != nil {
			return nil, err
		}
		ops = append(ops, op)
	}

	// Фаза 2: применяем проверенные операции на диск.
	files := make([]string, 0, len(ops))
	created := make([]string, 0)
	modified := make([]string, 0)
	deleted := make([]string, 0)

	for _, op := range ops {
		switch op.kind {
		case "create":
			if err := atomicWriteRegular(a.rootReal, op.parts, op.data, true, 0o644); err != nil {
				return nil, err
			}
			created = append(created, op.relPath)
		case "modify":
			if err := atomicWriteRegular(a.rootReal, op.parts, op.data, false, op.mode); err != nil {
				return nil, err
			}
			modified = append(modified, op.relPath)
		case "delete":
			if err := deleteRegular(a.rootReal, op.parts); err != nil {
				return nil, err
			}
			deleted = append(deleted, op.relPath)
		}
		files = append(files, op.relPath)
	}

	return applyPatchResult{
		Files:    files,
		Created:  created,
		Modified: modified,
		Deleted:  deleted,
	}, nil
}

func (a *Agent) planFileDiff(fd fileDiff, maxBytes int) (plannedPatchOp, error) {
	oldPath, newPath := normalizeDiffPaths(fd.oldPath, fd.newPath, fd.hasDiffGitHdr)
	isCreate := oldPath == "/dev/null"
	isDelete := newPath == "/dev/null"

	if isCreate && isDelete {
		return plannedPatchOp{}, newAgentError(ErrPatchFailed, "invalid diff with both old and new paths /dev/null")
	}

	if isCreate {
		parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, newPath, false)
		if err != nil {
			return plannedPatchOp{}, err
		}
		updated, err := applyHunksToLines(nil, true, fd.hunks, relPath, true)
		if err != nil {
			return plannedPatchOp{}, err
		}
		if len(updated) > maxBytes {
			return plannedPatchOp{}, newAgentError(ErrFileTooLarge, "patched file %s exceeds limit %d bytes", relPath, maxBytes)
		}
		return plannedPatchOp{
			relPath: relPath,
			parts:   parts,
			kind:    "create",
			data:    updated,
			mode:    0o644,
		}, nil
	}

	if isDelete {
		parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, oldPath, false)
		if err != nil {
			return plannedPatchOp{}, err
		}
		data, _, err := readFullRegular(a.rootReal, parts, maxBytes)
		if err != nil {
			return plannedPatchOp{}, err
		}
		origLines, hasNL := splitFileLines(string(data))
		if len(fd.hunks) > 0 {
			res, err := applyHunksToLines(origLines, hasNL, fd.hunks, relPath, false)
			if err != nil {
				return plannedPatchOp{}, err
			}
			if len(res) != 0 {
				return plannedPatchOp{}, newAgentError(ErrPatchFailed, "delete patch did not remove all content of %s", relPath)
			}
		}
		return plannedPatchOp{
			relPath: relPath,
			parts:   parts,
			kind:    "delete",
		}, nil
	}

	// Модификация существующего файла (проверяем оба пути на выход за workspace).
	if _, _, err := validateRelPath(a.rootOrig, a.rootReal, oldPath, false); err != nil {
		return plannedPatchOp{}, err
	}
	parts, relPath, err := validateRelPath(a.rootOrig, a.rootReal, newPath, false)
	if err != nil {
		return plannedPatchOp{}, err
	}
	data, mode, err := readFullRegular(a.rootReal, parts, maxBytes)
	if err != nil {
		return plannedPatchOp{}, err
	}
	origLines, hasNL := splitFileLines(string(data))
	updated, err := applyHunksToLines(origLines, hasNL, fd.hunks, relPath, false)
	if err != nil {
		return plannedPatchOp{}, err
	}
	if len(updated) > maxBytes {
		return plannedPatchOp{}, newAgentError(ErrFileTooLarge, "patched file %s exceeds limit %d bytes", relPath, maxBytes)
	}
	return plannedPatchOp{
		relPath: relPath,
		parts:   parts,
		kind:    "modify",
		data:    updated,
		mode:    mode,
	}, nil
}

func normalizeDiffPaths(oldPath, newPath string, hasDiffGitHdr bool) (string, string) {
	oldIsNull := oldPath == "/dev/null"
	newIsNull := newPath == "/dev/null"
	stripAB := hasDiffGitHdr ||
		((oldIsNull || strings.HasPrefix(oldPath, "a/")) && (newIsNull || strings.HasPrefix(newPath, "b/")))
	if stripAB {
		if !oldIsNull && strings.HasPrefix(oldPath, "a/") {
			oldPath = strings.TrimPrefix(oldPath, "a/")
		}
		if !newIsNull && strings.HasPrefix(newPath, "b/") {
			newPath = strings.TrimPrefix(newPath, "b/")
		}
	}
	return oldPath, newPath
}

func parseDiffHeaderPath(rest string) string {
	rest = strings.TrimSpace(rest)
	// Убираем необязательный timestamp после табуляции (формат GNU diff -u).
	if idx := strings.IndexByte(rest, '\t'); idx >= 0 {
		rest = rest[:idx]
	}
	rest = strings.TrimSpace(rest)
	// Снимаем кавычки, если путь заключён в "...".
	if len(rest) >= 2 && rest[0] == '"' && rest[len(rest)-1] == '"' {
		if unquoted, err := strconv.Unquote(rest); err == nil {
			return unquoted
		}
	}
	return rest
}

func parseUnifiedDiff(raw string) ([]fileDiff, error) {
	raw = strings.ReplaceAll(raw, "\r\n", "\n")
	lines := strings.Split(raw, "\n")
	var diffs []fileDiff
	i := 0
	for i < len(lines) {
		line := lines[i]
		hasDiffGit := false
		if strings.HasPrefix(line, "diff --git ") {
			hasDiffGit = true
			i++
			for i < len(lines) && !strings.HasPrefix(lines[i], "--- ") && !strings.HasPrefix(lines[i], "diff --git ") {
				i++
			}
			if i >= len(lines) || strings.HasPrefix(lines[i], "diff --git ") {
				continue
			}
			line = lines[i]
		}
		if !strings.HasPrefix(line, "--- ") {
			i++
			continue
		}
		oldPath := parseDiffHeaderPath(strings.TrimPrefix(line, "--- "))
		i++
		if i >= len(lines) || !strings.HasPrefix(lines[i], "+++ ") {
			return nil, newAgentError(ErrPatchFailed, "expected +++ header after --- %s", oldPath)
		}
		newPath := parseDiffHeaderPath(strings.TrimPrefix(lines[i], "+++ "))
		i++

		fd := fileDiff{
			oldPath:       oldPath,
			newPath:       newPath,
			hasDiffGitHdr: hasDiffGit,
		}

		for i < len(lines) {
			if strings.HasPrefix(lines[i], "diff --git ") || strings.HasPrefix(lines[i], "--- ") {
				break
			}
			if !strings.HasPrefix(lines[i], "@@ ") {
				i++
				continue
			}
			hunk, nextIdx, err := parseHunk(lines, i)
			if err != nil {
				return nil, err
			}
			fd.hunks = append(fd.hunks, hunk)
			i = nextIdx
		}
		if len(fd.hunks) == 0 && oldPath != "/dev/null" && newPath != "/dev/null" {
			return nil, newAgentError(ErrPatchFailed, "file diff for %s contains no hunks", newPath)
		}
		diffs = append(diffs, fd)
	}
	return diffs, nil
}

func parseHunk(lines []string, startIdx int) (diffHunk, int, error) {
	hdr := lines[startIdx]
	oldStart, oldCount, newStart, newCount, err := parseHunkHeader(hdr)
	if err != nil {
		return diffHunk{}, startIdx, err
	}
	h := diffHunk{
		oldStart: oldStart,
		oldCount: oldCount,
		newStart: newStart,
		newCount: newCount,
	}

	i := startIdx + 1
	oldSeen := 0
	newSeen := 0
	var lastOp byte
	for i < len(lines) {
		if oldSeen >= oldCount && newSeen >= newCount {
			// Проверяем хвостовой маркер "\ No newline at end of file".
			if strings.HasPrefix(lines[i], `\ `) {
				if lastOp == '-' || lastOp == ' ' {
					h.oldNoNewline = true
				}
				if lastOp == '+' || lastOp == ' ' {
					h.newNoNewline = true
				}
				i++
				continue
			}
			break
		}
		line := lines[i]
		if strings.HasPrefix(line, "diff --git ") || strings.HasPrefix(line, "@@ ") {
			break
		}
		if strings.HasPrefix(line, `\ `) {
			if lastOp == '-' || lastOp == ' ' {
				h.oldNoNewline = true
			}
			if lastOp == '+' || lastOp == ' ' {
				h.newNoNewline = true
			}
			i++
			continue
		}
		if line == "" {
			// Пустая строка внутри ханка допускается как контекстная строка без пробела.
			if oldSeen < oldCount && newSeen < newCount {
				h.lines = append(h.lines, diffHunkLine{op: ' ', text: ""})
				oldSeen++
				newSeen++
				lastOp = ' '
				i++
				continue
			}
			break
		}
		switch line[0] {
		case ' ':
			h.lines = append(h.lines, diffHunkLine{op: ' ', text: line[1:]})
			oldSeen++
			newSeen++
			lastOp = ' '
		case '-':
			h.lines = append(h.lines, diffHunkLine{op: '-', text: line[1:]})
			oldSeen++
			lastOp = '-'
		case '+':
			h.lines = append(h.lines, diffHunkLine{op: '+', text: line[1:]})
			newSeen++
			lastOp = '+'
		default:
			return diffHunk{}, i, newAgentError(ErrPatchFailed, "unexpected line in hunk: %q", line)
		}
		i++
	}
	if oldSeen != oldCount || newSeen != newCount {
		return diffHunk{}, i, newAgentError(
			ErrPatchFailed,
			"hunk line counts mismatch: expected -%d/+%d, got -%d/+%d",
			oldCount, newCount, oldSeen, newSeen,
		)
	}
	return h, i, nil
}

func parseHunkHeader(hdr string) (oldStart, oldCount, newStart, newCount int, err error) {
	// Формат: @@ -a[,b] +c[,d] @@[ optional]
	rest := strings.TrimPrefix(hdr, "@@ ")
	endIdx := strings.Index(rest, " @@")
	if endIdx < 0 {
		return 0, 0, 0, 0, newAgentError(ErrPatchFailed, "malformed hunk header: %s", hdr)
	}
	spec := strings.TrimSpace(rest[:endIdx])
	fields := strings.Fields(spec)
	if len(fields) != 2 || !strings.HasPrefix(fields[0], "-") || !strings.HasPrefix(fields[1], "+") {
		return 0, 0, 0, 0, newAgentError(ErrPatchFailed, "malformed hunk range: %s", hdr)
	}
	oldStart, oldCount, err = parseRange(fields[0][1:])
	if err != nil {
		return 0, 0, 0, 0, newAgentError(ErrPatchFailed, "invalid old range in %s: %v", hdr, err)
	}
	newStart, newCount, err = parseRange(fields[1][1:])
	if err != nil {
		return 0, 0, 0, 0, newAgentError(ErrPatchFailed, "invalid new range in %s: %v", hdr, err)
	}
	return oldStart, oldCount, newStart, newCount, nil
}

func parseRange(s string) (start, count int, err error) {
	if idx := strings.IndexByte(s, ','); idx >= 0 {
		start, err = strconv.Atoi(s[:idx])
		if err != nil || start < 0 {
			return 0, 0, fmt.Errorf("bad start %q", s)
		}
		count, err = strconv.Atoi(s[idx+1:])
		if err != nil || count < 0 {
			return 0, 0, fmt.Errorf("bad count %q", s)
		}
		return start, count, nil
	}
	start, err = strconv.Atoi(s)
	if err != nil || start < 0 {
		return 0, 0, fmt.Errorf("bad start %q", s)
	}
	return start, 1, nil
}

func splitFileLines(content string) ([]string, bool) {
	if content == "" {
		return nil, true
	}
	hasNL := strings.HasSuffix(content, "\n")
	trimmed := strings.TrimSuffix(content, "\n")
	return strings.Split(trimmed, "\n"), hasNL
}

func applyHunksToLines(orig []string, origHasNL bool, hunks []diffHunk, relPath string, isCreate bool) ([]byte, error) {
	lines := append([]string(nil), orig...)
	hasNL := origHasNL
	offset := 0

	for hi, h := range hunks {
		var oldChunk []string
		var newChunk []string
		for _, hl := range h.lines {
			switch hl.op {
			case ' ':
				oldChunk = append(oldChunk, hl.text)
				newChunk = append(newChunk, hl.text)
			case '-':
				oldChunk = append(oldChunk, hl.text)
			case '+':
				newChunk = append(newChunk, hl.text)
			}
		}

		var pos int
		if len(oldChunk) == 0 {
			if h.oldStart == 0 {
				pos = 0
			} else {
				pos = h.oldStart + offset
			}
			if pos < 0 {
				pos = 0
			}
			if pos > len(lines) {
				pos = len(lines)
			}
		} else {
			expected := h.oldStart - 1 + offset
			if expected < 0 {
				expected = 0
			}
			matchedPos, ok := findHunkPosition(lines, oldChunk, expected)
			if !ok {
				return nil, newAgentError(
					ErrPatchFailed,
					"hunk #%d failed to apply to %s at line %d",
					hi+1, relPath, h.oldStart,
				)
			}
			pos = matchedPos
		}

		// Заменяем срез lines[pos : pos+len(oldChunk)] на newChunk.
		next := make([]string, 0, len(lines)-len(oldChunk)+len(newChunk))
		next = append(next, lines[:pos]...)
		next = append(next, newChunk...)
		next = append(next, lines[pos+len(oldChunk):]...)
		lines = next
		offset += len(newChunk) - len(oldChunk)

		if hi == len(hunks)-1 {
			if h.newNoNewline {
				hasNL = false
			} else if isCreate || pos+len(newChunk) == len(lines) {
				if h.oldNoNewline && !h.newNoNewline {
					hasNL = true
				} else if isCreate {
					hasNL = true
				}
			}
		}
	}

	if len(lines) == 0 {
		return nil, nil
	}
	out := strings.Join(lines, "\n")
	if hasNL {
		out += "\n"
	}
	return []byte(out), nil
}

func findHunkPosition(lines, oldChunk []string, expected int) (int, bool) {
	if matchSliceAt(lines, oldChunk, expected) {
		return expected, true
	}
	// Небольшой нечёткий поиск в окне ±50 строк при условии единственного совпадения.
	const maxDrift = 50
	found := -1
	for d := 1; d <= maxDrift; d++ {
		if expected-d >= 0 && matchSliceAt(lines, oldChunk, expected-d) {
			if found >= 0 {
				return -1, false
			}
			found = expected - d
		}
		if expected+d+len(oldChunk) <= len(lines) && matchSliceAt(lines, oldChunk, expected+d) {
			if found >= 0 {
				return -1, false
			}
			found = expected + d
		}
	}
	if found >= 0 {
		return found, true
	}
	return -1, false
}

func matchSliceAt(lines, needle []string, pos int) bool {
	if pos < 0 || pos+len(needle) > len(lines) {
		return false
	}
	for i := range needle {
		if lines[pos+i] != needle[i] {
			return false
		}
	}
	return true
}
