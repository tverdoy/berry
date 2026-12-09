#!/usr/bin/env python3
"""Двусторонняя синхронизация настроек харнесов MiniMax Code и Antigravity.

Синхронизирует:
1. Проектные скилы: симлинк `.minimax/skills -> ../.agents/skills`.
2. Глобальные скилы (только вне `--project-only` и вне хуков): симлинки
   `~/.minimax/skills` и `~/.gemini/config/skills` на общий каталог `~/.agents/skills`.
3. Проектных саб-агентов: двусторонний перенос `description` и тела промпта между
   `.agents/agents/<name>.md` (Antigravity) и `~/.minimax/agents/<name>/agent.md`
   (MiniMax Code) с сохранением специфичного frontmatter каждого харнеса.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

AGY_DEFAULT_TOOLS = [
    "read_file",
    "edit_file",
    "write_file",
    "run_command",
    "manage_task",
    "search_web",
]

AGY_READONLY_TOOLS = [
    "read_file",
    "run_command",
    "manage_task",
    "search_web",
]

READONLY_AGENT_NAMES = frozenset({"office-reviewer", "office-security"})

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
DESC_LINE_RE = re.compile(r"^(description:\s*)(.*)$", re.MULTILINE)
WORKSPACE_DIR_RE = re.compile(r"^\s*defaultWorkspaceDir:\s*(.+?)\s*$", re.MULTILINE)


def is_readonly_agent(name: str) -> bool:
    """Возвращает True, если проектный субагент обязан иметь только read-only инструменты."""
    return name in READONLY_AGENT_NAMES or "review" in name or "security" in name


def split_frontmatter(text: str) -> tuple[str, str]:
    """Разделяет YAML frontmatter и тело Markdown."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return "", text
    return match.group(1), text[match.end() :]


def extract_description(frontmatter: str) -> str | None:
    """Извлекает значение однострочного поля description из frontmatter."""
    match = DESC_LINE_RE.search(frontmatter)
    if not match:
        return None
    raw = match.group(2).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        return raw[1:-1]
    return raw


