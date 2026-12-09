#!/usr/bin/env python3
"""Валидатор целостности ИИ-контура разработки репозитория berry.

Проверяет без запуска БД:
1. Жёсткие контекстные бюджеты файлов `AGENTS.md` и `memory-bank/**`, отсутствие `progress.md`
   и лимит строк всех `.agents/skills/office-*/SKILL.md`.
2. Отсутствие захардкоженных путей локальной машины (`/Users/...`, `/home/...`) и устаревших
   указаний ветки `main` вместо `trunk` в инструкциях агентов.
3. Целостность markdown-ссылок и путей репозитория в `AGENTS.md`, `.agents/**` и `memory-bank/`.
4. Полноту штата из 7 субагентов (со строгим read-only у `office-reviewer` и `office-security`)
   и 10 профильных скилов `office-*` с валидным YAML frontmatter.
5. Валидность `hooks.json`, флаг `--project-only` и синхронность проектных харнесов.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

AI_DIR = Path(__file__).resolve().parent
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))

from ai_budgets import SKILL_MAX_LINES, measure_budgets  # noqa: E402

REQUIRED_AGENTS = (
    "office-architect",
    "office-backend",
    "office-frontend",
    "office-qa",
    "office-security",
    "office-reviewer",
    "office-doc-gardener",
)
READONLY_AGENTS = frozenset({"office-reviewer", "office-security"})

REQUIRED_OFFICE_SKILLS = (
    "office-architecture",
    "office-backend",
    "office-event-log",
    "office-frontend",
    "office-identity-access",
    "office-sandbox-tools",
    "office-agent-workflow",
    "office-db-migrations",
    "office-verification",
    "office-memory-hygiene",
)

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")

HOME_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9_.-]+/|/home/[A-Za-z0-9_.-]+/|C:\\Users\\[A-Za-z0-9_.-]+)"
)
WRONG_MAIN_BRANCH_RE = re.compile(
    r"(?:\bbranch\s+off\s+`?main`?\b|\bpush\s+to\s+`?main`?\b|\borigin/main\b)",
    re.IGNORECASE,
)

REPO_PATH_PREFIXES = (
    "backend/",
    "frontend/",
    "openspec/",
    "memory-bank/",
    "docs/",
    "deploy/",
    "scripts/",
    ".agents/",
    ".minimax/",
    ".github/",
)
REPO_ROOT_FILES = frozenset({"AGENTS.md", "Makefile", "README.md", ".gitignore", ".editorconfig"})
TEMPLATE_CHARS = ("*", "<", ">", "{", "}", "...", "$", "NNNN", "XXXX")


def _strip_fences(text: str) -> str:
    return FENCE_RE.sub("", text)


def check_budgets_and_retired_files(repo_root: Path) -> list[str]:
    """Проверяет бюджеты файлов контекста и отсутствие упразднённого progress.md."""
    errors: list[str] = []
    retired_progress = repo_root / "memory-bank" / "progress.md"
    if retired_progress.exists():
        errors.append("memory-bank/progress.md упразднён (D1): перенесите историю в docs/history/.")

    for usage in measure_budgets(repo_root):
        if not usage.exists:
            errors.append(f"отсутствует обязательный контекстный файл: {usage.budget.rel_path}")
            continue
        if usage.over_lines:
            errors.append(
                f"превышен лимит строк {usage.budget.rel_path}: "
                f"{usage.lines} > {usage.budget.max_lines}. {usage.budget.remediation}"
            )
        if usage.over_bytes:
            errors.append(
                f"превышен лимит байтов {usage.budget.rel_path}: "
                f"{usage.size_bytes} > {usage.budget.max_bytes}. {usage.budget.remediation}"
            )
    return errors


def _collect_instruction_files(repo_root: Path) -> list[Path]:
    """Собирает все файлы правил, памяти, проектных скилов и субагентов."""
    files: list[Path] = []
    for rel in ("AGENTS.md", "backend/AGENTS.md", "frontend/AGENTS.md", "openspec/AGENTS.md"):
        candidate = repo_root / rel
        if candidate.is_file():
            files.append(candidate)

    agents_dir = repo_root / ".agents" / "agents"
    if agents_dir.is_dir():
        files.extend(sorted(agents_dir.glob("*.md")))

    skills_dir = repo_root / ".agents" / "skills"
    if skills_dir.is_dir():
        for skill_dir in sorted(skills_dir.glob("office-*")):
            if skill_dir.is_dir():
                files.extend(sorted(skill_dir.rglob("*.md")))

    mb_dir = repo_root / "memory-bank"
    if mb_dir.is_dir():
        for md in sorted(mb_dir.rglob("*.md")):
            if md.name != "_TEMPLATE.md":
                files.append(md)
    return files


def check_patterns_and_links(repo_root: Path) -> list[str]:
    """Проверяет отсутствие локальных путей, ветки main и битых ссылок в инструкциях."""
    errors: list[str] = []
    for md_file in _collect_instruction_files(repo_root):
        rel_file = md_file.relative_to(repo_root).as_posix()
        raw_text = md_file.read_text(encoding="utf-8", errors="replace")

        for match in HOME_PATH_RE.finditer(raw_text):
            errors.append(
                f"{rel_file}: обнаружен захардкоженный домашний путь '{match.group(0)}' "
                "(используйте относительные пути репозитория)."
            )

        if rel_file.startswith(".agents/") or rel_file.endswith("AGENTS.md"):
            for match in WRONG_MAIN_BRANCH_RE.finditer(raw_text):
                errors.append(
                    f"{rel_file}: упоминается ветка main ('{match.group(0)}') "
                    "вместо защищённой ветки trunk."
                )

        clean_text = _strip_fences(raw_text)

        # 1. Markdown-ссылки [label](target)
        for link_match in MD_LINK_RE.finditer(clean_text):
            target = link_match.group(1).strip()
            if not target or target.startswith(
                ("#", "http://", "https://", "mailto:", "conversation://")
            ):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part or any(tok in path_part for tok in TEMPLATE_CHARS):
                continue
            if path_part.startswith("file://"):
                errors.append(
                    f"{rel_file}: используйте относительную ссылку репозитория вместо '{target}'."
                )
                continue
            resolved = (
                (repo_root / path_part.lstrip("/"))
                if path_part.startswith("/")
                else (md_file.parent / path_part)
            )
            if not resolved.exists():
                errors.append(f"{rel_file}: битая ссылка на несуществующий путь '{target}'.")

        # 2. Backtick-пути репозитория
        for span_match in CODE_SPAN_RE.finditer(clean_text):
            span = span_match.group(1).strip()
            if not span or " " in span or any(tok in span for tok in TEMPLATE_CHARS):
                continue
            candidate_rel = span.split("::", 1)[0].split(":", 1)[0].rstrip(".,;)")
            if candidate_rel in REPO_ROOT_FILES or candidate_rel.startswith(REPO_PATH_PREFIXES):
                if not (repo_root / candidate_rel).exists():
                    errors.append(f"{rel_file}: несуществующий путь репозитория `{candidate_rel}`.")

    return errors


def _parse_simple_frontmatter(text: str) -> dict[str, object] | None:
    """Лёгкий разбор YAML frontmatter (name, description, subagent, tools) на stdlib."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None
    raw = match.group(1)
    result: dict[str, object] = {}
    tools: list[str] = []
    in_tools = False
    in_multiline_desc = False
    desc_parts: list[str] = []

    for line in raw.splitlines():
        if in_multiline_desc:
            if line.startswith("  "):
                desc_parts.append(line.strip())
                continue
            result["description"] = " ".join(desc_parts).strip()
            in_multiline_desc = False

        if in_tools:
            stripped = line.strip()
            if stripped.startswith("- "):
                tools.append(stripped[2:].strip())
                continue
            if stripped:
                in_tools = False

        if line.startswith("name:"):
            result["name"] = line.split(":", 1)[1].strip().strip("'\"")
        elif line.startswith("description:"):
            val = line.split(":", 1)[1].strip()
            if val in (">", ">-", "|", "|-"):
                in_multiline_desc = True
                desc_parts = []
            else:
                result["description"] = val.strip("'\"")
        elif line.startswith("subagent:"):
            result["subagent"] = line.split(":", 1)[1].strip().lower() == "true"
        elif line.startswith("tools:"):
            in_tools = True

    if in_multiline_desc:
        result["description"] = " ".join(desc_parts).strip()
    if tools:
        result["tools"] = tools
    return result


