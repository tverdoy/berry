"""Файловые тулзы рабочей копии песочницы: чтение, список, поиск, запись (D5).

Рабочая копия берётся из менеджера песочницы хода, а путь приводится к реальному
и проверяется на вхождение в корень: символическая ссылка наружу и `..` дают
одинаковый отказ. Чтение ограничено 200 КБ, запись — 1 МБ, нерегулярные файлы
не читаются (D5).

Содержимое файлов попадает в результат как есть: редакцию секретов делает
исполнитель (D10), тулз сам секреты не логирует и содержимое не переписывает.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from app.core.errors import AppError, NotFoundError
from app.tools.catalog import FS_LIST_SPEC, FS_READ_SPEC, FS_SEARCH_SPEC, FS_WRITE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext
from app.tools.sandbox.driver import SandboxUnavailableError
from app.tools.sandbox.paths import (
    NotARegularFileError,
    PathOutsideWorkspaceError,
    list_directory,
    read_text_file,
    resolve_in_workspace,
    write_text_file,
)

# Коды ошибок файловых тулзов: модель получает их в результате (D3).
ERROR_TOOL_FAILED = "tool_failed"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"

# Предел совпадений по умолчанию и предел длины строки в ответе поиска.
DEFAULT_MAX_RESULTS = 100
MAX_LINE_CHARS = 200

# Служебный каталог git не ищется: он большой и не относится к коду агента.
GIT_DIR = ".git"


class FsReadTool:
    """Чтение файла рабочей копии."""

    name = "fs_read"
    spec = FS_READ_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Читает файл рабочей копии; путь за её пределами отклоняется (D5)."""

        try:
            workspace = await _workspace(ctx)
            content = read_text_file(workspace, str(arguments.get("path", "")))
        except Exception as exc:
            return _failure(exc)
        return ToolResult(content=content)


class FsListTool:
    """Список содержимого каталога рабочей копии."""

    name = "fs_list"
    spec = FS_LIST_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Перечисляет каталог рабочей копии с типом и размером записей (D5)."""

        target = str(arguments.get("path", ".") or ".")
        try:
            workspace = await _workspace(ctx)
            entries = list_directory(workspace, target)
        except Exception as exc:
            return _failure(exc)
        root = workspace.resolve()
        lines = [_entry_line(root, entry) for entry in entries]
        return ToolResult(content="\n".join(lines) if lines else "(каталог пуст)")


class FsSearchTool:
    """Поиск по регулярному выражению в текстовых файлах рабочей копии."""

    name = "fs_search"
    spec = FS_SEARCH_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Ищет совпадения в текстовых файлах, бинарные и большие пропускает (D5)."""

        pattern = str(arguments.get("pattern", ""))
        target = str(arguments.get("path", ".") or ".")
        limit = _max_results(arguments.get("max_results"))
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            return ToolResult(
                content=f"Некорректное регулярное выражение: {exc}",
                is_error=True,
                error_code=ERROR_INVALID_ARGUMENTS,
            )
        try:
            workspace = await _workspace(ctx)
            matches = _search(workspace, target, regex, limit)
        except Exception as exc:
            return _failure(exc)
        if not matches:
            return ToolResult(content="Совпадений не найдено")
        return ToolResult(content="\n".join(matches))


