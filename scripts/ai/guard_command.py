#!/usr/bin/env python3
"""PreToolUse-гард безопасности команд, секретов и корневого дерева для Antigravity и MiniMax.

Блокирует (`deny`):
1. Прямой git push в защищённые ветки (`trunk`, `main`) и `--force` в общие ветки (включая
   subshell, `--namespace` и обходы через `git -c alias.*`).
2. Чтение/запись секретных `.env`-файлов агентом (включая симлинки на `.env`, но разрешая
   `.env.example`/`.env.sample`).
3. Разрушительный `DROP DATABASE berry` на основной dev-базе (разрешая `berry_wt_*`,
   `berry_eval*`, `berry_test*`).
4. Правку файлов, shell-запись, снятие чужого lock (`.git/berry-primary-tree.lock`) и
   мутирующие git/make-команды в заблокированном корневом рабочем дереве.

Переводит в подтверждение человека (`ask`):
- `git reset --hard` и `git clean -f*`;
- правку корневого дерева при наличии активных параллельных дочерних worktree без блокировки
  (в режиме `BERRY_PRIMARY_TREE_GUARD=strict` переводится в `deny`, при `off` отключается).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROTECTED_BRANCHES = frozenset({"trunk", "main", "master"})
ALLOWED_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist")
PRIMARY_LOCK_FILENAME = "berry-primary-tree.lock"

FILE_READ_TOOLS = frozenset({"read_file", "view_file", "read"})
FILE_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "write",
        "edit",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
    }
)
FILE_READ_WRITE_TOOLS = FILE_READ_TOOLS | FILE_WRITE_TOOLS

SHELL_TOOLS = frozenset({"run_command", "bash", "execute_command", "shell"})
SHELL_READ_VERBS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "bat",
        "nl",
        "sed",
        "awk",
        "grep",
        "rg",
        "egrep",
        "fgrep",
        "strings",
        "xxd",
        "hexdump",
    }
)
SHELL_WRITE_VERBS = frozenset(
    {
        "rm",
        "mv",
        "cp",
        "tee",
        "touch",
        "truncate",
        "install",
        "ln",
        "chmod",
        "chown",
    }
)
MUTATING_GIT_SUBCOMMANDS = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "merge",
        "mv",
        "pull",
        "rebase",
        "reset",
        "restore",
        "revert",
        "rm",
        "stash",
        "switch",
    }
)
GIT_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--config-env",
        "--exec-path",
        "--super-prefix",
        "--list-cmds",
    }
)
MUTATING_MAKE_TARGETS = frozenset(
    {
        "up",
        "down",
        "e2e",
        "e2e-reset",
        "format",
        "migrate",
        "migrate-down",
    }
)
MAKE_VALUE_FLAGS = frozenset(
    {"-C", "--directory", "-f", "--file", "--makefile", "-I", "-j", "-o", "-W"}
)
SAFE_WORKTREE_SUBCOMMANDS = frozenset(
    {
        "new",
        "list",
        "rm",
        "env-get",
        "ensure-eval-db",
        "run-eval",
    }
)

SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\||\n)+")
REDIR_TARGET_RE = re.compile(r"(?:^|[^<>=-])>{1,2}\|?\s*([^\s;&|<>]+)")
DROP_DB_RE = re.compile(
    r"\bdrop\s+database\s+(?:if\s+exists\s+)?[\"`']?([a-zA-Z0-9_]+)[\"`']?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GuardDecision:
    """Решение PreToolUse-гарда."""

    decision: str  # "allow" | "deny" | "ask"
    reason: str = ""


@dataclass(frozen=True)
class WorktreeTopology:
    """Быстрый снимок топологии git worktree и блокировки корня без запуска подпроцессов."""

    primary_root: Path
    linked_roots: tuple[Path, ...]
    primary_lock: dict[str, Any] | None


def _is_secret_env_name(name: str) -> bool:
    if not (name == ".env" or name.startswith(".env.")):
        return False
    return not any(name.endswith(suffix) for suffix in ALLOWED_ENV_SUFFIXES)


def is_secret_env_path(raw_path: str, *, base_dir: Path | None = None) -> bool:
    """Проверяет, указывает ли путь (или его симлинк-цель) на секретный .env файл."""
    cleaned = raw_path.strip().strip("'\"")
    if not cleaned:
        return False
    path_obj = Path(cleaned)
    if _is_secret_env_name(path_obj.name):
        return True
    try:
        candidate = (
            path_obj
            if path_obj.is_absolute()
            else ((base_dir / path_obj) if base_dir else path_obj)
        )
        resolved = candidate.resolve(strict=False)
        if _is_secret_env_name(resolved.name):
            return True
    except OSError:
        pass
    return False


def _find_git_root(start: Path) -> Path | None:
    """Поднимается по родителям и ищет ближайший каталог с `.git` (не вложенный AGENTS.md)."""
    current = start.resolve(strict=False)
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _resolve_git_common_dir(repo_root: Path) -> Path | None:
    """Находит `.git` (git-common-dir) для корня, подкаталога или дочернего worktree."""
    git_root = _find_git_root(repo_root)
    if git_root is None:
        return None
    dot_git = git_root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if not text.startswith("gitdir:"):
            return None
        raw_gitdir = text.split(":", 1)[1].strip()
        gitdir = Path(raw_gitdir)
        if not gitdir.is_absolute():
            gitdir = (git_root / gitdir).resolve()
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            try:
                raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return gitdir.resolve()
            common = Path(raw_common)
            if not common.is_absolute():
                common = (gitdir / common).resolve()
            return common
        return gitdir.resolve()
    return None


def inspect_worktree_topology(repo_root: Path) -> WorktreeTopology | None:
    """Читает расположение корня, живых дочерних worktree и файла блокировки за < 2 мс."""
    common_dir = _resolve_git_common_dir(repo_root)
    if common_dir is None or common_dir.name != ".git":
        return None
    primary_root = common_dir.parent.resolve()

    linked: list[Path] = []
    seen: set[Path] = set()
    wt_meta_dir = common_dir / "worktrees"
    if wt_meta_dir.is_dir():
        for entry in sorted(wt_meta_dir.iterdir()):
            gitdir_file = entry / "gitdir"
            if not gitdir_file.is_file():
                continue
            try:
                raw_target = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not raw_target:
                continue
            target_git = Path(raw_target)
            if not target_git.is_absolute():
                target_git = (entry / target_git).resolve()
            wt_root = target_git.parent.resolve()
            if wt_root != primary_root and wt_root.is_dir() and wt_root not in seen:
                seen.add(wt_root)
                linked.append(wt_root)

    lock_data: dict[str, Any] | None = None
    lock_file = common_dir / PRIMARY_LOCK_FILENAME
    if lock_file.is_file():
        try:
            parsed = json.loads(lock_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                lock_data = parsed
        except (OSError, json.JSONDecodeError):
            lock_data = {"owner": "unknown", "reason": "unreadable lock file"}

    return WorktreeTopology(
        primary_root=primary_root,
        linked_roots=tuple(linked),
        primary_lock=lock_data,
    )


def _is_subpath(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def is_in_primary_tree(target_path: Path, topology: WorktreeTopology) -> bool:
    """Возвращает True, если канонический путь лежит в корневом дереве (вне дочерних worktree)."""
    resolved = target_path.resolve(strict=False)
    primary = topology.primary_root.resolve(strict=False)
    if not _is_subpath(resolved, primary):
        return False
    if _is_subpath(resolved, (primary / ".worktrees").resolve(strict=False)):
        return False
    return all(not _is_subpath(resolved, wt.resolve(strict=False)) for wt in topology.linked_roots)


def _is_primary_lock_target(target_path: Path, topology: WorktreeTopology) -> bool:
    lock_resolved = (topology.primary_root / ".git" / PRIMARY_LOCK_FILENAME).resolve(strict=False)
    return target_path.resolve(strict=False) == lock_resolved


def _evaluate_primary_tree_policy(
    topology: WorktreeTopology,
    *,
    env: Mapping[str, str] | None = None,
    lock_only: bool = False,
) -> GuardDecision | None:
    """Оценивает допустимость записи в корневое рабочее дерево (или снятия его блокировки)."""
    active_env = os.environ if env is None else env
    if active_env.get("BERRY_ALLOW_PRIMARY_TREE_EDIT") == "1":
        return None

    if topology.primary_lock is not None:
        owner = str(topology.primary_lock.get("owner") or "unknown")
        if active_env.get("BERRY_PRIMARY_LOCK_OWNER") == owner:
            return None
        reason_raw = str(topology.primary_lock.get("reason") or "").strip()
        suffix = f": {reason_raw}" if reason_raw else ""
        return GuardDecision(
            decision="deny",
            reason=(
                f"Корневое дерево репозитория заблокировано (owner={owner}{suffix}). "
                "Переключитесь на изолированный worktree (`make worktree-new TASK=<slug>`) "
                "или снимите блокировку от имени владельца (`make worktree-unlock`)."
            ),
        )

    if lock_only:
        return None

    if topology.linked_roots:
        mode = (active_env.get("BERRY_PRIMARY_TREE_GUARD") or "ask").strip().lower()
        if mode == "off":
            return None
        decision = "deny" if mode == "strict" else "ask"
        return GuardDecision(
            decision=decision,
            reason=(
                f"В репозитории активны параллельные worktree ({len(topology.linked_roots)}): "
                "правка корневого дерева может пересечься с соседней сессией. "
                "Работайте внутри `.worktrees/<slug>` или подтвердите правку корня "
                "(override: BERRY_ALLOW_PRIMARY_TREE_EDIT=1)."
            ),
        )

    return None


def _clean_subshell_tokens(tokens: list[str]) -> list[str]:
    """Снимает ведущие/хвостовые символы subshell-группировки `(`, `{`, `!`, `)`, `}`."""
    cleaned: list[str] = []
    for idx, tok in enumerate(tokens):
        item = tok
        if idx == 0:
            while item.startswith(("(", "{", "!")):
                item = item[1:]
        while item.endswith((")", "}")):
            item = item[:-1]
        if item:
            cleaned.append(item)
    return cleaned


def _split_shell_segments(command_line: str) -> list[tuple[str, list[str]]]:
    """Разбивает командную строку на `(raw_segment, tokens)` без падения на кавычках."""
    segments: list[tuple[str, list[str]]] = []
    for raw_seg in SEGMENT_SPLIT_RE.split(command_line):
        seg = raw_seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        tokens = _clean_subshell_tokens(tokens)
        if tokens:
            segments.append((seg, tokens))
    return segments


def _extract_inline_env_and_strip(tokens: list[str]) -> tuple[dict[str, str], list[str]]:
    """Извлекает ведущие присваивания VAR=val и убирает обёртки env/command."""
    inline_env: dict[str, str] = {}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("env", "command", "sudo", "nohup"):
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            k, v = tok.split("=", 1)
            inline_env[k] = v
            idx += 1
            continue
        break
    return inline_env, tokens[idx:]


def _resolve_cd_target(tokens: list[str], base_cwd: Path) -> Path | None:
    """Извлекает целевой каталог из `cd [-L|-P] [--] <dir>` или `pushd <dir>`."""
    idx = 1
    while idx < len(tokens):
        arg = tokens[idx]
        if arg == "--":
            idx += 1
            break
        if arg.startswith("-") and arg != "-":
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return None
    raw_dir = tokens[idx]
    if raw_dir == "-":
        return None
    target = Path(raw_dir)
    return (target if target.is_absolute() else (base_cwd / target)).resolve(strict=False)


def _extract_git_subcommand_and_dirs(
    git_args: list[str],
    base_cwd: Path,
    inline_env: Mapping[str, str],
) -> tuple[str | None, list[str], list[Path], bool]:
    """Извлекает подкоманду git, аргументы, целевые каталоги и флаг `-c alias.*`."""
    idx = 0
    current_dir = base_cwd
    touched_dirs: list[Path] = []
    has_alias_override = False

    for env_key in ("GIT_WORK_TREE", "GIT_DIR"):
        raw_val = inline_env.get(env_key)
        if raw_val:
            p = Path(raw_val)
            resolved = (p if p.is_absolute() else (base_cwd / p)).resolve(strict=False)
            touched_dirs.append(resolved.parent if env_key == "GIT_DIR" else resolved)

    while idx < len(git_args):
        arg = git_args[idx]
        if arg == "-C" and idx + 1 < len(git_args):
            p = Path(git_args[idx + 1])
            current_dir = (p if p.is_absolute() else (current_dir / p)).resolve(strict=False)
            idx += 2
            continue
        if arg.startswith("-C") and len(arg) > 2:
            p = Path(arg[2:])
            current_dir = (p if p.is_absolute() else (current_dir / p)).resolve(strict=False)
            idx += 1
            continue
        if arg == "-c" and idx + 1 < len(git_args):
            if git_args[idx + 1].strip().lower().startswith("alias."):
                has_alias_override = True
            idx += 2
            continue
        if arg.startswith("-c") and len(arg) > 2:
            if arg[2:].strip().lower().startswith("alias."):
                has_alias_override = True
            idx += 1
            continue
        if arg in ("--work-tree", "--git-dir") and idx + 1 < len(git_args):
            p = Path(git_args[idx + 1])
            resolved = (p if p.is_absolute() else (current_dir / p)).resolve(strict=False)
            touched_dirs.append(resolved.parent if arg == "--git-dir" else resolved)
            idx += 2
            continue
        if arg.startswith("--work-tree="):
            p = Path(arg.split("=", 1)[1])
            touched_dirs.append((p if p.is_absolute() else (current_dir / p)).resolve(strict=False))
            idx += 1
            continue
        if arg.startswith("--git-dir="):
            p = Path(arg.split("=", 1)[1])
            resolved = (p if p.is_absolute() else (current_dir / p)).resolve(strict=False)
            touched_dirs.append(resolved.parent)
            idx += 1
            continue
        if arg in GIT_VALUE_FLAGS and idx + 1 < len(git_args):
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        break

    touched_dirs.append(current_dir)
    if idx >= len(git_args):
        return None, [], touched_dirs, has_alias_override
    return git_args[idx], git_args[idx + 1 :], touched_dirs, has_alias_override


def _extract_make_targets_and_dir(make_args: list[str], base_cwd: Path) -> tuple[list[str], Path]:
    """Разбирает аргументы `make`, учитывая `-C <dir>`, `-C<dir>`, `--directory` и цели."""
    target_dir = base_cwd
    targets: list[str] = []
    idx = 0
    while idx < len(make_args):
        arg = make_args[idx]
        if arg in ("-C", "--directory") and idx + 1 < len(make_args):
            p = Path(make_args[idx + 1])
            target_dir = (p if p.is_absolute() else (target_dir / p)).resolve(strict=False)
            idx += 2
            continue
        if arg.startswith("-C") and len(arg) > 2:
            p = Path(arg[2:])
            target_dir = (p if p.is_absolute() else (target_dir / p)).resolve(strict=False)
            idx += 1
            continue
        if arg.startswith("--directory="):
            p = Path(arg.split("=", 1)[1])
            target_dir = (p if p.is_absolute() else (target_dir / p)).resolve(strict=False)
            idx += 1
            continue
        if arg in MAKE_VALUE_FLAGS and idx + 1 < len(make_args):
            idx += 2
            continue
        if arg.startswith("-") or "=" in arg:
            idx += 1
            continue
        targets.append(arg)
        idx += 1
    return targets, target_dir


def _match_worktree_cli_subcommand(
    tokens: list[str],
    base_cwd: Path,
    topology: WorktreeTopology | None,
) -> str | None:
    """Возвращает подкоманду, только если запущен строго `python[3] .../scripts/ai/worktree.py`."""
    if len(tokens) < 3:
        return None
    script_tok = tokens[1]
    if script_tok.startswith("-"):
        return None
    script_path = Path(script_tok)
    if script_path.name != "worktree.py":
        return None
    normalized_parts = script_path.parts
    if len(normalized_parts) < 3 or normalized_parts[-3:] != ("scripts", "ai", "worktree.py"):
        return None
    if topology is not None:
        resolved_script = (
            script_path if script_path.is_absolute() else (base_cwd / script_path)
        ).resolve(strict=False)
        allowed_scripts = {
            (topology.primary_root / "scripts" / "ai" / "worktree.py").resolve(strict=False),
            *[
                (wt / "scripts" / "ai" / "worktree.py").resolve(strict=False)
                for wt in topology.linked_roots
            ],
        }
        if resolved_script not in allowed_scripts:
            return None

    idx = 2
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--repo-root" and idx + 1 < len(tokens):
            idx += 2
            continue
        if tok.startswith("--repo-root="):
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok
    return None


def _check_git_segment(
    git_args: list[str],
    inline_env: Mapping[str, str],
) -> GuardDecision | None:
    """Проверяет подкоманды git (push, reset, clean, alias)."""
    subcmd, rest, _, has_alias_override = _extract_git_subcommand_and_dirs(
        git_args, Path("."), inline_env
    )
    if has_alias_override:
        return GuardDecision(
            decision="deny",
            reason="Переопределение git-алиасов через `-c alias.*` запрещено.",
        )
    if subcmd is None:
        return None

    if subcmd == "push":
        has_force = any(a in ("-f", "--force") or a.startswith("--force-with-lease") for a in rest)
        positional = [a for a in rest if not a.startswith("-")]
        refspecs = positional[1:] if len(positional) >= 2 else []
        for spec in refspecs:
            target = spec.lstrip("+").split(":")[-1]
            target_branch = target.removeprefix("refs/heads/")
            if target_branch in PROTECTED_BRANCHES:
                return GuardDecision(
                    decision="deny",
                    reason=(
                        f"Прямой git push в защищённую ветку '{target_branch}' запрещён. "
                        "Работайте в feature-ветке от trunk и открывайте PR."
                    ),
                )
        if has_force and not refspecs:
            return GuardDecision(
                decision="deny",
                reason=(
                    "Команда git push --force без явного указания feature-ветки запрещена: "
                    "укажите конкретную рабочую ветку (не trunk)."
                ),
            )
        if has_force:
            for spec in refspecs:
                target_branch = spec.lstrip("+").split(":")[-1].removeprefix("refs/heads/")
                if target_branch in PROTECTED_BRANCHES or target_branch.startswith("release/"):
                    return GuardDecision(
                        decision="deny",
                        reason=(
                            f"Принудительный push (--force) в ветку '{target_branch}' запрещён."
                        ),
                    )

    if subcmd == "reset" and "--hard" in rest:
        return GuardDecision(
            decision="ask",
            reason=(
                "Команда git reset --hard уничтожает незакоммиченные изменения "
                "и требует подтверждения."
            ),
        )

    if subcmd == "clean":
        has_force_clean = any(
            a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
            for a in rest
        )
        if has_force_clean:
            return GuardDecision(
                decision="ask",
                reason=(
                    "Команда git clean -f удаляет неотслеживаемые файлы и требует подтверждения."
                ),
            )

    return None


def _check_shell_redirections(
    raw_seg: str,
    effective_cwd: Path,
    topology: WorktreeTopology | None,
    env: Mapping[str, str] | None,
) -> GuardDecision | None:
    """Проверяет shell-перенаправления (`>`, `>>`, `>|`) на запись в `.env`, lock или корень."""
    ask_decision: GuardDecision | None = None
    for match in REDIR_TARGET_RE.finditer(raw_seg):
        raw_target = match.group(1).strip().strip("'\"")
        if not raw_target or raw_target == "/dev/null" or raw_target.startswith("&"):
            continue
        p = Path(raw_target)
        path_obj = p if p.is_absolute() else (effective_cwd / p)
        if is_secret_env_path(str(path_obj), base_dir=effective_cwd):
            return GuardDecision(
                decision="deny",
                reason=(
                    f"Запись или перезапись секретного файла '{path_obj.name}' агентом запрещена."
                ),
            )
        if topology is None:
            continue
        if _is_primary_lock_target(path_obj, topology):
            lock_decision = _evaluate_primary_tree_policy(topology, env=env, lock_only=True)
            if lock_decision is not None:
                return lock_decision
        if is_in_primary_tree(path_obj, topology):
            wt_decision = _evaluate_primary_tree_policy(topology, env=env)
            if wt_decision is not None:
                if wt_decision.decision == "deny":
                    return wt_decision
                ask_decision = wt_decision
    return ask_decision


def _check_shell_file_targets(
    cmd_name: str,
    tokens: list[str],
    effective_cwd: Path,
    topology: WorktreeTopology,
    env: Mapping[str, str] | None,
) -> GuardDecision | None:
    """Проверяет файловые write/delete-команды shell на запись в `.env`, lock или корень."""
    candidate_paths: list[Path] = []
    is_sed_inplace = cmd_name == "sed" and any(
        t == "-i" or t.startswith("-i") or t == "--in-place" or t.startswith("--in-place=")
        for t in tokens[1:]
    )
    if cmd_name in SHELL_WRITE_VERBS or is_sed_inplace:
        for arg in tokens[1:]:
            if arg.startswith("-"):
                continue
            p = Path(arg)
            candidate_paths.append(p if p.is_absolute() else (effective_cwd / p))

    ask_decision: GuardDecision | None = None
    for path_obj in candidate_paths:
        if is_secret_env_path(str(path_obj), base_dir=effective_cwd):
            return GuardDecision(
                decision="deny",
                reason=(
                    f"Запись или перезапись секретного файла '{path_obj.name}' агентом запрещена."
                ),
            )
        if _is_primary_lock_target(path_obj, topology):
            lock_decision = _evaluate_primary_tree_policy(topology, env=env, lock_only=True)
            if lock_decision is not None:
                return lock_decision
        if is_in_primary_tree(path_obj, topology):
            wt_decision = _evaluate_primary_tree_policy(topology, env=env)
            if wt_decision is not None:
                if wt_decision.decision == "deny":
                    return wt_decision
                ask_decision = wt_decision
    return ask_decision


def evaluate_shell_command(
    command_line: str,
    *,
    repo_root: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> GuardDecision:
    """Оценивает безопасность shell-команды (включая защиту корневого дерева и lock)."""
    # 1. Защита основной базы данных berry от DROP DATABASE.
    for match in DROP_DB_RE.finditer(command_line):
        db_name = match.group(1).lower()
        if db_name == "berry" or (
            not db_name.startswith("berry_wt_")
            and not db_name.startswith("berry_eval")
            and not db_name.startswith("berry_test")
            and db_name.startswith("berry")
        ):
            return GuardDecision(
                decision="deny",
                reason=(
                    f"Удаление основной базы данных '{match.group(1)}' запрещено. "
                    "Разрешены только изолированные базы berry_wt_*, berry_eval*, berry_test*."
                ),
            )

    topology = inspect_worktree_topology(repo_root) if repo_root is not None else None
    effective_cwd = (cwd or repo_root or Path(".")).resolve(strict=False)
    ask_decision: GuardDecision | None = None

    for raw_seg, raw_tokens in _split_shell_segments(command_line):
        # Перенаправления (`>`, `>>`) проверяем ДО любых ранних `continue` (cd / worktree.py).
        redir_decision = _check_shell_redirections(raw_seg, effective_cwd, topology, env)
        if redir_decision is not None:
            if redir_decision.decision == "deny":
                return redir_decision
            ask_decision = redir_decision

        inline_env, tokens = _extract_inline_env_and_strip(raw_tokens)
        if not tokens:
            continue
        cmd_name = Path(tokens[0]).name

        # Отслеживаем переходы `cd [-L|-P] [--] <dir>` и `pushd <dir>` в цепочках команд.
        if cmd_name in ("cd", "pushd"):
            next_dir = _resolve_cd_target(tokens, effective_cwd)
            if next_dir is not None:
                effective_cwd = next_dir
            continue

        # Узкий белый список подкоманд `scripts/ai/worktree.py` (lock/unlock проверяют чужой lock).
        if cmd_name in ("python", "python3"):
            wt_subcmd = _match_worktree_cli_subcommand(tokens, effective_cwd, topology)
            if wt_subcmd is not None:
                if wt_subcmd in SAFE_WORKTREE_SUBCOMMANDS:
                    continue
                if wt_subcmd in ("lock", "unlock") and topology is not None:
                    lock_decision = _evaluate_primary_tree_policy(topology, env=env, lock_only=True)
                    if lock_decision is not None:
                        return lock_decision
                    continue

        if cmd_name == "git":
            git_result = _check_git_segment(tokens[1:], inline_env)
            if git_result is not None:
                if git_result.decision == "deny":
                    return git_result
                ask_decision = git_result

            if topology is not None:
                subcmd, _rest, git_dirs, _ = _extract_git_subcommand_and_dirs(
                    tokens[1:], effective_cwd, inline_env
                )
                if subcmd in MUTATING_GIT_SUBCOMMANDS and any(
                    is_in_primary_tree(d, topology) for d in git_dirs
                ):
                    wt_decision = _evaluate_primary_tree_policy(topology, env=env)
                    if wt_decision is not None:
                        if wt_decision.decision == "deny":
                            return wt_decision
                        ask_decision = wt_decision

        if cmd_name == "make" and topology is not None:
            make_targets, make_dir = _extract_make_targets_and_dir(tokens[1:], effective_cwd)
            if any(t in ("worktree-lock", "worktree-unlock") for t in make_targets):
                lock_decision = _evaluate_primary_tree_policy(topology, env=env, lock_only=True)
                if lock_decision is not None:
                    return lock_decision
            if any(t in MUTATING_MAKE_TARGETS for t in make_targets) and is_in_primary_tree(
                make_dir, topology
            ):
                wt_decision = _evaluate_primary_tree_policy(topology, env=env)
                if wt_decision is not None:
                    if wt_decision.decision == "deny":
                        return wt_decision
                    ask_decision = wt_decision

        # 2. Защита секретного .env (включая симлинки) от вывода в stdout в контекст модели.
        if cmd_name in SHELL_READ_VERBS:
            for arg in tokens[1:]:
                if arg.startswith("-"):
                    continue
                if is_secret_env_path(arg, base_dir=effective_cwd):
                    return GuardDecision(
                        decision="deny",
                        reason=(
                            f"Чтение секретного файла '{arg}' в контекст модели запрещено. "
                            "Используйте deploy/.env.example или backend/app/core/config.py."
                        ),
                    )

        # 3. Защита корневого дерева и lock-файла от shell-записи/удаления.
        if topology is not None:
            shell_file_decision = _check_shell_file_targets(
                cmd_name, tokens, effective_cwd, topology, env
            )
            if shell_file_decision is not None:
                if shell_file_decision.decision == "deny":
                    return shell_file_decision
                ask_decision = shell_file_decision

    if ask_decision is not None:
        return ask_decision
    return GuardDecision(decision="allow")


def evaluate_tool_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    repo_root: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> GuardDecision:
    """Оценивает вызов инструмента агента по его имени, аргументам и контексту worktree."""
    normalized_tool = tool_name.strip().lower()
    base_dir = cwd or repo_root

    if normalized_tool in FILE_READ_WRITE_TOOLS:
        target_str: str | None = None
        for key in ("Path", "path", "file_path", "TargetFile", "target_file"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                if is_secret_env_path(val, base_dir=base_dir):
                    return GuardDecision(
                        decision="deny",
                        reason=(
                            f"Прямой доступ агента к секретному файлу '{val}' запрещён в berry. "
                            "Сверьтесь с deploy/.env.example или backend/app/core/config.py."
                        ),
                    )
                if target_str is None:
                    target_str = val.strip()

        if normalized_tool in FILE_WRITE_TOOLS and target_str and repo_root is not None:
            topology = inspect_worktree_topology(repo_root)
            if topology is not None:
                raw_path = Path(target_str)
                resolved = (
                    raw_path if raw_path.is_absolute() else ((base_dir or repo_root) / raw_path)
                )
                if _is_primary_lock_target(resolved, topology):
                    lock_decision = _evaluate_primary_tree_policy(topology, env=env, lock_only=True)
                    if lock_decision is not None:
                        return lock_decision
                if is_in_primary_tree(resolved, topology):
                    wt_decision = _evaluate_primary_tree_policy(topology, env=env)
                    if wt_decision is not None:
                        return wt_decision

        return GuardDecision(decision="allow")

    if normalized_tool in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, str) and cmd.strip():
            return evaluate_shell_command(cmd, repo_root=repo_root, cwd=cwd, env=env)

    return GuardDecision(decision="allow")


def extract_tool_from_payload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Извлекает имя тулза и его аргументы из payload Antigravity или MiniMax Code."""
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or "")
        raw_args = tool_call.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}
        return name, args

    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    raw_input = payload.get("tool_input") or payload.get("toolInput")
    args = raw_input if isinstance(raw_input, dict) else {}
    return name, args