def check_agents_and_skills(repo_root: Path) -> list[str]:
    """Проверяет штат из 7 субагентов и 10 модульных скилов office-*."""
    errors: list[str] = []
    agents_dir = repo_root / ".agents" / "agents"
    for agent_name in REQUIRED_AGENTS:
        agent_path = agents_dir / f"{agent_name}.md"
        if not agent_path.is_file():
            errors.append(f"отсутствует проектный субагент .agents/agents/{agent_name}.md")
            continue
        fm = _parse_simple_frontmatter(agent_path.read_text(encoding="utf-8", errors="replace"))
        if fm is None:
            errors.append(f".agents/agents/{agent_name}.md: отсутствует YAML frontmatter")
            continue
        if fm.get("name") != agent_name:
            errors.append(
                f".agents/agents/{agent_name}.md: name='{fm.get('name')}' != '{agent_name}'"
            )
        if not fm.get("description"):
            errors.append(f".agents/agents/{agent_name}.md: пустое поле description")
        tools = fm.get("tools")
        if not isinstance(tools, list) or not tools:
            errors.append(f".agents/agents/{agent_name}.md: не задан список tools")
        elif agent_name in READONLY_AGENTS:
            forbidden = {"write_file", "edit_file"} & set(tools)
            if forbidden:
                errors.append(
                    f".agents/agents/{agent_name}.md: read-only роль не может иметь "
                    f"тулзы {sorted(forbidden)}"
                )

    skills_dir = repo_root / ".agents" / "skills"
    for skill_name in REQUIRED_OFFICE_SKILLS:
        skill_md = skills_dir / skill_name / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"отсутствует проектный скил .agents/skills/{skill_name}/SKILL.md")
            continue
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        line_count = len(text.splitlines())
        if line_count > SKILL_MAX_LINES:
            errors.append(
                f".agents/skills/{skill_name}/SKILL.md превышает лимит {SKILL_MAX_LINES} строк "
                f"({line_count}): вынесите таблицы в references/."
            )
        fm = _parse_simple_frontmatter(text)
        if fm is None:
            errors.append(f".agents/skills/{skill_name}/SKILL.md: отсутствует YAML frontmatter")
            continue
        if fm.get("name") != skill_name:
            errors.append(
                f".agents/skills/{skill_name}/SKILL.md: name='{fm.get('name')}' != '{skill_name}'"
            )
        if not fm.get("description"):
            errors.append(f".agents/skills/{skill_name}/SKILL.md: пустое поле description")

    return errors


