"""Конфайнмент путей рабочей копии: реальный путь, пределы и лимиты размера.

Файловые тулзы исполняются на хосте в рабочей копии (D5): путь приводится к реальному
и проверяется на вхождение в корень, чтение ограничено 200 КБ, запись — 1 МБ, нерегулярные
файлы не читаются.
"""

from __future__ import annotations

from pathlib import Path

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.tools.contracts import ToolsError

log = get_logger(__name__)

# Лимиты размера файла: чтение и запись (D5).
MAX_READ_BYTES = 200 * 1024
MAX_WRITE_BYTES = 1024 * 1024


class PathOutsideWorkspaceError(ToolsError):
    """Путь ведёт за пределы рабочей копии."""

    status_code = 400
    code = "path_outside_workspace"
    message = "Путь за пределами рабочей копии"


class FileTooLargeError(ToolsError):
    """Файл больше допустимого лимита размера."""

    status_code = 400
    code = "file_too_large"
    message = "Файл превышает допустимый размер"


class NotARegularFileError(ToolsError):
    """Путь не является обычным файлом."""

    status_code = 400
    code = "not_a_regular_file"
    message = "Путь не является обычным файлом"


def resolve_in_workspace(root: Path, candidate: str | Path) -> Path:
    """Приводит путь к реальному и проверяет вхождение в корень рабочей копии.

    Символическая ссылка за пределы и `..` дают один и тот же отказ: путь после
    приведения к реальному не входит в корень.
    """

    root_real = root.resolve()
    target = Path(candidate)
    if not target.is_absolute():
        target = root_real / target
    resolved = target.resolve()
    if resolved != root_real and root_real not in resolved.parents:
        raise PathOutsideWorkspaceError(
            "Путь за пределами рабочей копии: доступ разрешён только внутри неё"
        )
    return resolved


def is_within_workspace(root: Path, candidate: str | Path) -> bool:
    """Входит ли путь в корень рабочей копии."""

    try:
        resolve_in_workspace(root, candidate)
    except PathOutsideWorkspaceError:
        return False
    return True


def read_text_file(root: Path, candidate: str | Path, *, max_bytes: int = MAX_READ_BYTES) -> str:
    """Читает файл рабочей копии с ограничением размера."""

    resolved = resolve_in_workspace(root, candidate)
    if not resolved.exists():
        raise NotFoundError("Файл не найден в рабочей копии")
    if not resolved.is_file():
        raise NotARegularFileError("Путь не является обычным файлом")
    if resolved.stat().st_size > max_bytes:
        raise FileTooLargeError(f"Файл больше лимита чтения ({max_bytes} байт): чтение отклонено")
    return resolved.read_bytes().decode("utf-8", errors="replace")


def write_text_file(
    root: Path,
    candidate: str | Path,
    content: str | bytes,
    *,
    max_bytes: int = MAX_WRITE_BYTES,
) -> Path:
    """Записывает файл рабочей копии с ограничением размера."""

    data = content.encode("utf-8") if isinstance(content, str) else content
    if len(data) > max_bytes:
        raise FileTooLargeError(f"Файл больше лимита записи ({max_bytes} байт): запись отклонена")
    resolved = resolve_in_workspace(root, candidate)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_bytes(data)
    return resolved


def list_directory(root: Path, candidate: str | Path = ".") -> list[Path]:
    """Перечисляет содержимое каталога рабочей копии."""

    resolved = resolve_in_workspace(root, candidate)
    if not resolved.exists():
        raise NotFoundError("Каталог не найден в рабочей копии")
    if not resolved.is_dir():
        raise NotARegularFileError("Путь не является каталогом")
    return sorted(resolved.iterdir())
