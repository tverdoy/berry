"""Современный инструментарий кодирования v2 (D7).

Тулзы: `read_file`, `edit_file`, `apply_patch`, `write_file`, `delete_file`,
`move_file`, `glob_files`, `grep_search`.

При наличии запущенного контейнера с бинарником `berry-sandbox-agent` все операции
выполняются строго внутри контейнера через `SandboxAgentClient` (без хостового доступа
к `/workspace`). Для unit/fake-тестов без Docker-контейнера предусмотрен безопасный
локальный fallback с теми же гарантиями: запрет `.git`, конфайнмент в корне рабочей
копии, работа с файлами >100 КБ по диапазонам строк, учёт `.gitignore`, защита от ReDoS
и явные маркеры усечения.
"""

from __future__ import annotations

import fnmatch
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.errors import AppError, NotFoundError
from app.tools.catalog import (
    APPLY_PATCH_SPEC,
    DELETE_FILE_SPEC,
    EDIT_FILE_SPEC,
    GLOB_FILES_SPEC,
    GREP_SEARCH_SPEC,
    MOVE_FILE_SPEC,
    READ_FILE_SPEC,
    WRITE_FILE_SPEC,
)
from app.tools.contracts import ToolResult, ToolRunContext
from app.tools.sandbox.agent_client import (
    SandboxAgentClient,
    validate_workspace_relative_path,
)
from app.tools.sandbox.driver import SandboxUnavailableError
from app.tools.sandbox.paths import (
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
    resolve_in_workspace,
)

ERROR_TOOL_FAILED = "tool_failed"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"

DEFAULT_READ_OFFSET = 1
DEFAULT_READ_LIMIT = 200
MAX_READ_LIMIT = 2000
MAX_READ_OUTPUT_BYTES = 100 * 1024
# Предел чтения большого файла на диске при диапазоне строк / точечной правке (10 МБ).
MAX_LOCAL_FILE_BYTES = 10 * 1024 * 1024
MAX_WRITE_BYTES = 2 * 1024 * 1024
DEFAULT_GLOB_MAX = 200
DEFAULT_GREP_MAX = 100
MAX_LINE_CHARS = 400
LOCAL_GREP_BUDGET_SECONDS = 5.0
GIT_DIR = ".git"

