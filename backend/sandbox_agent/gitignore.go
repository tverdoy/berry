package main

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

const (
	defaultGlobMaxResults   = 200
	maxGlobResults          = 5000
	defaultGrepMaxResults   = 100
	maxGrepResults          = 2000
	defaultGrepMaxFileBytes = 1024 * 1024 // 1 MiB
	binaryCheckBytes        = 8 * 1024    // 8 KiB
	maxMatchedLineBytes     = 4096
)

type globFilesParams struct {
	Pattern    string `json:"pattern"`
	Path       string `json:"path,omitempty"`
	MaxResults *int   `json:"max_results,omitempty"`
}

type globFilesResult struct {
	Files        []string `json:"files"`
	TotalMatched int      `json:"total_matched"`
	Truncated    bool     `json:"truncated"`
}

type grepSearchParams struct {
	Pattern         string `json:"pattern"`
	Path            string `json:"path,omitempty"`
	Glob            string `json:"glob,omitempty"`
	CaseInsensitive bool   `json:"case_insensitive,omitempty"`
	MaxResults      *int   `json:"max_results,omitempty"`
	MaxFileBytes    *int   `json:"max_file_bytes,omitempty"`
}

type grepMatch struct {
	Path string `json:"path"`
	Line int    `json:"line"`
	Text string `json:"text"`
}

type grepSearchResult struct {
	Matches      []grepMatch `json:"matches"`
	TotalMatches int         `json:"total_matches"`
	Truncated    bool        `json:"truncated"`
}

type ignoreRule struct {
	baseDir  string // относительный путь каталога .gitignore ("" для корня)
	pattern  string
	negated  bool
	dirOnly  bool
	anchored bool
}

type ignoreMatcher struct {
	rules []ignoreRule
}

func (m *ignoreMatcher) cloneAndExtend(baseDir string, added []ignoreRule) *ignoreMatcher {
	if len(added) == 0 {
		return m
	}
	next := make([]ignoreRule, len(m.rules)+len(added))
	copy(next, m.rules)
	copy(next[len(m.rules):], added)
	return &ignoreMatcher{rules: next}
}

func (m *ignoreMatcher) isIgnored(relPath string, isDir bool) bool {
	if m == nil || len(m.rules) == 0 {
		return false
	}
	ignored := false
	for _, r := range m.rules {
		if r.dirOnly && !isDir {
			continue
		}
		var subRel string
		if r.baseDir == "" {
			subRel = relPath
		} else {
			prefix := r.baseDir + "/"
			if !strings.HasPrefix(relPath, prefix) {
				continue
			}
			subRel = strings.TrimPrefix(relPath, prefix)
		}
		var matched bool
		if r.anchored {
			matched = matchGlob(r.pattern, subRel)
		} else {
			matched = matchSegment(r.pattern, path.Base(subRel))
		}
		if matched {
			ignored = !r.negated
		}
	}
	return ignored
}

func loadGitignoreRules(rootReal string, dirParts []string) []ignoreRule {
	ignoreParts := append(append([]string(nil), dirParts...), ".gitignore")
	data, _, err := readFullRegular(rootReal, ignoreParts, 256*1024)
	if err != nil {
		return nil
	}
	baseDir := strings.Join(dirParts, "/")
	return parseGitignoreContent(baseDir, string(data))
}

