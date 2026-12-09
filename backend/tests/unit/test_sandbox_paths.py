"""Конфайнмент путей рабочей копии: пределы каталога, лимиты размера и нерегулярные файлы."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from app.core.errors import NotFoundError
from app.tools.sandbox import paths
from app.tools.sandbox.paths import (
    MAX_READ_BYTES,
    MAX_WRITE_BYTES,
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
    is_within_workspace,
    list_directory,
    read_text_file,
    resolve_in_workspace,
    write_text_file,
)

# Открытие идёт по компонентам пути относительно каталога-дескриптора: на Windows
# нет `os.O_DIRECTORY`, `dir_fd` и открытия каталога через `os.open`.
requires_directory_fd = pytest.mark.skipif(
    sys.platform == "win32",
    reason="открытие по dir_fd и os.O_DIRECTORY недоступно на Windows",
)

# Создание символических ссылок на Windows требует прав, которых у теста нет.
requires_symlinks = pytest.mark.skipif(
    sys.platform == "win32",
    reason="создание символических ссылок на Windows требует дополнительных прав",
)

# Именованный канал создаётся только на POSIX.
requires_mkfifo = pytest.mark.skipif(
    sys.platform == "win32",
    reason="os.mkfifo недоступен на Windows",
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Рабочая копия песочницы с одним файлом."""

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "file.txt").write_text("содержимое", encoding="utf-8")
    return root


def test_path_inside_workspace_is_resolved(workspace: Path) -> None:
    """Путь внутри рабочей копии приводится к реальному."""

    resolved = resolve_in_workspace(workspace, "file.txt")

    assert resolved == (workspace / "file.txt").resolve()
    assert is_within_workspace(workspace, "file.txt") is True


def test_parent_segments_outside_workspace_are_rejected(workspace: Path) -> None:
    """`..` за пределы рабочей копии отклоняется."""

    with pytest.raises(PathOutsideWorkspaceError) as error:
        resolve_in_workspace(workspace, "../secret.txt")

    assert error.value.code == "path_outside_workspace"


def test_absolute_path_outside_workspace_is_rejected(workspace: Path) -> None:
    """Абсолютный путь вне рабочей копии отклоняется."""

    with pytest.raises(PathOutsideWorkspaceError):
        resolve_in_workspace(workspace, "/etc/passwd")


@requires_symlinks
def test_symlink_outside_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    """Символическая ссылка за пределы рабочей копии отклоняется."""

    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)

    with pytest.raises(PathOutsideWorkspaceError) as error:
        resolve_in_workspace(workspace, "link.txt")

    assert error.value.code == "path_outside_workspace"


@requires_symlinks
def test_symlinked_directory_outside_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    """Каталог-симлинк за пределы рабочей копии отклоняется и при записи."""

    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PathOutsideWorkspaceError):
        write_text_file(workspace, "link/file.txt", "данные")


@requires_directory_fd
def test_read_returns_file_content(workspace: Path) -> None:
    """Чтение файла возвращает его содержимое."""

    assert read_text_file(workspace, "file.txt") == "содержимое"


@requires_directory_fd
def test_read_of_missing_file_is_not_found(workspace: Path) -> None:
    """Отсутствующий файл — это не ошибка конфайнмента."""

    with pytest.raises(NotFoundError):
        read_text_file(workspace, "missing.txt")


@requires_directory_fd
def test_read_of_directory_is_not_regular_file(workspace: Path) -> None:
    """Каталог не является обычным файлом."""

    (workspace / "dir").mkdir()

    with pytest.raises(NotARegularFileError) as error:
        read_text_file(workspace, "dir")

    assert error.value.code == "not_a_regular_file"


@requires_mkfifo
def test_read_of_fifo_is_not_regular_file(workspace: Path) -> None:
    """Нерегулярный файл не читается."""

    fifo = workspace / "pipe"
    mkfifo = getattr(os, "mkfifo", None)
    assert mkfifo is not None
    mkfifo(fifo)

    with pytest.raises(NotARegularFileError) as error:
        read_text_file(workspace, "pipe")

    assert error.value.code == "not_a_regular_file"


@requires_directory_fd
def test_read_of_large_file_is_rejected(workspace: Path) -> None:
    """Чтение файла больше лимита отклоняется."""

    (workspace / "big.bin").write_bytes(b"x" * (MAX_READ_BYTES + 1))

    with pytest.raises(FileTooLargeError) as error:
        read_text_file(workspace, "big.bin")

    assert error.value.code == "file_too_large"


@requires_directory_fd
def test_write_creates_file_in_workspace(workspace: Path) -> None:
    """Запись создаёт файл в рабочей копии."""

    written = write_text_file(workspace, "sub/dir/new.txt", "новые данные")

    assert written.read_text(encoding="utf-8") == "новые данные"
    assert (workspace / "sub" / "dir" / "new.txt").exists()


def test_write_of_large_content_is_rejected(workspace: Path) -> None:
    """Запись больше лимита отклоняется и файл не создаётся."""

    with pytest.raises(FileTooLargeError) as error:
        write_text_file(workspace, "big.bin", b"x" * (MAX_WRITE_BYTES + 1))

    assert error.value.code == "file_too_large"
    assert not (workspace / "big.bin").exists()