# Эвристика для отсечения катастрофического backtracking в локальном fallback Python `re`.
_REDOS_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)[+*?{]")


async def _agent_client(ctx: ToolRunContext) -> SandboxAgentClient | None:
    """Возвращает RPC-клиент `berry-sandbox-agent`, если песочница подняла контейнер с агентом."""

    sandbox = ctx.services.sandbox
    if sandbox is None:
        return None
    getter = getattr(sandbox, "agent_client", None)
    if callable(getter):
        client = await getter(ctx)
        if isinstance(client, SandboxAgentClient):
            return client
    return None


async def _workspace(ctx: ToolRunContext) -> Path:
    """Рабочая копия хода из менеджера песочницы (для fallback-режима без контейнера)."""

    sandbox = ctx.services.sandbox
    if sandbox is None:
        raise SandboxUnavailableError(
            "Песочница недоступна: файловые тулзы без рабочей копии не работают"
        )
    info = await sandbox.ensure(ctx)
    return Path(info.workspace_path)


def _failure(exc: Exception) -> ToolResult:
    """Переводит исключение тулза в структурированный `ToolResult` с кодом ошибки."""

    if isinstance(exc, AppError):
        return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
    return ToolResult(
        content=f"Тулз кодирования завершился ошибкой: {type(exc).__name__}",
        is_error=True,
        error_code=ERROR_TOOL_FAILED,
    )


def _safe_local_path(root: Path, raw_path: str, *, allow_root: bool = False) -> tuple[str, Path]:
    """Валидирует относительный путь и проверяет конфайнмент внутри `root` (без `.git`)."""

    rel = validate_workspace_relative_path(raw_path, allow_root=allow_root)
    resolved = resolve_in_workspace(root, rel)
    root_real = root.resolve()
    try:
        rel_parts = resolved.relative_to(root_real).parts
    except ValueError as exc:
        raise PathOutsideWorkspaceError("Путь выходит за пределы рабочей копии") from exc
    if any(part.lower() == GIT_DIR for part in rel_parts):
        raise PathOutsideWorkspaceError("Доступ к .git запрещён")
    return rel, resolved


def _read_local_bytes(path: Path, *, max_bytes: int = MAX_LOCAL_FILE_BYTES) -> bytes:
    """Читает регулярный файл в пределах лимита байт без следования по symlink."""

    if not path.exists():
        raise NotFoundError(f"Файл не найден: {path.name}")
    if path.is_symlink() or not path.is_file():
        raise NotARegularFileError("Путь не является обычным файлом")
    size = path.stat().st_size
    if size > max_bytes:
        raise FileTooLargeError(f"Файл превышает допустимый размер ({max_bytes} байт)")
    data = path.read_bytes()
    if b"\x00" in data:
        raise NotARegularFileError("Бинарный файл не поддерживается текстовыми тулзами")
    return data


def _write_local_atomic(path: Path, text: str) -> int:
    """Атомарно записывает текстовый файл в рабочей копии."""

    encoded = text.encode("utf-8")
    if len(encoded) > MAX_WRITE_BYTES:
        raise FileTooLargeError(f"Запись превышает предел размера ({MAX_WRITE_BYTES} байт)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.berry-tmp.{os.getpid()}"
    tmp_path.write_bytes(encoded)
    os.replace(tmp_path, path)
    return len(encoded)


def _format_read_output(
    *,
    path: str,
    content: str,
    total_lines: int,
    start_line: int,
    end_line: int,
    truncated: bool,
) -> ToolResult:
    """Форматирует результат `read_file` с явным маркером усечения, если показана часть файла."""

    has_more = truncated or (total_lines > 0 and end_line < total_lines)
    header = f"Файл: {path} (строки {start_line}..{end_line} из {total_lines})"
    body = f"{header}\n{content}" if content else header
    if has_more:
        next_offset = end_line + 1 if end_line >= start_line else start_line + 1
        marker = (
            f"\n[... truncated: показаны строки {start_line}..{end_line} из {total_lines}; "
            f"вызовите read_file(path={path!r}, offset_line={next_offset}) для продолжения ...]"
        )
        body = f"{body}{marker}"
    return ToolResult(content=body, truncated=has_more)


def _format_numbered_lines(lines: list[str], *, start_line: int) -> str:
    return "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=start_line))


def _load_gitignore_rules(root: Path) -> list[tuple[Path, str, bool]]:
    """Загружает правила `.gitignore` (корневого и вложенных): `(base_dir, pattern, negated)`."""

    rules: list[tuple[Path, str, bool]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != GIT_DIR]
        if ".gitignore" not in filenames:
            continue
        base = Path(dirpath)
        try:
            raw_lines = (
                (base / ".gitignore").read_text(encoding="utf-8", errors="ignore").splitlines()
            )
        except OSError:
            continue
        for raw in raw_lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negated = line.startswith("!")
            if negated:
                line = line[1:].strip()
            if not line:
                continue
            rules.append((base, line, negated))
    return rules


def _is_gitignored(path: Path, *, is_dir: bool, rules: list[tuple[Path, str, bool]]) -> bool:
    """Проверяет, игнорируется ли путь правилами `.gitignore`."""

    ignored = False
    for base, raw_pattern, negated in rules:
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            continue
        pattern = raw_pattern
        dir_only = pattern.endswith("/")
        if dir_only:
            pattern = pattern.rstrip("/")
        anchored = pattern.startswith("/")
        if anchored:
            pattern = pattern.lstrip("/")

        matched = False
        if dir_only:
            parts = rel.split("/")
            # Совпадение либо самого каталога, либо любого его родительского компонента.
            check_parts = parts if is_dir else parts[:-1]
            if anchored:
                matched = bool(check_parts) and fnmatch.fnmatch(check_parts[0], pattern)
            else:
                matched = any(fnmatch.fnmatch(seg, pattern) for seg in check_parts)
        elif "/" in pattern or anchored:
            matched = fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, f"{pattern}/*")
        else:
            matched = fnmatch.fnmatch(path.name, pattern) or any(
                fnmatch.fnmatch(seg, pattern) for seg in rel.split("/")[:-1]
            )
        if matched:
            ignored = not negated
    return ignored


def _iter_workspace_files(root: Path, base: Path) -> Iterator[tuple[str, Path]]:
    """Обходит файлы рабочей копии с учётом `.gitignore` и пропуском `.git`/symlink наружу."""

    root_real = root.resolve()
    rules = _load_gitignore_rules(root_real)
    if base.is_file():
        rel = base.resolve().relative_to(root_real).as_posix()
        yield rel, base.resolve()
        return

    stack: list[Path] = [base.resolve()]
    seen: set[Path] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name, reverse=True)
        except OSError:
            continue
        for entry in entries:
            if entry.name == GIT_DIR:
                continue
            if entry.is_symlink():
                continue
            try:
                resolved = resolve_in_workspace(root_real, entry)
            except PathOutsideWorkspaceError:
                continue
            is_dir = resolved.is_dir()
            if _is_gitignored(resolved, is_dir=is_dir, rules=rules):
                continue
            if is_dir:
                stack.append(resolved)
            elif resolved.is_file():
                rel = resolved.relative_to(root_real).as_posix()
                yield rel, resolved