def check_hooks_and_sync(repo_root: Path, *, check_sync: bool = True) -> list[str]:
    """Проверяет конфигурации хуков обоих харнесов и их синхронность."""
    errors: list[str] = []
    for rel_hook in (".agents/hooks.json", ".minimax/hooks.json"):
        hook_path = repo_root / rel_hook
        if not hook_path.is_file():
            errors.append(f"отсутствует конфигурация хуков {rel_hook}")
            continue
        raw = hook_path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"{rel_hook}: невалидный JSON ({exc})")
            continue
        if not isinstance(parsed, dict):
            errors.append(f"{rel_hook}: корневой элемент должен быть JSON-объектом")
            continue
        if "guard_command.py" not in raw:
            errors.append(f"{rel_hook}: не подключён PreToolUse-гард guard_command.py")
        if "session_brief.py" not in raw:
            errors.append(f"{rel_hook}: не подключён SessionStart-бриф session_brief.py")
        if "sync_harnesses.py" in raw and "--project-only" not in raw:
            errors.append(f"{rel_hook}: вызов sync_harnesses.py обязан содержать --project-only")

    sync_script = repo_root / "scripts" / "sync_harnesses.py"
    if check_sync and sync_script.is_file():
        spec = importlib.util.spec_from_file_location("sync_harnesses_check", sync_script)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            drift = module.run_sync(repo_root, project_only=True, check_only=True)
            for item in drift:
                errors.append(f"рассинхронизация харнесов: {item}")

    return errors


def run_all_checks(repo_root: Path, *, check_sync: bool = True) -> dict[str, list[str]]:
    """Запускает все группы проверок ИИ-харнеса и возвращает ошибки по секциям."""
    return {
        "budgets": check_budgets_and_retired_files(repo_root),
        "links_and_patterns": check_patterns_and_links(repo_root),
        "agents_and_skills": check_agents_and_skills(repo_root),
        "hooks_and_sync": check_hooks_and_sync(repo_root, check_sync=check_sync),
    }


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI валидатора ИИ-контура."""
    parser = argparse.ArgumentParser(description="Проверка целостности ИИ-контура berry.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Путь к корню репозитория.")
    parser.add_argument(
        "--skip-sync-check",
        action="store_true",
        help="Пропустить сверку с ~/.minimax/agents (для изолированных unit-тестов).",
    )
    args = parser.parse_args(argv)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    results = run_all_checks(repo_root, check_sync=not args.skip_sync_check)
    total_errors = 0
    for section, errs in results.items():
        status = "OK" if not errs else f"FAIL ({len(errs)})"
        print(f"[{status}] harness:{section}")
        for err in errs:
            print(f"  - {err}")
        total_errors += len(errs)

    if total_errors:
        print(f"Всего нарушений ИИ-контура: {total_errors}")
        return 1
    print("ИИ-контур репозитория проверен успешно.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
