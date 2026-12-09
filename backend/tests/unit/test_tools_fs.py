"""Файловые тулзы: границы рабочей копии, символические ссылки, лимиты, ошибки (D5).

Рабочая копия — временный каталог песочницы. Проверяется, что путь за пределами
копии и символическая ссылка наружу дают один и тот же отказ, что лимиты размера
соблюдаются, а бинарные файлы поиском не читаются.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.tools.builtin import fs
from app.tools.builtin.fs import (
    FsListTool,
    FsReadTool,
    FsSearchTool,
    FsWriteTool,
)
from app.tools.contracts import (
    SANDBOX_RUNNING,
    ExecResult,
    SandboxChannel,
    SandboxProcess,
    SandboxRunInfo,
    ToolRunContext,
    ToolServices,
)
from app.tools.sandbox import paths
from app.tools.sandbox.paths import MAX_READ_BYTES, MAX_WRITE_BYTES

# Файловые тулзы читают и пишут через конфайнмент путей: на Windows нет
# `os.O_DIRECTORY`, `dir_fd` и открытия каталога через `os.open`.
requires_directory_fd = pytest.mark.skipif(
    sys.platform == "win32",
    reason="открытие по dir_fd и os.O_DIRECTORY недоступно на Windows",
)

# Создание символических ссылок на Windows требует прав, которых у теста нет.
requires_symlinks = pytest.mark.skipif(
    sys.platform == "win32",
    reason="создание символических ссылок на Windows требует дополнительных прав",
)


class FakeSandbox:
    """Песочница под тест: рабочая копия — заданный каталог."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace
        self.calls = 0

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        self.calls += 1
        return SandboxRunInfo(
            id=uuid.uuid4(),
            status=SANDBOX_RUNNING,
            workspace_path=str(self._workspace),
        )

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        return ExecResult(exit_code=0)

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        return SandboxProcess(container_name="", command=command, started_at=datetime.now(UTC))

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        raise NotImplementedError("Канал процесса под тест не используется")

    async def stop(self, reason: str) -> None:
        return None


def _ctx(workspace: Path | None) -> ToolRunContext:
    """Контекст вызова тулза с песочницей под тест (или без неё)."""

    sandbox = FakeSandbox(workspace) if workspace is not None else None
    return ToolRunContext(
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        tool_call_id=uuid.uuid4(),
        services=ToolServices(sandbox=sandbox),
    )


@requires_directory_fd
async def test_fs_read_returns_file_content(tmp_path: Path) -> None:
    """Чтение файла рабочей копии возвращает содержимое."""

    (tmp_path / "note.txt").write_text("привет", encoding="utf-8")

    result = await FsReadTool().execute({"path": "note.txt"}, _ctx(tmp_path))

    assert result.is_error is False
    assert result.content == "привет"