def _match_glob(rel_path: str, pattern: str) -> bool:
    """Сопоставляет POSIX-путь с glob-шаблоном, включая `**/`."""

    norm_pattern = pattern.lstrip("./")
    if fnmatch.fnmatch(rel_path, norm_pattern):
        return True
    if norm_pattern.startswith("**/") and fnmatch.fnmatch(rel_path, norm_pattern[3:]):
        return True
    if "**/" in norm_pattern:
        collapsed = norm_pattern.replace("**/", "")
        if fnmatch.fnmatch(rel_path, collapsed):
            return True
    if "/" not in norm_pattern and fnmatch.fnmatch(Path(rel_path).name, norm_pattern):
        return True
    return False


# ---------------------------------------------------------------------------
# Локальный unified diff patcher (fallback для apply_patch без контейнера)
# ---------------------------------------------------------------------------

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(slots=True)
class _FilePatch:
    old_path: str | None
    new_path: str | None
    hunks: list[tuple[int, int, list[str]]]


def _strip_diff_prefix(raw: str) -> str | None:
    cleaned = raw.strip().split("\t", 1)[0].strip()
    if cleaned == "/dev/null":
        return None
    if cleaned.startswith(("a/", "b/")):
        return cleaned[2:]
    return cleaned


def _parse_unified_diff(diff_text: str) -> list[_FilePatch]:
    """Разбирает unified diff в список файловых патчей."""

    lines = diff_text.splitlines()
    patches: list[_FilePatch] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.startswith("--- "):
            idx += 1
            continue
        if idx + 1 >= len(lines) or not lines[idx + 1].startswith("+++ "):
            raise AppError("Некорректный заголовок unified diff: отсутствует строка +++")
        old_path = _strip_diff_prefix(lines[idx][4:])
        new_path = _strip_diff_prefix(lines[idx + 1][4:])
        idx += 2
        hunks: list[tuple[int, int, list[str]]] = []
        while (
            idx < len(lines)
            and not lines[idx].startswith("--- ")
            and not lines[idx].startswith("diff --git ")
        ):
            m = _HUNK_HEADER_RE.match(lines[idx])
            if not m:
                idx += 1
                continue
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            idx += 1
            hunk_lines: list[str] = []
            while idx < len(lines):
                cur = lines[idx]
                if cur.startswith(("@@ ", "--- ", "diff --git ")):
                    break
                if cur.startswith("\\ No newline at end of file"):
                    idx += 1
                    continue
                if cur.startswith((" ", "+", "-")):
                    hunk_lines.append(cur)
                    idx += 1
                elif cur == "":
                    hunk_lines.append(" ")
                    idx += 1
                else:
                    break
            hunks.append((old_start, old_count, hunk_lines))
        patches.append(_FilePatch(old_path=old_path, new_path=new_path, hunks=hunks))
    if not patches:
        raise AppError("Патч не содержит валидных блоков unified diff")
    return patches