func parseGitignoreContent(baseDir, content string) []ignoreRule {
	lines := strings.Split(content, "\n")
	rules := make([]ignoreRule, 0, len(lines))
	for _, rawLine := range lines {
		line := strings.TrimSuffix(rawLine, "\r")
		line = trimUnescapedTrailingSpaces(line)
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "#") {
			continue
		}
		negated := false
		if strings.HasPrefix(line, "!") {
			negated = true
			line = line[1:]
		} else if strings.HasPrefix(line, `\#`) || strings.HasPrefix(line, `\!`) {
			line = line[1:]
		}
		if line == "" {
			continue
		}
		dirOnly := false
		if strings.HasSuffix(line, "/") {
			dirOnly = true
			line = strings.TrimRight(line, "/")
		}
		if line == "" {
			continue
		}
		anchored := false
		if strings.HasPrefix(line, "/") {
			anchored = true
			line = strings.TrimLeft(line, "/")
		}
		if strings.Contains(line, "/") {
			anchored = true
		}
		if line == "" {
			continue
		}
		rules = append(rules, ignoreRule{
			baseDir:  baseDir,
			pattern:  line,
			negated:  negated,
			dirOnly:  dirOnly,
			anchored: anchored,
		})
	}
	return rules
}

func trimUnescapedTrailingSpaces(s string) string {
	end := len(s)
	for end > 0 && s[end-1] == ' ' {
		if end >= 2 && s[end-2] == '\\' {
			// Экранированный пробел сохраняем, убирая обратный слеш.
			return s[:end-2] + " "
		}
		end--
	}
	return s[:end]
}

// matchGlob сопоставляет путь с glob-шаблоном (поддержка **, *, ?, [...]) за полиномиальное время.
func matchGlob(pattern, target string) bool {
	pattern = strings.TrimPrefix(pattern, "./")
	pattern = strings.TrimPrefix(pattern, "/")
	target = strings.TrimPrefix(target, "./")
	target = strings.TrimPrefix(target, "/")

	pSegs := splitNonEmpty(pattern)
	tSegs := splitNonEmpty(target)

	m := len(pSegs)
	n := len(tSegs)
	dp := make([][]bool, m+1)
	for i := range dp {
		dp[i] = make([]bool, n+1)
	}
	dp[0][0] = true
	for i := 1; i <= m; i++ {
		if pSegs[i-1] == "**" {
			dp[i][0] = dp[i-1][0]
		}
	}
	for i := 1; i <= m; i++ {
		for j := 1; j <= n; j++ {
			if pSegs[i-1] == "**" {
				// ** соответствует 0 сегментам (dp[i-1][j]) или 1+ сегментам (dp[i][j-1]).
				dp[i][j] = dp[i-1][j] || dp[i][j-1]
			} else if dp[i-1][j-1] && matchSegment(pSegs[i-1], tSegs[j-1]) {
				dp[i][j] = true
			}
		}
	}
	return dp[m][n]
}

func splitNonEmpty(s string) []string {
	if s == "" {
		return nil
	}
	raw := strings.Split(s, "/")
	out := make([]string, 0, len(raw))
	for _, seg := range raw {
		if seg != "" && seg != "." {
			out = append(out, seg)
		}
	}
	return out
}

// matchSegment сопоставляет один сегмент пути с шаблоном (*, ?, [...]) без экспоненциального перебора.
func matchSegment(pat, name string) bool {
	p := []rune(pat)
	s := []rune(name)
	tokens := parseSegmentTokens(p)
	m := len(tokens)
	n := len(s)

	prev := make([]bool, n+1)
	curr := make([]bool, n+1)
	prev[0] = true

	for i := 0; i < m; i++ {
		tok := tokens[i]
		for j := range curr {
			curr[j] = false
		}
		if tok.kind == segStar {
			curr[0] = prev[0]
			for j := 1; j <= n; j++ {
				curr[j] = prev[j] || curr[j-1]
			}
		} else {
			for j := 1; j <= n; j++ {
				if prev[j-1] && tok.matches(s[j-1]) {
					curr[j] = true
				}
			}
		}
		prev, curr = curr, prev
	}
	return prev[n]
}

const (
	segLiteral = iota
	segAny
	segStar
	segClass
)

type segRange struct {
	lo, hi rune
}

type segToken struct {
	kind    int
	ch      rune
	negated bool
	ranges  []segRange
}

