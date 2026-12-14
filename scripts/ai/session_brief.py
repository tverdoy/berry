#!/usr/bin/env python3
"""SessionStart-инжектор компактной живой сводки состояния репозитория berry.

Формирует краткий системный бриф (<= 350 токенов):
- текущая ветка и режим git worktree (с предупреждением, если активна ветка trunk);
- назначенные порты и Compose-проект в дочернем worktree (строго без секретов);
- статус блокировки корня или наличия параллельных worktree при старте в корне;
- активные файлы потоков memory-bank/streams/*.md;
- открытые изменения OpenSpec с прогрессом чеклистов tasks.md;
- предупреждения о превышении бюджетов контекстных файлов.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

AI_DIR = Path(__file__).resolve().parent
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))

from ai_budgets import measure_budgets  # noqa: E402

CHECKBOX_DONE_RE = re.compile(r"^\s*-\s*\[\s*[xX]\s*\]\s+", re.MULTILINE)
CHECKBOX_TODO_RE = re.compile(r"^\s*-\s*\[\s*\]\s+", re.MULTILINE)
MAX_BRIEF_CHARS = 950
PRIMARY_LOCK_FILENAME = "berry-primary-tree.lock"
SAFE_BRIEF_PORT_KEYS = frozenset(
    {
        "COMPOSE_PROJECT_NAME",
        "BERRY_API_PORT",
        "BERRY_FRONTEND_PORT",
        "BERRY_POSTGRES_PORT",
    }
)


def detect_git_state(repo_root: Path) -> tuple[str, bool]:
    """Возвращает (имя_ветки, признак_дочернего_worktree) без тяжёлых подпроцессов."""
    dot_git = repo_root / ".git"
    is_linked_worktree = dot_git.is_file()

    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        branch = proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except (OSError, subprocess.SubprocessError):
        branch = "unknown"
    return branch or "unknown", is_linked_worktree


def _find_git_root(start: Path) -> Path | None:
    """Поднимается по родителям и ищет ближайший каталог с `.git`."""
    current = start.resolve(strict=False)
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _resolve_git_common_dir(repo_root: Path) -> Path | None:
    """Находит общий каталог `.git` (git-common-dir) без запуска git."""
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
        commondir = gitdir / "commondir"
        if commondir.is_file():
            try:
                raw_common = commondir.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return gitdir.resolve()
            common = Path(raw_common)
            return common if common.is_absolute() else (gitdir / common).resolve()
        return gitdir.resolve()
    return None


def read_safe_worktree_ports(repo_root: Path) -> dict[str, str]:
    """Читает только белый список несекретных портов и имени Compose-проекта из `.env`."""
    env_file = repo_root / ".env"
    if not env_file.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        raw = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        key = k.strip()
        if key not in SAFE_BRIEF_PORT_KEYS:
            continue
        val = v.strip().strip("'\"")
        if key == "COMPOSE_PROJECT_NAME":
            if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", val):
                result[key] = val
        elif val.isascii() and val.isdigit():
            result[key] = val
    return result


def inspect_primary_isolation_status(repo_root: Path) -> tuple[dict[str, Any] | None, int]:
    """Возвращает (метаданные_блокировки_корня, число_живых_дочерних_worktree)."""
    common_dir = _resolve_git_common_dir(repo_root)
    if common_dir is None or common_dir.name != ".git":
        return None, 0
    primary_root = common_dir.parent.resolve()

    lock_info: dict[str, Any] | None = None
    lock_file = common_dir / PRIMARY_LOCK_FILENAME
    if lock_file.is_file():
        try:
            parsed = json.loads(lock_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                lock_info = parsed
        except (OSError, json.JSONDecodeError):
            lock_info = {"owner": "unknown"}

    linked_count = 0
    wt_dir = common_dir / "worktrees"
    if wt_dir.is_dir():
        for entry in wt_dir.iterdir():
            gitdir_file = entry / "gitdir"
            if not gitdir_file.is_file():
                continue
            try:
                raw_target = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not raw_target:
                continue
            target = Path(raw_target)
            if not target.is_absolute():
                target = (entry / target).resolve()
            wt_root = target.parent.resolve()
            if wt_root != primary_root and wt_root.is_dir():
                linked_count += 1

    return lock_info, linked_count


def list_active_streams(repo_root: Path) -> list[str]:
    """Возвращает имена активных потоков в memory-bank/streams/*.md."""
    streams_dir = repo_root / "memory-bank" / "streams"
    if not streams_dir.is_dir():
        return []
    return sorted(p.stem for p in streams_dir.glob("*.md") if p.name != "_TEMPLATE.md")


def summarize_openspec_changes(repo_root: Path) -> list[str]:
    """Считает прогресс активных OpenSpec changes напрямую по tasks.md за < 5 мс."""
    changes_dir = repo_root / "openspec" / "changes"
    if not changes_dir.is_dir():
        return []
    summaries: list[str] = []
    for entry in sorted(changes_dir.iterdir()):
        if not entry.is_dir() or entry.name == "archive" or entry.name.startswith("."):
            continue
        tasks_md = entry / "tasks.md"
        if not tasks_md.is_file():
            summaries.append(f"{entry.name} (no tasks)")
            continue
        text = tasks_md.read_text(encoding="utf-8", errors="replace")
        done = len(CHECKBOX_DONE_RE.findall(text))
        todo = len(CHECKBOX_TODO_RE.findall(text))
        total = done + todo
        summaries.append(f"{entry.name} ({done}/{total})")
    return summaries


def build_brief_text(repo_root: Path) -> str:
    """Формирует компактный текст сводки (гарантированно <= 350 токенов)."""
    branch, is_worktree = detect_git_state(repo_root)
    wt_label = "linked-worktree" if is_worktree else "primary-tree"
    lines: list[str] = [
        f"[berry AI harness] branch={branch} ({wt_label})",
    ]

    if is_worktree:
        ports = read_safe_worktree_ports(repo_root)
        if ports:
            parts: list[str] = []
            if "BERRY_API_PORT" in ports:
                parts.append(f"api={ports['BERRY_API_PORT']}")
            if "BERRY_FRONTEND_PORT" in ports:
                parts.append(f"ui={ports['BERRY_FRONTEND_PORT']}")
            if "BERRY_POSTGRES_PORT" in ports:
                parts.append(f"pg={ports['BERRY_POSTGRES_PORT']}")
            if "COMPOSE_PROJECT_NAME" in ports:
                parts.append(f"compose={ports['COMPOSE_PROJECT_NAME']}")
            if parts:
                lines.append("Ports: " + " ".join(parts))
    else:
        lock_info, linked_count = inspect_primary_isolation_status(repo_root)
        if lock_info is not None:
            owner = str(lock_info.get("owner") or "unknown")[:32]
            reason = str(lock_info.get("reason") or "").strip()[:64]
            suffix = f" ({reason})" if reason else ""
            lines.append(f"[!] Primary-tree lock: owner={owner}{suffix}; правки корня ограничены.")
        elif linked_count > 0:
            lines.append(
                f"[!] Активны worktree ({linked_count}): "
                "для параллельной задачи работайте в `.worktrees/<slug>`."
            )

    if branch in ("trunk", "main", "master"):
        lines.append(
            "[!] Активна защищённая ветка trunk: перед правкой кода создайте feature-ветку "
            "или запустите `make worktree-new TASK=<slug>`."
        )

    streams = list_active_streams(repo_root)
    if streams:
        lines.append("Streams: " + ", ".join(f"memory-bank/streams/{s}.md" for s in streams[:5]))

    changes = summarize_openspec_changes(repo_root)
    if changes:
        shown = ", ".join(changes[:6])
        suffix = f" (+{len(changes) - 6})" if len(changes) > 6 else ""
        lines.append(f"OpenSpec: {shown}{suffix}")

    exceeded = [u for u in measure_budgets(repo_root) if u.exceeded]
    if exceeded:
        alerts = ", ".join(
            f"{u.budget.rel_path} "
            f"({u.lines}/{u.budget.max_lines}L, {u.size_bytes}/{u.budget.max_bytes}B)"
            for u in exceeded[:3]
        )
        lines.append(f"[!] Превышен бюджет контекста: {alerts}. Запустите `make ai-status`.")

    lines.append(
        "Навигация: memory-bank/activeContext.md -> релевантный stream/spec -> make check-ai."
    )

    text = "\n".join(lines)
    if len(text) > MAX_BRIEF_CHARS:
        text = text[: MAX_BRIEF_CHARS - 3].rstrip() + "..."
    return text


def resolve_repo_root(explicit_root: Path | None, payload: dict[str, Any]) -> Path:
    """Определяет корень репозитория (подъёмом к `.git`, с fallback на AGENTS.md в тестах)."""
    if explicit_root is not None:
        resolved = explicit_root.resolve()
        return _find_git_root(resolved) or resolved
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list) and workspace_paths:
        first = workspace_paths[0]
        if isinstance(first, str) and first.strip():
            candidate = Path(first).resolve()
            git_root = _find_git_root(candidate)
            if git_root is not None:
                return git_root
            if (candidate / "AGENTS.md").exists():
                return candidate
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidate = Path(cwd).resolve()
        git_root = _find_git_root(candidate)
        if git_root is not None:
            return git_root
        if (candidate / "AGENTS.md").exists():
            return candidate
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None, *, stdin_text: str | None = None) -> int:
    """Точка входа SessionStart-хука и CLI просмотра стартового брифа."""
    parser = argparse.ArgumentParser(description="SessionStart-инжектор краткой сводки berry.")
    parser.add_argument(
        "--hook-agy",
        action="store_true",
        help="Вывести строго валидный protojson SessionStart для Antigravity.",
    )
    parser.add_argument(
        "--hook-minimax",
        action="store_true",
        help="Режим совместимости хука MiniMax Code.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Путь к корню репозитория.",
    )
    args = parser.parse_args(argv)

    raw = (
        stdin_text
        if stdin_text is not None
        else (
            sys.stdin.read()
            if (args.hook_agy or args.hook_minimax) and not sys.stdin.isatty()
            else ""
        )
    )
    payload: dict[str, Any] = {}
    if raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

    try:
        repo_root = resolve_repo_root(args.repo_root, payload)
        brief = build_brief_text(repo_root)
    except Exception:
        if args.hook_agy:
            print("{}")
        return 0

    if args.hook_agy:
        out = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": brief,
                    }
                }
            ]
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.hook_minimax:
        return 0

    print(brief)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
