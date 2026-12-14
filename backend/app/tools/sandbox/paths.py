"""Конфайнмент путей рабочей копии: реальный путь, пределы и лимиты размера.

Файловые тулзы исполняются на хосте в рабочей копии (D5): путь приводится к реальному
и проверяется на вхождение в корень, чтение ограничено 200 КБ, запись — 1 МБ, нерегулярные
файлы не читаются.

Проверка пути и его открытие разделены во времени, а содержимым рабочей копии
управляет агент: символическая ссылка, подменённая после проверки, не должна открыть
файл за пределы рабочей копии. Поэтому файл открывается по компонентам пути с
`O_NOFOLLOW` относительно каталога-дескриптора, а реальный путь уже открытого
дескриптора проверяется ещё раз.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.tools.contracts import ToolsError

log = get_logger(__name__)

# Флаги открытия: на POSIX берутся из `os` без изменений, на платформах без них
# (Windows) остаются нулевыми, чтобы модуль импортировался и проверялся типами
# на любой ОС. Семантика защиты путей на POSIX не меняется.
O_DIRECTORY: int = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)

# Лимиты размера файла: чтение и запись (D5).
MAX_READ_BYTES = 200 * 1024
MAX_WRITE_BYTES = 1024 * 1024

# Суффикс удалённого файла в пути дескриптора (Linux).
DELETED_SUFFIX = " (deleted)"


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


def _reject_symlink(dir_fd: int, name: str) -> None:
    """Отказывает, если компонент пути стал символической ссылкой.

    Проверенный путь символических ссылок не содержит, поэтому ссылка на этом
    месте означает подмену после проверки: за пределы рабочей копии не идём.
    """

    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise PathOutsideWorkspaceError(
            "Путь за пределами рабочей копии: символическая ссылка не разыменовывается"
        )


def _open_directory(dir_fd: int, name: str, *, create: bool) -> int:
    """Открывает каталог по имени относительно каталога-дескриптора.

    `O_NOFOLLOW` запрещает символическую ссылку: подмена каталога после проверки
    даёт отказ, а не выход за пределы рабочей копии.
    """

    flags = os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW
    _reject_symlink(dir_fd, name)
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        if not create:
            raise NotFoundError("Файл не найден в рабочей копии") from None
        try:
            os.mkdir(name, mode=0o777, dir_fd=dir_fd)
        except FileExistsError:
            pass
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as error:
        raise _directory_error(error) from error


def _directory_error(error: OSError) -> Exception:
    """Ошибка открытия компонента пути: подмена пути не проходит как обычный отказ."""

    if error.errno == errno.ELOOP:
        return PathOutsideWorkspaceError(
            "Путь за пределами рабочей копии: символическая ссылка не разыменовывается"
        )
    if error.errno in (errno.ENOENT, errno.ENOTDIR):
        return NotFoundError("Файл не найден в рабочей копии")
    return error


def _file_error(error: OSError) -> Exception:
    """Ошибка открытия файла: подмена пути не проходит как обычный отказ."""

    if error.errno == errno.ELOOP:
        return PathOutsideWorkspaceError(
            "Путь за пределами рабочей копии: символическая ссылка не разыменовывается"
        )
    if error.errno == errno.ENOENT:
        return NotFoundError("Файл не найден в рабочей копии")
    if error.errno in (errno.EISDIR, errno.ENOTDIR, errno.ENXIO):
        return NotARegularFileError("Путь не является обычным файлом")
    return error


def _opened_real_path(fd: int) -> str | None:
    """Реальный путь уже открытого дескриптора.

    Linux отдаёт его через `/proc/self/fd`, платформы без такой файловой системы
    возвращают `None`: там проверку выполняет обход пути по компонентам.
    """

    for base in ("/proc/self/fd", "/dev/fd"):
        try:
            return os.readlink(f"{base}/{fd}")
        except OSError:
            continue
    return None


def _check_opened_path(root_real: Path, fd: int) -> None:
    """Проверяет, что открытый файл лежит внутри рабочей копии."""

    opened = _opened_real_path(fd)
    if opened is None:
        return
    # Linux помечает удалённый файл суффиксом: имя проверяется без него.
    if opened.endswith(DELETED_SUFFIX):
        opened = opened[: -len(DELETED_SUFFIX)]
    opened_path = Path(opened)
    if opened_path != root_real and root_real not in opened_path.parents:
        raise PathOutsideWorkspaceError(
            "Путь за пределами рабочей копии: файл открыт вне рабочей копии"
        )


def _open_in_workspace(
    root: Path,
    candidate: str | Path,
    *,
    flags: int,
    mode: int = 0o666,
    create_parents: bool = False,
) -> tuple[int, Path]:
    """Открывает файл рабочей копии без окна между проверкой пути и его открытием.

    Компоненты пути открываются по одному относительно каталога-дескриптора с
    `O_NOFOLLOW`, поэтому подмена компонента на символическую ссылку после проверки
    приводит к отказу, а не к выходу за пределы рабочей копии. Возвращает
    дескриптор и проверенный путь.
    """

    root_real = root.resolve()
    resolved = resolve_in_workspace(root, candidate)
    parts = resolved.relative_to(root_real).parts
    if not parts:
        # Цель — сам корень рабочей копии: открываем его напрямую.
        try:
            fd = os.open(root_real, flags | O_NOFOLLOW, mode=mode)
        except OSError as error:
            raise _file_error(error) from error
        _check_opened_path(root_real, fd)
        return fd, resolved
    dir_fd = os.open(root_real, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_fd = _open_directory(dir_fd, part, create=create_parents)
            os.close(dir_fd)
            dir_fd = next_fd
        _reject_symlink(dir_fd, parts[-1])
        try:
            fd = os.open(parts[-1], flags | O_NOFOLLOW, dir_fd=dir_fd, mode=mode)
        except OSError as error:
            raise _file_error(error) from error
    finally:
        os.close(dir_fd)
    _check_opened_path(root_real, fd)
    return fd, resolved


def _read_all(fd: int, limit: int) -> bytes:
    """Читает дескриптор целиком, но не больше `limit` байт."""

    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_text_file(root: Path, candidate: str | Path, *, max_bytes: int = MAX_READ_BYTES) -> str:
    """Читает файл рабочей копии с ограничением размера."""

    fd, _ = _open_in_workspace(root, candidate, flags=os.O_RDONLY | O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotARegularFileError("Путь не является обычным файлом")
        if info.st_size > max_bytes:
            raise FileTooLargeError(
                f"Файл больше лимита чтения ({max_bytes} байт): чтение отклонено"
            )
        data = _read_all(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise FileTooLargeError(f"Файл больше лимита чтения ({max_bytes} байт): чтение отклонено")
    return data.decode("utf-8", errors="replace")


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
    fd, resolved = _open_in_workspace(
        root,
        candidate,
        flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        create_parents=True,
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return resolved


def list_directory(root: Path, candidate: str | Path = ".") -> list[Path]:
    """Перечисляет содержимое каталога рабочей копии."""

    fd, resolved = _open_in_workspace(root, candidate, flags=os.O_RDONLY | O_DIRECTORY)
    try:
        names = os.listdir(fd)
    finally:
        os.close(fd)
    return sorted(resolved / name for name in names)