def _apply_hunks(original_lines: list[str], hunks: list[tuple[int, int, list[str]]]) -> list[str]:
    """Применяет hunks к строкам файла, проверяя совпадение контекста."""

    result: list[str] = []
    cursor = 0
    for old_start, _old_count, hunk_lines in hunks:
        target_idx = max(0, old_start - 1)
        if target_idx < cursor or target_idx > len(original_lines):
            raise AppError(f"Контекст патча вне границ файла (строка {old_start})")
        result.extend(original_lines[cursor:target_idx])
        cursor = target_idx
        for hline in hunk_lines:
            tag = hline[0]
            text = hline[1:]
            if tag == " ":
                if cursor >= len(original_lines) or original_lines[cursor] != text:
                    raise AppError(f"Несовпадение контекста патча на строке {cursor + 1}")
                result.append(original_lines[cursor])
                cursor += 1
            elif tag == "-":
                if cursor >= len(original_lines) or original_lines[cursor] != text:
                    raise AppError(f"Удаляемая строка патча не совпала на строке {cursor + 1}")
                cursor += 1
            elif tag == "+":
                result.append(text)
    result.extend(original_lines[cursor:])
    return result


# ---------------------------------------------------------------------------
# Реализации тулзов кодирования
# ---------------------------------------------------------------------------


class ReadFileTool:
    """Чтение файла с нумерацией строк и диапазоном `offset_line`/`limit_lines`."""

    name = READ_FILE_SPEC.name
    spec = READ_FILE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        raw_path = str(arguments.get("path", ""))
        offset_line = int(arguments.get("offset_line", DEFAULT_READ_OFFSET))
        limit_lines = int(arguments.get("limit_lines", DEFAULT_READ_LIMIT))
        limit_lines = max(1, min(limit_lines, MAX_READ_LIMIT))
        offset_line = max(1, offset_line)
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.read_file(
                    raw_path,
                    offset_line=offset_line,
                    limit_lines=limit_lines,
                    max_bytes=MAX_READ_OUTPUT_BYTES,
                )
                return _format_read_output(
                    path=res.path,
                    content=res.content,
                    total_lines=res.total_lines,
                    start_line=res.start_line,
                    end_line=res.end_line,
                    truncated=res.truncated,
                )

            workspace = await _workspace(ctx)
            rel, target = _safe_local_path(workspace, raw_path)
            text = _read_local_bytes(target).decode("utf-8", errors="replace")
            all_lines = text.splitlines()
            total_lines = len(all_lines)
            if total_lines == 0:
                return _format_read_output(
                    path=rel,
                    content="",
                    total_lines=0,
                    start_line=0,
                    end_line=0,
                    truncated=False,
                )
            start_idx = min(offset_line - 1, total_lines)
            selected: list[str] = []
            byte_count = 0
            truncated = False
            for idx in range(start_idx, min(start_idx + limit_lines, total_lines)):
                formatted = f"{idx + 1}: {all_lines[idx]}"
                encoded_len = len(formatted.encode("utf-8")) + 1
                if selected and byte_count + encoded_len > MAX_READ_OUTPUT_BYTES:
                    truncated = True
                    break
                selected.append(formatted)
                byte_count += encoded_len
            end_line = start_idx + len(selected)
            if end_line < total_lines:
                truncated = True
            return _format_read_output(
                path=rel,
                content="\n".join(selected),
                total_lines=total_lines,
                start_line=start_idx + 1 if selected else offset_line,
                end_line=end_line,
                truncated=truncated,
            )
        except Exception as exc:
            return _failure(exc)


