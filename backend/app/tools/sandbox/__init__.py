"""Песочница хода: драйвер Docker, конфайнмент путей, git-операции хоста, менеджер и уборка.

Слой песочницы отвечает за границу исполнения кода агента: контейнер без сети и
привилегий, рабочая копия с git-метаданными только на чтение, файловые операции с
конфайнментом путей и уборку осиротевших песочниц (D5, D6, D17).
"""

from app.tools.sandbox.cleanup import (
    CleanupResult,
    cleanup_orphaned_sandboxes,
)
from app.tools.sandbox.driver import (
    DockerSandboxDriver,
    SandboxExecTimeoutError,
    SandboxUnavailableError,
)
from app.tools.sandbox.git import (
    GitMetadataTamperedError,
    HostGitService,
    PushRejectedError,
    RepositoryConfig,
    RepositoryNotConfiguredError,
    WorktreeInfo,
    repository_aad,
    repository_config,
    sandbox_branch,
)
from app.tools.sandbox.manager import SandboxManagerImpl
from app.tools.sandbox.paths import (
    FileTooLargeError,
    NotARegularFileError,
    PathOutsideWorkspaceError,
    read_text_file,
    resolve_in_workspace,
    write_text_file,
)

__all__ = [
    "CleanupResult",
    "DockerSandboxDriver",
    "FileTooLargeError",
    "GitMetadataTamperedError",
    "HostGitService",
    "NotARegularFileError",
    "PathOutsideWorkspaceError",
    "PushRejectedError",
    "RepositoryConfig",
    "RepositoryNotConfiguredError",
    "SandboxExecTimeoutError",
    "SandboxManagerImpl",
    "SandboxUnavailableError",
    "WorktreeInfo",
    "cleanup_orphaned_sandboxes",
    "read_text_file",
    "repository_aad",
    "repository_config",
    "resolve_in_workspace",
    "sandbox_branch",
    "write_text_file",
]
