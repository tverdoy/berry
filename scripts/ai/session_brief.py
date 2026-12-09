#!/usr/bin/env python3
"""SessionStart-инжектор компактной живой сводки состояния репозитория berry.

Формирует краткий системный бриф (<= 350 токенов):
- текущая ветка и режим git worktree (с предупреждением, если активна ветка trunk);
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
    """Определяет корень репозитория из аргумента, payload хука или расположения скрипта."""
    if explicit_root is not None:
        return explicit_root.resolve()
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list) and workspace_paths:
        first = workspace_paths[0]
        if isinstance(first, str) and first.strip():
            candidate = Path(first).resolve()
            if (candidate / "AGENTS.md").exists() or (candidate / ".git").exists():
                return candidate
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidate = Path(cwd).resolve()
        if (candidate / "AGENTS.md").exists() or (candidate / ".git").exists():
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