class EditFileTool:
    """Точечная замена `old_string` -> `new_string` в файле рабочей копии."""

    name = EDIT_FILE_SPEC.name
    spec = EDIT_FILE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        raw_path = str(arguments.get("path", ""))
        old_string = str(arguments.get("old_string", ""))
        new_string = str(arguments.get("new_string", ""))
        replace_all = bool(arguments.get("replace_all", False))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.edit_file(
                    raw_path,
                    old_text=old_string,
                    new_text=new_string,
                    replace_all=replace_all,
                )
                return ToolResult(
                    content=(
                        f"Файл обновлён: {res.path} "
                        f"(замен: {res.replacements}, записано байт: {res.bytes_written})"
                    )
                )

            workspace = await _workspace(ctx)
            rel, target = _safe_local_path(workspace, raw_path)
            content = _read_local_bytes(target).decode("utf-8", errors="replace")
            count = content.count(old_string)
            if count == 0:
                return ToolResult(
                    content=f"Фрагмент `old_string` не найден в файле {rel}",
                    is_error=True,
                    error_code="text_not_found",
                )
            if count > 1 and not replace_all:
                return ToolResult(
                    content=(
                        f"Фрагмент `old_string` встретился {count} раз в файле {rel}; "
                        "уточните контекст или передайте replace_all=true"
                    ),
                    is_error=True,
                    error_code="ambiguous_match",
                )
            updated = (
                content.replace(old_string, new_string)
                if replace_all
                else content.replace(old_string, new_string, 1)
            )
            replacements = count if replace_all else 1
            written_bytes = _write_local_atomic(target, updated)
            return ToolResult(
                content=(
                    f"Файл обновлён: {rel} (замен: {replacements}, записано байт: {written_bytes})"
                )
            )
        except Exception as exc:
            return _failure(exc)


class ApplyPatchTool:
    """Применение unified diff к файлам рабочей копии."""

    name = APPLY_PATCH_SPEC.name
    spec = APPLY_PATCH_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        diff_text = str(arguments.get("diff", ""))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.apply_patch(diff_text)
                return ToolResult(
                    content=(
                        f"Патч применён: файлов {len(res.files)} "
                        f"(создано: {len(res.created)}, изменено: {len(res.modified)}, "
                        f"удалено: {len(res.deleted)}): {', '.join(res.files)}"
                    )
                )

            workspace = await _workspace(ctx)
            patches = _parse_unified_diff(diff_text)
            # Двухфазное применение: сначала валидируем все патчи, потом пишем на диск.
            planned_writes: list[tuple[str, Path, str, str]] = []
            planned_deletes: list[tuple[str, Path]] = []
            for fp in patches:
                if fp.new_path is None and fp.old_path is not None:
                    rel, target = _safe_local_path(workspace, fp.old_path)
                    _read_local_bytes(target)
                    planned_deletes.append((rel, target))
                    continue
                target_raw = fp.new_path or fp.old_path or ""
                rel, target = _safe_local_path(workspace, target_raw)
                if fp.old_path is None:
                    original_lines: list[str] = []
                    op_kind = "created"
                else:
                    _, old_target = _safe_local_path(workspace, fp.old_path)
                    original_text = _read_local_bytes(old_target).decode("utf-8", errors="replace")
                    original_lines = original_text.splitlines()
                    op_kind = "modified"
                new_lines = _apply_hunks(original_lines, fp.hunks)
                rendered = "\n".join(new_lines) + ("\n" if new_lines else "")
                planned_writes.append((rel, target, rendered, op_kind))

            created: list[str] = []
            modified: list[str] = []
            deleted: list[str] = []
            for rel, target, rendered, op_kind in planned_writes:
                _write_local_atomic(target, rendered)
                (created if op_kind == "created" else modified).append(rel)
            for rel, target in planned_deletes:
                target.unlink()
                deleted.append(rel)
            all_files = [*created, *modified, *deleted]
            return ToolResult(
                content=(
                    f"Патч применён: файлов {len(all_files)} "
                    f"(создано: {len(created)}, изменено: {len(modified)}, "
                    f"удалено: {len(deleted)}): {', '.join(all_files)}"
                )
            )
        except Exception as exc:
            return _failure(exc)