def _resolve_hook_context(explicit_root: Path | None, payload: dict[str, Any]) -> tuple[Path, Path]:
    """Определяет (repo_root, cwd) подъёмом к `.git` (без ложной привязки к вложенным AGENTS.md)."""
    cwd_candidate: Path | None = None
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cwd_candidate = Path(raw_cwd).resolve(strict=False)

    if explicit_root is not None:
        resolved = explicit_root.resolve(strict=False)
        return (_find_git_root(resolved) or resolved), (cwd_candidate or resolved)

    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list) and workspace_paths:
        first = workspace_paths[0]
        if isinstance(first, str) and first.strip():
            candidate = Path(first).resolve(strict=False)
            found_ws_root = _find_git_root(candidate)
            if found_ws_root is not None:
                return found_ws_root, (cwd_candidate or candidate)

    if cwd_candidate is not None:
        found_cwd_root = _find_git_root(cwd_candidate)
        if found_cwd_root is not None:
            return found_cwd_root, cwd_candidate

    fallback = Path(__file__).resolve().parents[2]
    return fallback, (cwd_candidate or fallback)


def main(argv: list[str] | None = None, *, stdin_text: str | None = None) -> int:
    """Точка входа PreToolUse-хука."""
    parser = argparse.ArgumentParser(description="PreToolUse-гард безопасности команд berry.")
    parser.add_argument(
        "--hook-agy",
        action="store_true",
        help="Режим Antigravity protojson (exit 0 + JSON decision на stdout).",
    )
    parser.add_argument(
        "--hook-minimax",
        action="store_true",
        help="Режим MiniMax Code (exit 2 + сообщение в stderr при блокировке).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Явный корень репозитория (для отладки и unit-тестов).",
    )
    args = parser.parse_args(argv)

    raw = (
        stdin_text
        if stdin_text is not None
        else (sys.stdin.read() if not sys.stdin.isatty() else "")
    )
    if not raw.strip():
        if args.hook_agy:
            print(json.dumps({"decision": "allow"}))
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        if args.hook_agy:
            print(json.dumps({"decision": "allow"}))
        return 0

    if not isinstance(payload, dict):
        if args.hook_agy:
            print(json.dumps({"decision": "allow"}))
        return 0

    repo_root, hook_cwd = _resolve_hook_context(args.repo_root, payload)
    tool_name, tool_args = extract_tool_from_payload(payload)
    verdict = evaluate_tool_call(tool_name, tool_args, repo_root=repo_root, cwd=hook_cwd)

    if args.hook_minimax:
        if verdict.decision == "deny":
            print(verdict.reason, file=sys.stderr)
            return 2
        if verdict.decision == "ask" and verdict.reason:
            print(f"[berry guard warning] {verdict.reason}", file=sys.stderr)
        return 0

    # Antigravity protojson PreToolUse contract: строго допустимые ключи decision и reason.
    out: dict[str, Any] = {"decision": verdict.decision}
    if verdict.reason:
        out["reason"] = verdict.reason
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