class FsWriteTool:
    """Запись файла рабочей копии."""

    name = "fs_write"
    spec = FS_WRITE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт или перезаписывает файл рабочей копии (D5).

        Запись в метаданные git запрещена: код агента не меняет git-метаданные,
        конфигурацию и хуки репозитория (D6).
        """

        path = str(arguments.get("path", ""))
        content = str(arguments.get("content", ""))
        try:
            workspace = await _workspace(ctx)
            resolved = resolve_in_workspace(workspace, path)
        except Exception as exc:
            return _failure(exc)
        if _is_git_metadata(workspace, path, resolved):
            return ToolResult(
                content="Запись в метаданные git рабочей копии запрещена",
                is_error=True,
                error_code=ERROR_TOOL_FAILED,
            )
        try:
            written = write_text_file(workspace, path, content)
        except Exception as exc:
            return _failure(exc)
        return ToolResult(content=f"Файл записан: {_relative(workspace, written)}")


async def _workspace(ctx: ToolRunContext) -> Path:
    """Рабочая копия хода из менеджера песочницы.

    Песочница создаётся лениво: первый файловый тулз хода поднимает её, а
    следующие используют ту же копию (D5).
    """

    sandbox = ctx.services.sandbox
    if sandbox is None:
        raise SandboxUnavailableError(
            "Песочница недоступна: файловые тулзы без рабочей копии не работают"
        )
    info = await sandbox.ensure(ctx)
    return Path(info.workspace_path)


def _failure(exc: Exception) -> ToolResult:
    """Ошибка тулза — результат для модели, а не отказ хода (D3)."""

    if isinstance(exc, AppError):
        return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
    return ToolResult(
        content=f"Файловый тулз завершился ошибкой: {type(exc).__name__}",
        is_error=True,
        error_code=ERROR_TOOL_FAILED,
    )


def _max_results(value: Any) -> int:
    """Предел совпадений из аргументов; неположительное значение — предел по умолчанию."""

    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return DEFAULT_MAX_RESULTS
    return value


def _search(root: Path, target: str, regex: re.Pattern[str], limit: int) -> list[str]:
    """Совпадения по регулярному выражению в текстовых файлах рабочей копии."""

    base = resolve_in_workspace(root, target)
    if not base.exists():
        raise NotFoundError("Каталог не найден в рабочей копии")
    if not base.is_dir():
        raise NotARegularFileError("Путь не является каталогом")
    found: list[str] = []
    for path in _iter_files(root, base):
        text = _read_text(root, path)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if not regex.search(line):
                continue
            found.append(f"{_relative(root, path)}:{number}: {line.strip()[:MAX_LINE_CHARS]}")
            if len(found) >= limit:
                return found
    return found


def _iter_files(root: Path, base: Path) -> Iterator[Path]:
    """Файлы рабочей копии: символические ссылки наружу пропускаются (D5)."""

    seen: set[Path] = set()
    stack: list[Path] = [base]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name == GIT_DIR:
                continue
            try:
                resolved = resolve_in_workspace(root, entry)
            except PathOutsideWorkspaceError:
                continue
            if resolved.is_dir():
                stack.append(resolved)
            elif resolved.is_file():
                yield resolved


def _read_text(root: Path, path: Path) -> str | None:
    """Текст файла; None — файл бинарный, слишком большой, нерегулярный или недоступный.

    Чтение идёт через конфайнмент путей: файл открывается по компонентам без
    следования по символическим ссылкам, а уже открытый дескриптор проверяется на
    вхождение в корень рабочей копии (D5).
    """

    try:
        text = read_text_file(root, path)
    except (AppError, OSError):
        return None
    if "\x00" in text:
        return None
    return text


def _is_git_metadata(root: Path, candidate: str, resolved: Path) -> bool:
    """Ведёт ли путь в метаданные git рабочей копии (D6).

    Проверяются оба пути: заданный пользователем и реальный после разыменования
    символических ссылок, — иначе ссылка внутрь `.git` обошла бы запрет.
    """

    root_real = root.resolve()
    logical = Path(candidate)
    if not logical.is_absolute():
        logical = root_real / logical
    logical = Path(os.path.normpath(logical))
    return _has_git_component(logical, root_real) or _has_git_component(resolved, root_real)


def _has_git_component(path: Path, root: Path) -> bool:
    """Есть ли в пути относительно корня рабочей копии компонент `.git`."""

    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    return GIT_DIR in parts


def _entry_line(root: Path, entry: Path) -> str:
    """Строка списка каталога: путь, тип и размер записи.

    Тип и размер берутся у самой записи: символическая ссылка не разыменовывается,
    иначе список раскрывал бы тип и размер файла за пределами рабочей копии (D5).
    """

    name = _relative(root, entry)
    try:
        info = entry.lstat()
    except OSError:
        return f"{name} (недоступно)"
    if stat.S_ISLNK(info.st_mode):
        return f"{name} (символическая ссылка)"
    if stat.S_ISDIR(info.st_mode):
        return f"{name}/ (каталог)"
    return f"{name} ({info.st_size} байт)"


def _relative(root: Path, path: Path) -> str:
    """Путь относительно корня рабочей копии."""

    try:
        return str(path.resolve().relative_to(root))
    except ValueError:
        return path.name