class WriteFileTool:
    """Создание или перезапись файла рабочей копии."""

    name = WRITE_FILE_SPEC.name
    spec = WRITE_FILE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        raw_path = str(arguments.get("path", ""))
        content = str(arguments.get("content", ""))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.write_file(raw_path, content=content)
                return ToolResult(content=f"Файл записан: {res.path} ({res.bytes_written} байт)")

            workspace = await _workspace(ctx)
            rel, target = _safe_local_path(workspace, raw_path)
            written_bytes = _write_local_atomic(target, content)
            return ToolResult(content=f"Файл записан: {rel} ({written_bytes} байт)")
        except Exception as exc:
            return _failure(exc)


class DeleteFileTool:
    """Удаление регулярного файла рабочей копии."""

    name = DELETE_FILE_SPEC.name
    spec = DELETE_FILE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        raw_path = str(arguments.get("path", ""))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.delete_file(raw_path)
                return ToolResult(content=f"Файл удалён: {res.path}")

            workspace = await _workspace(ctx)
            rel, target = _safe_local_path(workspace, raw_path)
            if not target.exists():
                raise NotFoundError(f"Файл не найден: {rel}")
            if target.is_symlink() or not target.is_file():
                raise NotARegularFileError("Удалять можно только регулярные файлы")
            target.unlink()
            return ToolResult(content=f"Файл удалён: {rel}")
        except Exception as exc:
            return _failure(exc)


class MoveFileTool:
    """Перемещение или переименование файла рабочей копии."""

    name = MOVE_FILE_SPEC.name
    spec = MOVE_FILE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        src_raw = str(arguments.get("src", ""))
        dst_raw = str(arguments.get("dst", ""))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.move_file(src_raw, dst_raw)
                return ToolResult(content=f"Файл перемещён: {res.src} -> {res.dst}")

            workspace = await _workspace(ctx)
            src_rel, src_path = _safe_local_path(workspace, src_raw)
            dst_rel, dst_path = _safe_local_path(workspace, dst_raw)
            if not src_path.exists():
                raise NotFoundError(f"Исходный файл не найден: {src_rel}")
            if src_path.is_symlink() or not src_path.is_file():
                raise NotARegularFileError("Перемещать можно только регулярные файлы")
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src_path, dst_path)
            return ToolResult(content=f"Файл перемещён: {src_rel} -> {dst_rel}")
        except Exception as exc:
            return _failure(exc)


class GlobFilesTool:
    """Поиск файлов по glob-шаблону с учётом `.gitignore`."""

    name = GLOB_FILES_SPEC.name
    spec = GLOB_FILES_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        pattern = str(arguments.get("pattern", ""))
        raw_path = str(arguments.get("path", ".") or ".")
        max_results = max(1, min(int(arguments.get("max_results", DEFAULT_GLOB_MAX)), 1000))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.glob_files(pattern, path=raw_path, max_results=max_results)
                return _format_glob_output(
                    files=res.files, total_matched=res.total_matched, truncated=res.truncated
                )

            workspace = await _workspace(ctx)
            _, base = _safe_local_path(workspace, raw_path, allow_root=True)
            if not base.exists():
                raise NotFoundError("Каталог не найден в рабочей копии")
            matched: list[str] = []
            total = 0
            truncated = False
            for rel, _full in _iter_workspace_files(workspace, base):
                if _match_glob(rel, pattern):
                    total += 1
                    if len(matched) < max_results:
                        matched.append(rel)
                    else:
                        truncated = True
            return _format_glob_output(
                files=tuple(matched), total_matched=total, truncated=truncated
            )
        except Exception as exc:
            return _failure(exc)


