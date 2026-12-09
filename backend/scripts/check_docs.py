"""Проверка согласованности документации (`docs/*.md`, `memory-bank/*.md`, `AGENTS.md`).

Заменяет хрупкие текстовые тесты документации в `tests/unit/`, отделяя проверку
актуальности markdown-документации от быстрых unit-тестов кода.

Запуск (из backend/):
    uv run python scripts/check_docs.py
    uv run python scripts/check_docs.py --only access,event_log
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path

from app.agent.events import DEFINITIONS as AGENT_DEFINITIONS
from app.coo.events import DEFINITIONS as COO_DEFINITIONS
from app.core.config import Settings
from app.identity.events import DEFINITIONS as IDENTITY_DEFINITIONS
from app.identity.policy import Action
from app.office.events import DEFINITIONS as OFFICE_DEFINITIONS
from app.tools.events import DEFINITIONS as TOOLS_DEFINITIONS
from app.workflow.events import DEFINITIONS as WORKFLOW_DEFINITIONS

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
DOCS_DIR = REPO_ROOT / "docs"
MEMORY_BANK_DIR = REPO_ROOT / "memory-bank"

CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
SETTING_RE = re.compile(r"\b(BERRY_[A-Z0-9_]+)\b")

REQUIRED_DOCS = (
    "docs/ARCHITECTURE.md",
    "docs/ROADMAP.md",
    "docs/DEVELOPMENT.md",
    "docs/OPERATIONS.md",
    "docs/ACCESS.md",
    "docs/EVENT_LOG.md",
    "docs/SECURITY.md",
    "docs/INSTALL.md",
    "docs/RELEASE.md",
    "docs/COO.md",
    "AGENTS.md",
)

MEMORY_FILES = (
    "activeContext.md",
    "lessons.md",
    "projectbrief.md",
    "productContext.md",
    "systemPatterns.md",
    "techContext.md",
)


def _strip_fences(text: str) -> str:
    return CODE_FENCE_RE.sub("", text)


def check_required_files() -> list[str]:
    """Проверяет наличие базовых файлов документации и рабочей памяти."""

    errors: list[str] = []
    for rel in REQUIRED_DOCS:
        if not (REPO_ROOT / rel).is_file():
            errors.append(f"отсутствует документ: {rel}")
    for name in MEMORY_FILES:
        if not (MEMORY_BANK_DIR / name).is_file():
            errors.append(f"отсутствует файл памяти: memory-bank/{name}")
    return errors


def check_access_doc() -> list[str]:
    """Проверяет, что docs/ACCESS.md упоминает все действия матрицы RBAC и события аудита."""

    doc = DOCS_DIR / "ACCESS.md"
    if not doc.is_file():
        return ["docs/ACCESS.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for action in Action:
        if action.value not in text:
            errors.append(f"docs/ACCESS.md не упоминает право {action.value}")
    for definition in IDENTITY_DEFINITIONS:
        if definition.retention_class == "audit" and definition.type not in text:
            errors.append(f"docs/ACCESS.md не упоминает событие аудита {definition.type}")
    return errors


def check_event_log_doc() -> list[str]:
    """Проверяет, что docs/EVENT_LOG.md перечисляет зарегистрированные типы событий."""

    doc = DOCS_DIR / "EVENT_LOG.md"
    if not doc.is_file():
        return ["docs/EVENT_LOG.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    all_defs = (
        *IDENTITY_DEFINITIONS,
        *AGENT_DEFINITIONS,
        *TOOLS_DEFINITIONS,
        *OFFICE_DEFINITIONS,
        *WORKFLOW_DEFINITIONS,
        *COO_DEFINITIONS,
    )
    for definition in all_defs:
        if definition.type not in text:
            errors.append(f"docs/EVENT_LOG.md не упоминает тип события {definition.type}")
    return errors


def check_development_doc() -> list[str]:
    """Проверяет, что BERRY_* настройки в Settings упомянуты в docs/DEVELOPMENT.md."""

    doc = DOCS_DIR / "DEVELOPMENT.md"
    if not doc.is_file():
        return ["docs/DEVELOPMENT.md не найден"]
    text = doc.read_text(encoding="utf-8")
    documented = set(SETTING_RE.findall(text))
    errors: list[str] = []
    for field_name in sorted(Settings.model_fields):
        env_name = f"BERRY_{field_name.upper()}"
        if env_name not in documented:
            errors.append(f"docs/DEVELOPMENT.md не описывает настройку {env_name}")
    return errors


def check_security_doc() -> list[str]:
    """Проверяет ссылки на файлы тестов в docs/SECURITY.md."""

    doc = DOCS_DIR / "SECURITY.md"
    if not doc.is_file():
        return ["docs/SECURITY.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for rel_path in sorted(set(re.findall(r"`(tests/[\w/]+\.py)(?:::\w+)?`", text))):
        if not (BACKEND_DIR / rel_path).is_file():
            errors.append(f"docs/SECURITY.md ссылается на несуществующий тест: {rel_path}")
    return errors


def check_release_doc() -> list[str]:
    """Проверяет ссылки на проверки и задания CI в docs/RELEASE.md."""

    doc = DOCS_DIR / "RELEASE.md"
    if not doc.is_file():
        return ["docs/RELEASE.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for rel_path in sorted(set(re.findall(r"`(tests/[\w/]+\.py)(?:::\w+)?`", text))):
        if not (BACKEND_DIR / rel_path).is_file():
            errors.append(f"docs/RELEASE.md ссылается на несуществующий тест: {rel_path}")
    for rel_path in sorted(set(re.findall(r"`(frontend/e2e/[\w/.-]+\.spec\.ts)`", text))):
        if not (REPO_ROOT / rel_path).is_file():
            errors.append(f"docs/RELEASE.md ссылается на несуществующий e2e-файл: {rel_path}")
    return errors


def check_memory_bank() -> list[str]:
    """Проверяет наличие и непустоту файлов рабочей памяти."""

    errors: list[str] = []
    for name in MEMORY_FILES:
        path = MEMORY_BANK_DIR / name
        if not path.is_file():
            errors.append(f"отсутствует memory-bank/{name}")
            continue
        if not _strip_fences(path.read_text(encoding="utf-8")).strip():
            errors.append(f"пустой файл memory-bank/{name}")
    return errors


CHECKS: dict[str, Callable[[], list[str]]] = {
    "files": check_required_files,
    "access": check_access_doc,
    "event_log": check_event_log_doc,
    "development": check_development_doc,
    "security": check_security_doc,
    "release": check_release_doc,
    "memory_bank": check_memory_bank,
}


def main(argv: list[str] | None = None) -> int:
    """Точка входа проверки документации."""

    parser = argparse.ArgumentParser(description="Проверка актуальности документации berry")
    parser.add_argument(
        "--only",
        help=f"Список проверок через запятую ({', '.join(CHECKS)})",
    )
    args = parser.parse_args(argv)
    selected = (
        [item.strip() for item in args.only.split(",") if item.strip()]
        if args.only
        else list(CHECKS)
    )
    unknown = [name for name in selected if name not in CHECKS]
    if unknown:
        print(f"Неизвестные проверки: {', '.join(unknown)}", file=sys.stderr)
        return 2

    all_errors: list[str] = []
    for name in selected:
        errors = CHECKS[name]()
        status = "OK" if not errors else f"FAIL ({len(errors)})"
        print(f"[{status}] {name}")
        for error in errors:
            print(f"  - {error}")
        all_errors.extend(errors)

    if all_errors:
        print(f"Всего расхождений документации: {len(all_errors)}")
        return 1
    print("Документация проверена успешно.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