def format_yaml_string(value: str) -> str:
    """Форматирует строку в двойных кавычках для YAML."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def replace_description(frontmatter: str, description: str) -> str:
    """Заменяет или добавляет поле description во frontmatter."""
    line = f"description: {format_yaml_string(description)}"
    if DESC_LINE_RE.search(frontmatter):
        return DESC_LINE_RE.sub(lambda _: line, frontmatter, count=1)
    if frontmatter:
        return f"{frontmatter}\n{line}"
    return line


def render_markdown(frontmatter: str, body: str) -> str:
    """Собирает итоговый Markdown с frontmatter и нормализованным завершающим переводом строки."""
    clean_body = body.lstrip("\r\n").rstrip() + "\n"
    return f"---\n{frontmatter.strip()}\n---\n\n{clean_body}"


def normalized_body(body: str) -> str:
    """Нормализует тело документа для сравнения без учёта крайних пустых строк."""
    return body.strip().replace("\r\n", "\n")


def display_name_from_slug(slug: str) -> str:
    """Формирует человекочитаемое имя агента из kebab-case."""
    return " ".join(part.capitalize() for part in slug.split("-") if part)


def default_agy_frontmatter(name: str, description: str) -> str:
    """Создаёт frontmatter агента для Antigravity."""
    tools = AGY_READONLY_TOOLS if is_readonly_agent(name) else AGY_DEFAULT_TOOLS
    tools_yaml = "\n".join(f"  - {tool}" for tool in tools)
    return (
        f"name: {name}\n"
        f"description: {format_yaml_string(description)}\n"
        f"subagent: true\n"
        f"mainAgent: false\n"
        f"tools:\n"
        f"{tools_yaml}"
    )


def default_minimax_frontmatter(name: str, description: str, repo_root: Path) -> str:
    """Создаёт frontmatter агента для MiniMax Code."""
    return (
        f"name: {name}\n"
        f"description: {format_yaml_string(description)}\n"
        f"x-mavis:\n"
        f"  displayName: {display_name_from_slug(name)}\n"
        f"  defaultWorkspaceDir: {repo_root}"
    )


def ensure_skills_symlink(
    link_path: Path,
    canonical_dir: Path,
    link_target: str,
    *,
    check_only: bool,
    changes: list[str],
) -> None:
    """Гарантирует, что link_path является симлинком на canonical_dir."""
    if link_path.is_symlink():
        try:
            if link_path.resolve() == canonical_dir.resolve():
                return
        except OSError:
            pass
        changes.append(f"relink {link_path} -> {link_target}")
        if not check_only:
            link_path.unlink()
            link_path.symlink_to(link_target)
        return

    if link_path.exists():
        if not link_path.is_dir():
            return
        changes.append(f"migrate and symlink {link_path} -> {link_target}")
        if check_only:
            return
        canonical_dir.mkdir(parents=True, exist_ok=True)
        for entry in list(link_path.iterdir()):
            if entry.is_symlink():
                entry.unlink()
                continue
            dest = canonical_dir / entry.name
            if not dest.exists():
                shutil.move(str(entry), str(dest))
            elif entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        link_path.rmdir()
        link_path.symlink_to(link_target)
        return

    changes.append(f"symlink {link_path} -> {link_target}")
    if not check_only:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(link_target)


def belongs_to_repo(minimax_agent_md: Path, repo_root: Path) -> bool:
    """Проверяет, привязан ли агент MiniMax Code к текущему репозиторию."""
    try:
        text = minimax_agent_md.read_text(encoding="utf-8")
    except OSError:
        return False
    fm, _ = split_frontmatter(text)
    match = WORKSPACE_DIR_RE.search(fm)
    if not match:
        return False
    raw_dir = match.group(1).strip().strip('"').strip("'")
    try:
        return Path(raw_dir).expanduser().resolve() == repo_root.resolve()
    except OSError:
        return False


def sync_agents(repo_root: Path, home: Path, *, check_only: bool, changes: list[str]) -> None:
    """Двусторонне синхронизирует проектных агентов между Antigravity и MiniMax Code."""
    # Дочерние git worktree (где `.git` — файл-ссылка) не перезаписывают глобальный
    # каталог `~/.minimax/agents`, привязанный к основному дереву репозитория.
    if (repo_root / ".git").is_file():
        return

    minimax_agents_dir = home / ".minimax" / "agents"
    if not minimax_agents_dir.is_dir():
        return

    agy_agents_dir = repo_root / ".agents" / "agents"

    agent_names: set[str] = set()
    if agy_agents_dir.is_dir():
        for path in agy_agents_dir.glob("*.md"):
            agent_names.add(path.stem)

    for entry in minimax_agents_dir.iterdir():
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        agent_md = entry / "agent.md"
        if agent_md.is_file() and belongs_to_repo(agent_md, repo_root):
            agent_names.add(entry.name)

    for name in sorted(agent_names):
        agy_file = agy_agents_dir / f"{name}.md"
        mm_file = minimax_agents_dir / name / "agent.md"

        agy_exists = agy_file.is_file()
        mm_exists = mm_file.is_file()

        if agy_exists and not mm_exists:
            agy_text = agy_file.read_text(encoding="utf-8")
            agy_fm, agy_body = split_frontmatter(agy_text)
            desc = extract_description(agy_fm) or f"Project agent {name}"
            mm_fm = default_minimax_frontmatter(name, desc, repo_root)
            rendered = render_markdown(mm_fm, agy_body)
            changes.append(f"create {mm_file} from {agy_file}")
            if not check_only:
                mm_file.parent.mkdir(parents=True, exist_ok=True)
                mm_file.write_text(rendered, encoding="utf-8")
                os.chmod(mm_file, 0o600)
            continue

        if mm_exists and not agy_exists:
            mm_text = mm_file.read_text(encoding="utf-8")
            mm_fm, mm_body = split_frontmatter(mm_text)
            desc = extract_description(mm_fm) or f"Project agent {name}"
            agy_fm = default_agy_frontmatter(name, desc)
            rendered = render_markdown(agy_fm, mm_body)
            changes.append(f"create {agy_file} from {mm_file}")
            if not check_only:
                agy_file.parent.mkdir(parents=True, exist_ok=True)
                agy_file.write_text(rendered, encoding="utf-8")
            continue

        if not (agy_exists and mm_exists):
            continue

        agy_text = agy_file.read_text(encoding="utf-8")
        mm_text = mm_file.read_text(encoding="utf-8")
        agy_fm, agy_body = split_frontmatter(agy_text)
        mm_fm, mm_body = split_frontmatter(mm_text)

        agy_desc = extract_description(agy_fm) or ""
        mm_desc = extract_description(mm_fm) or ""

        if agy_desc == mm_desc and normalized_body(agy_body) == normalized_body(mm_body):
            continue

        agy_mtime = agy_file.stat().st_mtime
        mm_mtime = mm_file.stat().st_mtime

        if mm_mtime > agy_mtime:
            new_agy_fm = replace_description(agy_fm, mm_desc) if mm_desc else agy_fm
            rendered = render_markdown(new_agy_fm, mm_body)
            if rendered != agy_text:
                changes.append(f"sync {mm_file} -> {agy_file}")
                if not check_only:
                    agy_file.write_text(rendered, encoding="utf-8")
                    os.utime(agy_file, (mm_mtime, mm_mtime))
        else:
            new_mm_fm = replace_description(mm_fm, agy_desc) if agy_desc else mm_fm
            rendered = render_markdown(new_mm_fm, agy_body)
            if rendered != mm_text:
                changes.append(f"sync {agy_file} -> {mm_file}")
                if not check_only:
                    mm_file.write_text(rendered, encoding="utf-8")
                    os.utime(mm_file, (agy_mtime, agy_mtime))


def run_sync(
    repo_root: Path,
    *,
    project_only: bool,
    check_only: bool,
    home: Path | None = None,
) -> list[str]:
    """Выполняет полную проверку и синхронизацию."""
    changes: list[str] = []
    resolved_home = home if home is not None else Path.home()

    # 1. Проектные скилы: `.minimax/skills -> ../.agents/skills`
    # Симлинк `.minimax/skills` находится в `.gitignore` (ради переносимости Windows/CI),
    # поэтому в режиме `--check` на свежем клоне/worktree отсутствие симлинка не считается ошибкой.
    project_skills = repo_root / ".agents" / "skills"
    minimax_skills_link = repo_root / ".minimax" / "skills"
    has_minimax_home = (resolved_home / ".minimax").is_dir()
    should_manage_link = (
        (minimax_skills_link.is_symlink() or minimax_skills_link.exists())
        if check_only
        else (has_minimax_home or (repo_root / ".minimax").exists())
    )
    if project_skills.is_dir() and should_manage_link:
        ensure_skills_symlink(
            minimax_skills_link,
            project_skills,
            "../.agents/skills",
            check_only=check_only,
            changes=changes,
        )

    # 2. Глобальные скилы: единый источник `~/.agents/skills` (строго вне project_only/хуков)
    if not project_only:
        global_skills = resolved_home / ".agents" / "skills"
        if not check_only:
            global_skills.mkdir(parents=True, exist_ok=True)
        if (resolved_home / ".minimax").is_dir():
            ensure_skills_symlink(
                resolved_home / ".minimax" / "skills",
                global_skills,
                str(global_skills),
                check_only=check_only,
                changes=changes,
            )
        if (resolved_home / ".gemini" / "config").is_dir():
            ensure_skills_symlink(
                resolved_home / ".gemini" / "config" / "skills",
                global_skills,
                str(global_skills),
                check_only=check_only,
                changes=changes,
            )

    # 3. Проектные саб-агенты
    sync_agents(repo_root, resolved_home, check_only=check_only, changes=changes)
    return changes


def main(argv: list[str] | None = None, *, home: Path | None = None) -> int:
    """Точка входа CLI и проектных хуков синхронизации харнесов."""
    parser = argparse.ArgumentParser(
        description="Синхронизация скилов и проектных агентов между MiniMax Code и Antigravity."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Только проверить синхронизацию без изменений (код возврата 1 при расхождениях).",
    )
    parser.add_argument(
        "--project-only",
        action="store_true",
        help="Синхронизировать только проектные файлы, не трогая глобальные каталоги скилов.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Не выводить сообщения в stdout.",
    )
    parser.add_argument(
        "--hook-agy",
        action="store_true",
        help="Режим хука Antigravity (всегда --project-only): возвращает {} в stdout.",
    )
    parser.add_argument(
        "--hook-minimax",
        action="store_true",
        help="Режим хука MiniMax Code (всегда --project-only): завершается тихо.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Корень репозитория (по умолчанию определяется относительно скрипта).",
    )
    args = parser.parse_args(argv)

    is_hook = args.hook_agy or args.hook_minimax
    if is_hook and argv is None and not sys.stdin.isatty():
        sys.stdin.read()

    # Проектные хуки никогда не модифицируют глобальные симлинки скилов в $HOME.
    effective_project_only = bool(args.project_only or is_hook)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parent.parent
    )

    try:
        changes = run_sync(
            repo_root,
            project_only=effective_project_only,
            check_only=args.check,
            home=home,
        )
    except Exception as exc:
        if args.hook_agy:
            print("{}")
            return 0
        if args.hook_minimax:
            return 0
        print(f"sync_harnesses: error: {exc}", file=sys.stderr)
        return 1

    if args.hook_agy:
        print("{}")
        return 0
    if args.hook_minimax:
        return 0

    if not args.quiet:
        if changes:
            prefix = "out of sync" if args.check else "synced"
            for item in changes:
                print(f"[{prefix}] {item}")
        else:
            print("Harnesses are in sync.")

    return 1 if (args.check and changes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