async def test_fs_read_rejects_path_outside_workspace(tmp_path: Path) -> None:
    """Путь за пределами рабочей копии отклоняется (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "secret.txt").write_text("секрет", encoding="utf-8")

    result = await FsReadTool().execute({"path": "../secret.txt"}, _ctx(workspace))

    assert result.is_error is True
    assert result.error_code == "path_outside_workspace"


@requires_symlinks
async def test_fs_read_rejects_symlink_outside_workspace(tmp_path: Path) -> None:
    """Символическая ссылка за пределы копии отклоняется так же, как .. (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("секрет", encoding="utf-8")
    os.symlink(outside, workspace / "link.txt")

    result = await FsReadTool().execute({"path": "link.txt"}, _ctx(workspace))

    assert result.is_error is True
    assert result.error_code == "path_outside_workspace"


@requires_directory_fd
async def test_fs_read_rejects_too_large_file(tmp_path: Path) -> None:
    """Чтение файла больше лимита отклоняется (D5)."""

    (tmp_path / "big.txt").write_bytes(b"x" * (MAX_READ_BYTES + 1))

    result = await FsReadTool().execute({"path": "big.txt"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "file_too_large"


@requires_directory_fd
async def test_fs_read_rejects_directory(tmp_path: Path) -> None:
    """Нерегулярный файл не читается (D5)."""

    (tmp_path / "dir").mkdir()

    result = await FsReadTool().execute({"path": "dir"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "not_a_regular_file"


@requires_directory_fd
async def test_fs_read_reports_missing_file(tmp_path: Path) -> None:
    """Отсутствующий файл — ошибка тулза, а не отказ хода (D3)."""

    result = await FsReadTool().execute({"path": "absent.txt"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "not_found"


async def test_fs_read_without_sandbox_reports_unavailable(tmp_path: Path) -> None:
    """Без песочницы рабочей копии нет: тулз сообщает об этом моделью (D5)."""

    result = await FsReadTool().execute({"path": "note.txt"}, _ctx(None))

    assert result.is_error is True
    assert result.error_code == "sandbox_unavailable"


@requires_directory_fd
async def test_fs_list_lists_entries(tmp_path: Path) -> None:
    """Список каталога показывает записи рабочей копии."""

    (tmp_path / "note.txt").write_text("привет", encoding="utf-8")
    (tmp_path / "sub").mkdir()

    result = await FsListTool().execute({}, _ctx(tmp_path))

    assert result.is_error is False
    assert "note.txt" in result.content
    assert "sub/" in result.content


async def test_fs_list_rejects_path_outside_workspace(tmp_path: Path) -> None:
    """Каталог за пределами рабочей копии не перечисляется (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = await FsListTool().execute({"path": ".."}, _ctx(workspace))

    assert result.is_error is True
    assert result.error_code == "path_outside_workspace"


@requires_directory_fd
async def test_fs_write_creates_file(tmp_path: Path) -> None:
    """Запись создаёт файл рабочей копии."""

    result = await FsWriteTool().execute(
        {"path": "out/note.txt", "content": "текст"}, _ctx(tmp_path)
    )

    assert result.is_error is False
    assert (tmp_path / "out" / "note.txt").read_text(encoding="utf-8") == "текст"


@requires_directory_fd
async def test_fs_write_overwrites_file(tmp_path: Path) -> None:
    """Повторная запись перезаписывает файл."""

    (tmp_path / "note.txt").write_text("старое", encoding="utf-8")

    result = await FsWriteTool().execute({"path": "note.txt", "content": "новое"}, _ctx(tmp_path))

    assert result.is_error is False
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "новое"


async def test_fs_write_rejects_too_large_content(tmp_path: Path) -> None:
    """Запись больше лимита отклоняется (D5)."""

    result = await FsWriteTool().execute(
        {"path": "big.txt", "content": "x" * (MAX_WRITE_BYTES + 1)}, _ctx(tmp_path)
    )

    assert result.is_error is True
    assert result.error_code == "file_too_large"
    assert not (tmp_path / "big.txt").exists()


async def test_fs_write_rejects_path_outside_workspace(tmp_path: Path) -> None:
    """Запись за пределы рабочей копии отклоняется (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = await FsWriteTool().execute(
        {"path": "../escaped.txt", "content": "текст"}, _ctx(workspace)
    )

    assert result.is_error is True
    assert result.error_code == "path_outside_workspace"
    assert not (tmp_path / "escaped.txt").exists()


@requires_directory_fd
async def test_fs_search_finds_matches(tmp_path: Path) -> None:
    """Поиск находит совпадения по регулярному выражению."""

    (tmp_path / "a.py").write_text("def first():\n    pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def second():\n    pass\n", encoding="utf-8")

    result = await FsSearchTool().execute({"pattern": "def "}, _ctx(tmp_path))

    assert result.is_error is False
    assert "a.py:1" in result.content
    assert "b.py:1" in result.content


@requires_directory_fd
async def test_fs_search_skips_binary_files(tmp_path: Path) -> None:
    """Бинарные файлы поиском не читаются (D5)."""

    (tmp_path / "binary.bin").write_bytes(bytes([0]) + b"def hidden\n")
    (tmp_path / "text.py").write_text("def visible():\n    pass\n", encoding="utf-8")

    result = await FsSearchTool().execute({"pattern": "def "}, _ctx(tmp_path))

    assert result.is_error is False
    assert "text.py:1" in result.content
    assert "binary.bin" not in result.content


@requires_directory_fd
async def test_fs_search_respects_max_results(tmp_path: Path) -> None:
    """Число совпадений ограничено аргументом max_results (D3)."""

    (tmp_path / "many.py").write_text(
        "\n".join(f"match {index}" for index in range(10)), encoding="utf-8"
    )

    result = await FsSearchTool().execute({"pattern": "match", "max_results": 3}, _ctx(tmp_path))

    assert result.is_error is False
    assert len(result.content.splitlines()) == 3


async def test_fs_search_rejects_invalid_regex(tmp_path: Path) -> None:
    """Некорректное регулярное выражение — ошибка аргументов (D3)."""

    result = await FsSearchTool().execute({"pattern": "([unclosed"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "invalid_arguments"


async def test_fs_search_rejects_path_outside_workspace(tmp_path: Path) -> None:
    """Поиск за пределами рабочей копии отклоняется (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = await FsSearchTool().execute({"pattern": "x", "path": ".."}, _ctx(workspace))

    assert result.is_error is True
    assert result.error_code == "path_outside_workspace"


async def test_fs_write_rejects_git_directory(tmp_path: Path) -> None:
    """Запись в каталог метаданных git запрещена (D6)."""

    (tmp_path / ".git").mkdir()

    result = await FsWriteTool().execute({"path": ".git", "content": "подмена"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "tool_failed"
    assert (tmp_path / ".git").is_dir()


async def test_fs_write_rejects_git_config(tmp_path: Path) -> None:
    """Запись внутрь метаданных git запрещена (D6)."""

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")

    result = await FsWriteTool().execute(
        {"path": ".git/config", "content": "подмена"}, _ctx(tmp_path)
    )

    assert result.is_error is True
    assert result.error_code == "tool_failed"
    assert (git_dir / "config").read_text(encoding="utf-8") == "[core]\n"


async def test_fs_write_rejects_git_file_replacement(tmp_path: Path) -> None:
    """Подмена файла .git рабочей копии запрещена (D6)."""

    git_file = tmp_path / ".git"
    git_file.write_text("gitdir: /elsewhere\n", encoding="utf-8")

    result = await FsWriteTool().execute(
        {"path": ".git", "content": "gitdir: /attacker"}, _ctx(tmp_path)
    )

    assert result.is_error is True
    assert result.error_code == "tool_failed"
    assert git_file.read_text(encoding="utf-8") == "gitdir: /elsewhere\n"


@requires_symlinks
async def test_fs_write_rejects_git_path_through_symlink(tmp_path: Path) -> None:
    """Ссылка внутрь метаданных git не обходит запрет (D6)."""

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    os.symlink(git_dir / "config", tmp_path / "link")

    result = await FsWriteTool().execute({"path": "link", "content": "подмена"}, _ctx(tmp_path))

    assert result.is_error is True
    assert result.error_code == "tool_failed"
    assert (git_dir / "config").read_text(encoding="utf-8") == "[core]\n"


@requires_directory_fd
async def test_fs_write_allows_subdirectory(tmp_path: Path) -> None:
    """Обычная запись в подкаталог рабочей копии проходит (D5)."""

    result = await FsWriteTool().execute(
        {"path": "src/module.py", "content": "код"}, _ctx(tmp_path)
    )

    assert result.is_error is False
    assert (tmp_path / "src" / "module.py").read_text(encoding="utf-8") == "код"


@requires_directory_fd
async def test_fs_read_allows_git_metadata(tmp_path: Path) -> None:
    """Чтение метаданных git не запрещено: запрет только на запись (D6)."""

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")

    result = await FsReadTool().execute({"path": ".git/config"}, _ctx(tmp_path))

    assert result.is_error is False
    assert result.content == "[core]\n"


@requires_symlinks
async def test_fs_search_does_not_follow_symlink_swapped_after_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Подмена файла на симлинк после проверки не читает файл вне рабочей копии (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("def secret_outside():\n    pass\n", encoding="utf-8")
    target = workspace / "a.py"
    target.write_text("def inside():\n    pass\n", encoding="utf-8")
    original = paths.resolve_in_workspace
    swapped = False

    def swapping(root: Path, candidate: str | Path) -> Path:
        nonlocal swapped
        resolved = original(root, candidate)
        if not swapped and Path(candidate).name == "a.py":
            swapped = True
            target.unlink()
            target.symlink_to(outside)
        return resolved

    monkeypatch.setattr(paths, "resolve_in_workspace", swapping)
    monkeypatch.setattr(fs, "resolve_in_workspace", swapping)

    result = await FsSearchTool().execute({"pattern": "def "}, _ctx(workspace))

    assert result.is_error is False
    assert "secret_outside" not in result.content
    assert "inside" not in result.content


@requires_symlinks
async def test_fs_list_does_not_follow_symlinks(tmp_path: Path) -> None:
    """Список не разыменовывает символические ссылки: тип и размер — собственные (D5)."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x" * 500, encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)
    (workspace / "note.txt").write_text("привет", encoding="utf-8")

    result = await FsListTool().execute({}, _ctx(workspace))

    assert result.is_error is False
    assert "link.txt (символическая ссылка)" in result.content
    assert "500" not in result.content