def test_write_outside_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    """Запись за пределы рабочей копии отклоняется."""

    with pytest.raises(PathOutsideWorkspaceError):
        write_text_file(workspace, str(tmp_path / "outside.txt"), "данные")

    assert not (tmp_path / "outside.txt").exists()


@requires_directory_fd
def test_list_directory_returns_entries(workspace: Path) -> None:
    """Перечисление каталога возвращает его содержимое."""

    entries = list_directory(workspace)

    assert [entry.name for entry in entries] == ["file.txt"]


@requires_symlinks
def test_symlink_swapped_after_check_does_not_escape(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, tmp_path: Path
) -> None:
    """Симлинк, подменённый между проверкой и чтением, не открывает файл вне копии."""

    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    target = workspace / "file.txt"
    original = paths.resolve_in_workspace

    def swapped(root: Path, candidate: str | Path) -> Path:
        resolved = original(root, candidate)
        # Подмена после проверки пути: файл внутри копии становится ссылкой наружу.
        target.unlink()
        target.symlink_to(outside)
        return resolved

    monkeypatch.setattr(paths, "resolve_in_workspace", swapped)

    with pytest.raises(PathOutsideWorkspaceError) as error:
        read_text_file(workspace, "file.txt")

    assert error.value.code == "path_outside_workspace"
    assert outside.read_text(encoding="utf-8") == "секрет"


@requires_symlinks
def test_symlinked_directory_swapped_after_check_does_not_escape(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, tmp_path: Path
) -> None:
    """Каталог, подменённый на ссылку после проверки, не открывает файл вне копии."""

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("секрет", encoding="utf-8")
    inner = workspace / "sub"
    inner.mkdir()
    original = paths.resolve_in_workspace

    def swapped(root: Path, candidate: str | Path) -> Path:
        resolved = original(root, candidate)
        # Подмена после проверки: каталог внутри копии становится ссылкой наружу.
        inner.rmdir()
        inner.symlink_to(outside, target_is_directory=True)
        return resolved

    monkeypatch.setattr(paths, "resolve_in_workspace", swapped)

    with pytest.raises(PathOutsideWorkspaceError) as error:
        read_text_file(workspace, "sub/secret.txt")

    assert error.value.code == "path_outside_workspace"


@requires_symlinks
def test_write_does_not_follow_symlink_swapped_after_check(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, tmp_path: Path
) -> None:
    """Запись не проходит по подменённой ссылке: файл вне копии не меняется."""

    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    target = workspace / "file.txt"
    original = paths.resolve_in_workspace

    def swapped(root: Path, candidate: str | Path) -> Path:
        resolved = original(root, candidate)
        target.unlink()
        target.symlink_to(outside)
        return resolved

    monkeypatch.setattr(paths, "resolve_in_workspace", swapped)

    with pytest.raises(PathOutsideWorkspaceError) as error:
        write_text_file(workspace, "file.txt", "подмена")

    assert error.value.code == "path_outside_workspace"
    assert outside.read_text(encoding="utf-8") == "секрет"


def test_opened_path_outside_workspace_is_rejected(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, tmp_path: Path
) -> None:
    """Второй рубеж: уже открытый файл вне рабочей копии отклоняется."""

    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    monkeypatch.setattr(paths, "_opened_real_path", lambda _fd: str(outside))

    with pytest.raises(PathOutsideWorkspaceError) as error:
        paths._check_opened_path(workspace.resolve(), 0)

    assert error.value.code == "path_outside_workspace"


def test_opened_path_inside_workspace_is_accepted(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    """Открытый файл внутри рабочей копии проходит второй рубеж."""

    inside = str((workspace / "file.txt").resolve())
    monkeypatch.setattr(paths, "_opened_real_path", lambda _fd: inside)

    paths._check_opened_path(workspace.resolve(), 0)


def test_opened_path_of_deleted_file_is_accepted(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    """Linux помечает удалённый файл суффиксом: он остаётся внутри рабочей копии."""

    deleted = str((workspace / "file.txt").resolve()) + " (deleted)"
    monkeypatch.setattr(paths, "_opened_real_path", lambda _fd: deleted)

    paths._check_opened_path(workspace.resolve(), 0)


def test_opened_path_is_unknown_without_fd_directory(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    """Платформа без `/proc/self/fd` и `/dev/fd` не отклоняет вызов: работает обход пути."""

    monkeypatch.setattr(paths, "_opened_real_path", lambda _fd: None)

    paths._check_opened_path(workspace.resolve(), 0)


def test_real_descriptor_outside_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    """Настоящий дескриптор файла вне рабочей копии отклоняется."""

    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    fd = os.open(outside, os.O_RDONLY)
    try:
        if paths._opened_real_path(fd) is None:
            pytest.skip("платформа не отдаёт реальный путь дескриптора")
        with pytest.raises(PathOutsideWorkspaceError):
            paths._check_opened_path(workspace.resolve(), fd)
    finally:
        os.close(fd)


def test_real_descriptor_inside_workspace_is_accepted(workspace: Path) -> None:
    """Настоящий дескриптор файла рабочей копии не отклоняется."""

    fd = os.open(workspace / "file.txt", os.O_RDONLY)
    try:
        paths._check_opened_path(workspace.resolve(), fd)
    finally:
        os.close(fd)
