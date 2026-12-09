#!/usr/bin/env python3
"""PreToolUse-гард безопасности команд и секретов для Antigravity и MiniMax Code.

Блокирует:
1. Прямой git push в защищённые ветки (`trunk`, `main`) и `--force` в общие ветки.
2. Чтение секретных `.env`-файлов в контекст LLM (разрешая `.env.example`/`.env.sample`).
3. Разрушительный `DROP DATABASE berry` на основной dev-базе (разрешая `berry_wt_*`,
   `berry_eval*`, `berry_test*`).
4. Переводит в подтверждение человека (`ask`) команды `git reset --hard` и `git clean -f*`.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROTECTED_BRANCHES = frozenset({"trunk", "main", "master"})
ALLOWED_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist")
FILE_READ_WRITE_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "write_file",
        "edit_file",
        "read",
        "write",
        "edit",
    }
)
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

SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\||\n)+")
DROP_DB_RE = re.compile(
    r"\bdrop\s+database\s+(?:if\s+exists\s+)?[\"`']?([a-zA-Z0-9_]+)[\"`']?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GuardDecision:
    """Решение PreToolUse-гарда."""

    decision: str  # "allow" | "deny" | "ask"
    reason: str = ""


def is_secret_env_path(raw_path: str) -> bool:
    """Проверяет, указывает ли путь на секретный .env файл (не .env.example)."""
    cleaned = raw_path.strip().strip("'\"")
    if not cleaned:
        return False
    name = Path(cleaned).name
    if not (name == ".env" or name.startswith(".env.")):
        return False
    return not any(name.endswith(suffix) for suffix in ALLOWED_ENV_SUFFIXES)


def _split_shell_segments(command_line: str) -> list[list[str]]:
    """Разбивает командную строку на сегменты и токены без падения на сложных кавычках."""
    segments: list[list[str]] = []
    for raw_seg in SEGMENT_SPLIT_RE.split(command_line):
        seg = raw_seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        if tokens:
            segments.append(tokens)
    return segments


def _strip_env_assignments(tokens: list[str]) -> list[str]:
    """Убирает ведущие присваивания VAR=val и обёртки env/command."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("env", "command", "sudo", "nohup"):
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        break
    return tokens[idx:]


def _check_git_segment(git_args: list[str]) -> GuardDecision | None:
    """Проверяет подкоманды git (push, reset, clean)."""
    # Пропускаем глобальные флаги git вроде -C <dir> или --no-pager.
    idx = 0
    while idx < len(git_args):
        arg = git_args[idx]
        if arg in ("-C", "-c", "--git-dir", "--work-tree"):
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        break
    if idx >= len(git_args):
        return None

    subcmd = git_args[idx]
    rest = git_args[idx + 1 :]

    if subcmd == "push":
        has_force = any(a in ("-f", "--force") or a.startswith("--force-with-lease") for a in rest)
        positional = [a for a in rest if not a.startswith("-")]
        # positional[0] — обычно remote (origin), positional[1:] — refspecs.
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


def evaluate_shell_command(command_line: str) -> GuardDecision:
    """Оценивает безопасность shell-команды."""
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

    ask_decision: GuardDecision | None = None

    for raw_tokens in _split_shell_segments(command_line):
        tokens = _strip_env_assignments(raw_tokens)
        if not tokens:
            continue
        cmd_name = Path(tokens[0]).name

        # Разрешаем штатный проектный менеджер worktree и make worktree-*.
        if cmd_name in ("python", "python3") and any("scripts/ai/worktree.py" in t for t in tokens):
            continue

        if cmd_name == "git":
            git_result = _check_git_segment(tokens[1:])
            if git_result is not None:
                if git_result.decision == "deny":
                    return git_result
                ask_decision = git_result

        # 2. Защита секретного .env от вывода в stdout в контекст модели.
        if cmd_name in SHELL_READ_VERBS:
            for arg in tokens[1:]:
                if arg.startswith("-"):
                    continue
                if is_secret_env_path(arg):
                    return GuardDecision(
                        decision="deny",
                        reason=(
                            f"Чтение секретного файла '{arg}' в контекст модели запрещено. "
                            "Используйте deploy/.env.example или backend/app/core/config.py."
                        ),
                    )

    if ask_decision is not None:
        return ask_decision
    return GuardDecision(decision="allow")


def evaluate_tool_call(tool_name: str, args: dict[str, Any]) -> GuardDecision:
    """Оценивает вызов инструмента агента по его имени и аргументам."""
    normalized_tool = tool_name.strip().lower()

    if normalized_tool in FILE_READ_WRITE_TOOLS:
        for key in ("Path", "path", "file_path", "TargetFile", "target_file"):
            val = args.get(key)
            if isinstance(val, str) and is_secret_env_path(val):
                return GuardDecision(
                    decision="deny",
                    reason=(
                        f"Прямой доступ агента к секретному файлу '{val}' запрещён в berry. "
                        "Сверьтесь с deploy/.env.example или backend/app/core/config.py."
                    ),
                )
        return GuardDecision(decision="allow")

    if normalized_tool in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, str) and cmd.strip():
            return evaluate_shell_command(cmd)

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

    tool_name, tool_args = extract_tool_from_payload(payload)
    verdict = evaluate_tool_call(tool_name, tool_args)

    if args.hook_minimax:
        if verdict.decision == "deny":
            print(verdict.reason, file=sys.stderr)
            return 2
        return 0

    # Antigravity protojson PreToolUse contract: строго допустимые ключи decision и reason.
    out: dict[str, Any] = {"decision": verdict.decision}
    if verdict.reason:
        out["reason"] = verdict.reason
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