func (t segToken) matches(r rune) bool {
	switch t.kind {
	case segLiteral:
		return r == t.ch
	case segAny:
		return true
	case segClass:
		hit := false
		for _, rg := range t.ranges {
			if r >= rg.lo && r <= rg.hi {
				hit = true
				break
			}
		}
		if t.negated {
			return !hit
		}
		return hit
	default:
		return false
	}
}

func parseSegmentTokens(p []rune) []segToken {
	tokens := make([]segToken, 0, len(p))
	for i := 0; i < len(p); i++ {
		switch p[i] {
		case '*':
			if len(tokens) == 0 || tokens[len(tokens)-1].kind != segStar {
				tokens = append(tokens, segToken{kind: segStar})
			}
		case '?':
			tokens = append(tokens, segToken{kind: segAny})
		case '\\':
			if i+1 < len(p) {
				i++
				tokens = append(tokens, segToken{kind: segLiteral, ch: p[i]})
			} else {
				tokens = append(tokens, segToken{kind: segLiteral, ch: '\\'})
			}
		case '[':
			tok, nextIdx, ok := parseCharClass(p, i)
			if ok {
				tokens = append(tokens, tok)
				i = nextIdx
			} else {
				tokens = append(tokens, segToken{kind: segLiteral, ch: '['})
			}
		default:
			tokens = append(tokens, segToken{kind: segLiteral, ch: p[i]})
		}
	}
	return tokens
}

func parseCharClass(p []rune, start int) (segToken, int, bool) {
	i := start + 1
	if i >= len(p) {
		return segToken{}, start, false
	}
	negated := false
	if p[i] == '!' || p[i] == '^' {
		negated = true
		i++
	}
	var ranges []segRange
	first := true
	for i < len(p) {
		if p[i] == ']' && !first {
			return segToken{kind: segClass, negated: negated, ranges: ranges}, i, true
		}
		first = false
		lo := p[i]
		if lo == '\\' && i+1 < len(p) {
			i++
			lo = p[i]
		}
		if i+2 < len(p) && p[i+1] == '-' && p[i+2] != ']' {
			hi := p[i+2]
			if hi == '\\' && i+3 < len(p) {
				i += 3
				hi = p[i]
			} else {
				i += 2
			}
			if lo <= hi {
				ranges = append(ranges, segRange{lo: lo, hi: hi})
			} else {
				ranges = append(ranges, segRange{lo: hi, hi: lo})
			}
		} else {
			ranges = append(ranges, segRange{lo: lo, hi: lo})
		}
		i++
	}
	return segToken{}, start, false
}

// walkWorkspaceFiles обходит дерево каталогов с учётом .gitignore, пропуская .git, симлинки и нерегулярные файлы.
func (a *Agent) walkWorkspaceFiles(
	startParts []string,
	visit func(relParts []string, relPath string) (stop bool, err error),
) error {
	// Загружаем .gitignore от корня до стартового каталога включительно.
	matcher := &ignoreMatcher{}
	matcher = matcher.cloneAndExtend("", loadGitignoreRules(a.rootReal, nil))
	for i := 1; i <= len(startParts); i++ {
		prefixParts := startParts[:i]
		prefixRel := strings.Join(prefixParts, "/")
		matcher = matcher.cloneAndExtend(prefixRel, loadGitignoreRules(a.rootReal, prefixParts))
	}

	var walk func(dirParts []string, curMatcher *ignoreMatcher) (bool, error)
	walk = func(dirParts []string, curMatcher *ignoreMatcher) (bool, error) {
		dirAbs := a.rootReal
		if len(dirParts) > 0 {
			dirAbs = filepath.Join(append([]string{a.rootReal}, dirParts...)...)
		}
		entries, err := os.ReadDir(dirAbs)
		if err != nil {
			if os.IsPermission(err) {
				return false, nil
			}
			return false, newAgentError(ErrExecFailed, "cannot read directory %s: %v", strings.Join(dirParts, "/"), err)
		}
		sort.Slice(entries, func(i, j int) bool {
			return entries[i].Name() < entries[j].Name()
		})

		for _, entry := range entries {
			name := entry.Name()
			if strings.EqualFold(name, ".git") {
				continue
			}
			// Никогда не следуем симлинкам при обходе.
			if entry.Type()&os.ModeSymlink != 0 {
				continue
			}
			childParts := make([]string, len(dirParts)+1)
			copy(childParts, dirParts)
			childParts[len(dirParts)] = name
			childRel := strings.Join(childParts, "/")

			if entry.IsDir() {
				if curMatcher.isIgnored(childRel, true) {
					continue
				}
				childMatcher := curMatcher.cloneAndExtend(childRel, loadGitignoreRules(a.rootReal, childParts))
				stop, err := walk(childParts, childMatcher)
				if err != nil || stop {
					return stop, err
				}
				continue
			}

			// Пропускаем FIFO, сокеты, устройства: допускаются только обычные файлы.
			if !entry.Type().IsRegular() {
				continue
			}
			if curMatcher.isIgnored(childRel, false) {
				continue
			}
			stop, err := visit(childParts, childRel)
			if err != nil || stop {
				return stop, err
			}
		}
		return false, nil
	}

	_, err := walk(startParts, matcher)
	return err
}