def _format_glob_output(
    *, files: tuple[str, ...], total_matched: int, truncated: bool
) -> ToolResult:
    if not files:
        return ToolResult(content="Файлов по шаблону не найдено")
    body = "\n".join(files)
    if truncated:
        body += f"\n[... truncated: показано {len(files)} из {total_matched} файлов ...]"
    return ToolResult(content=body, truncated=truncated)


class GrepSearchTool:
    """Поиск по регулярному выражению с учётом `.gitignore` и защитой от ReDoS."""

    name = GREP_SEARCH_SPEC.name
    spec = GREP_SEARCH_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        pattern = str(arguments.get("pattern", ""))
        raw_path = str(arguments.get("path", ".") or ".")
        glob_filter = arguments.get("glob")
        case_insensitive = bool(arguments.get("case_insensitive", False))
        max_results = max(1, min(int(arguments.get("max_results", DEFAULT_GREP_MAX)), 500))
        try:
            agent = await _agent_client(ctx)
            if agent is not None:
                res = await agent.grep_search(
                    pattern,
                    path=raw_path,
                    glob=str(glob_filter) if glob_filter else None,
                    case_insensitive=case_insensitive,
                    max_results=max_results,
                )
                lines = [f"{m.path}:{m.line}: {m.text}" for m in res.matches]
                return _format_grep_output(
                    lines=lines, total_matches=res.total_matches, truncated=res.truncated
                )

            if _REDOS_NESTED_QUANTIFIER.search(pattern):
                return ToolResult(
                    content=(
                        "Регулярное выражение отклонено защитой от ReDoS (вложенные квантификаторы)"
                    ),
                    is_error=True,
                    error_code=ERROR_INVALID_ARGUMENTS,
                )
            flags = re.IGNORECASE if case_insensitive else 0
            try:
                regex = re.compile(pattern, flags)
            except re.error as exc:
                return ToolResult(
                    content=f"Некорректное регулярное выражение: {exc}",
                    is_error=True,
                    error_code=ERROR_INVALID_ARGUMENTS,
                )

            workspace = await _workspace(ctx)
            _, base = _safe_local_path(workspace, raw_path, allow_root=True)
            if not base.exists():
                raise NotFoundError("Путь для поиска не найден в рабочей копии")

            deadline = time.monotonic() + LOCAL_GREP_BUDGET_SECONDS
            matches: list[str] = []
            truncated = False
            for rel, file_path in _iter_workspace_files(workspace, base):
                if time.monotonic() > deadline:
                    truncated = True
                    break
                if glob_filter and not _match_glob(rel, str(glob_filter)):
                    continue
                try:
                    raw_bytes = _read_local_bytes(file_path, max_bytes=2 * 1024 * 1024)
                except (AppError, OSError):
                    continue
                text = raw_bytes.decode("utf-8", errors="ignore")
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if regex.search(line):
                        matches.append(f"{rel}:{lineno}: {line.strip()[:MAX_LINE_CHARS]}")
                        if len(matches) >= max_results:
                            truncated = True
                            break
                if truncated:
                    break
            return _format_grep_output(
                lines=matches, total_matches=len(matches), truncated=truncated
            )
        except Exception as exc:
            return _failure(exc)


def _format_grep_output(*, lines: list[str], total_matches: int, truncated: bool) -> ToolResult:
    if not lines:
        return ToolResult(content="Совпадений не найдено")
    body = "\n".join(lines)
    if truncated:
        body += (
            f"\n[... truncated: показано {len(lines)} совпадений "
            f"(всего найдено не менее {total_matches}) ...]"
        )
    return ToolResult(content=body, truncated=truncated)