func (a *Agent) handleGlobFiles(params globFilesParams) (any, error) {
	if strings.TrimSpace(params.Pattern) == "" {
		return nil, newAgentError(ErrInvalidArguments, "pattern must not be empty")
	}
	maxResults := defaultGlobMaxResults
	if params.MaxResults != nil {
		if *params.MaxResults < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_results must be >= 1")
		}
		maxResults = *params.MaxResults
		if maxResults > maxGlobResults {
			maxResults = maxGlobResults
		}
	}

	startParts, startRel, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, true)
	if err != nil {
		return nil, err
	}
	if _, err := verifySafeDir(a.rootReal, startParts); err != nil {
		return nil, err
	}

	files := make([]string, 0)
	truncated := false
	prefix := ""
	if startRel != "." && startRel != "" {
		prefix = startRel + "/"
	}

	err = a.walkWorkspaceFiles(startParts, func(_ []string, relPath string) (bool, error) {
		relToStart := relPath
		if prefix != "" {
			relToStart = strings.TrimPrefix(relPath, prefix)
		}
		if matchGlob(params.Pattern, relToStart) {
			if len(files) >= maxResults {
				truncated = true
				return true, nil
			}
			files = append(files, relPath)
		}
		return false, nil
	})
	if err != nil {
		return nil, err
	}

	return globFilesResult{
		Files:        files,
		TotalMatched: len(files),
		Truncated:    truncated,
	}, nil
}

func (a *Agent) handleGrepSearch(params grepSearchParams) (any, error) {
	if params.Pattern == "" {
		return nil, newAgentError(ErrInvalidArguments, "pattern must not be empty")
	}
	expr := params.Pattern
	if params.CaseInsensitive {
		expr = "(?i:" + expr + ")"
	}
	// Стандартный пакет regexp использует RE2 (линейное время, устойчив к ReDoS).
	re, err := regexp.Compile(expr)
	if err != nil {
		return nil, newAgentError(ErrInvalidArguments, "invalid regular expression: %v", err)
	}

	maxResults := defaultGrepMaxResults
	if params.MaxResults != nil {
		if *params.MaxResults < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_results must be >= 1")
		}
		maxResults = *params.MaxResults
		if maxResults > maxGrepResults {
			maxResults = maxGrepResults
		}
	}
	maxFileBytes := defaultGrepMaxFileBytes
	if params.MaxFileBytes != nil {
		if *params.MaxFileBytes < 1 {
			return nil, newAgentError(ErrInvalidArguments, "max_file_bytes must be >= 1")
		}
		maxFileBytes = *params.MaxFileBytes
	}

	startParts, startRel, err := validateRelPath(a.rootOrig, a.rootReal, params.Path, true)
	if err != nil {
		return nil, err
	}

	matches := make([]grepMatch, 0)
	truncated := false

	searchOneFile := func(fileParts []string, relPath string) (bool, error) {
		f, size, _, openErr := openRegularForRead(a.rootReal, fileParts)
		if openErr != nil {
			// Если файл исчез или стал недоступен при обходе каталога, пропускаем.
			return false, nil
		}
		defer f.Close()

		if size == 0 || size > int64(maxFileBytes) {
			return false, nil
		}

		head := make([]byte, binaryCheckBytes)
		n, headErr := io.ReadFull(f, head)
		if headErr != nil && !errors.Is(headErr, io.EOF) && !errors.Is(headErr, io.ErrUnexpectedEOF) {
			return false, nil
		}
		head = head[:n]
		// Пропускаем бинарные файлы с NUL-байтом в первых 8 KiB.
		if bytes.IndexByte(head, 0) >= 0 {
			return false, nil
		}

		combined := io.MultiReader(bytes.NewReader(head), io.LimitReader(f, int64(maxFileBytes-n)))
		reader := bufio.NewReaderSize(combined, 32*1024)
		lineNo := 0
		for {
			lineBytes, readErr := reader.ReadBytes('\n')
			if len(lineBytes) == 0 && errors.Is(readErr, io.EOF) {
				break
			}
			lineNo++
			trimmed := bytes.TrimSuffix(lineBytes, []byte{'\n'})
			trimmed = bytes.TrimSuffix(trimmed, []byte{'\r'})
			if re.Match(trimmed) {
				if len(matches) >= maxResults {
					truncated = true
					return true, nil
				}
				lineText := string(trimmed)
				if len(lineText) > maxMatchedLineBytes {
					lineText = truncateUTF8Prefix(lineText, maxMatchedLineBytes) + "..."
				}
				matches = append(matches, grepMatch{
					Path: relPath,
					Line: lineNo,
					Text: lineText,
				})
			}
			if errors.Is(readErr, io.EOF) {
				break
			}
			if readErr != nil {
				break
			}
		}
		return false, nil
	}

	// Проверяем, указывает ли path на каталог или на отдельный файл.
	_, dirErr := verifySafeDir(a.rootReal, startParts)
	if dirErr != nil {
		if ae, ok := dirErr.(*AgentError); ok && ae.Code == ErrNotARegularFile && len(startParts) > 0 {
			// Возможно, это один регулярный файл (но может быть и FIFO — openRegularForRead проверит).
			f, _, _, fErr := openRegularForRead(a.rootReal, startParts)
			if fErr != nil {
				return nil, fErr
			}
			_ = f.Close()
			if _, err := searchOneFile(startParts, startRel); err != nil {
				return nil, err
			}
			return grepSearchResult{
				Matches:      matches,
				TotalMatches: len(matches),
				Truncated:    truncated,
			}, nil
		}
		return nil, dirErr
	}

	prefix := ""
	if startRel != "." && startRel != "" {
		prefix = startRel + "/"
	}

	err = a.walkWorkspaceFiles(startParts, func(fileParts []string, relPath string) (bool, error) {
		if params.Glob != "" {
			relToStart := relPath
			if prefix != "" {
				relToStart = strings.TrimPrefix(relPath, prefix)
			}
			if !matchGrepGlob(params.Glob, relToStart) {
				return false, nil
			}
		}
		return searchOneFile(fileParts, relPath)
	})
	if err != nil {
		return nil, err
	}

	return grepSearchResult{
		Matches:      matches,
		TotalMatches: len(matches),
		Truncated:    truncated,
	}, nil
}

// matchGrepGlob применяет фильтр glob: шаблоны без "/" сопоставляются с именем файла на любой глубине.
func matchGrepGlob(globPattern, relPath string) bool {
	if !strings.Contains(globPattern, "/") {
		return matchSegment(globPattern, path.Base(relPath))
	}
	return matchGlob(globPattern, relPath)
}
