#!/usr/bin/env python3
"""Проверка согласованности документации (`docs/*.md`, `memory-bank/*.md`, `AGENTS.md`)
с Rust-источниками истины (`berry-core`, `berry-identity`, `berry-events`).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs"
MEMORY_BANK_DIR = REPO_ROOT / "memory-bank"

CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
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


def _extract_rust_settings_env_vars() -> set[str]:
    cfg = REPO_ROOT / "backend" / "crates" / "berry-core" / "src" / "config.rs"
    if not cfg.is_file():
        return set()
    text = cfg.read_text(encoding="utf-8")
    return set(re.findall(r'"(BERRY_[A-Z0-9_]+)"', text))


def _extract_rust_actions() -> list[str]:
    pol = REPO_ROOT / "backend" / "crates" / "berry-identity" / "src" / "policy.rs"
    if not pol.is_file():
        return []
    text = pol.read_text(encoding="utf-8")
    m = re.search(r"pub const fn as_str\(self\)\s*->\s*&'static str\s*\{(.*?)\n\s*\}", text, re.DOTALL)
    if not m:
        return []
    return re.findall(r'=>\s*"([a-z0-9_]+\.[a-z0-9_]+)"', m.group(1))


def _extract_rust_event_types() -> list[tuple[str, str]]:
    reg = REPO_ROOT / "backend" / "crates" / "berry-events" / "src" / "registry.rs"
    if not reg.is_file():
        return []
    text = reg.read_text(encoding="utf-8")
    text = text.split("#[cfg(test)]", 1)[0]
    return re.findall(
        r'EventDefinition::new\(\s*"([a-z0-9_]+\.[a-z0-9_]+)"[^)]*RetentionClass::(Default|Audit|Metrics)',
        text,
    )


def check_required_files() -> list[str]:
    errors: list[str] = []
    for rel in REQUIRED_DOCS:
        if not (REPO_ROOT / rel).is_file():
            errors.append(f"отсутствует документ: {rel}")
    for name in MEMORY_FILES:
        if not (MEMORY_BANK_DIR / name).is_file():
            errors.append(f"отсутствует файл памяти: memory-bank/{name}")
    return errors


def check_access_doc() -> list[str]:
    doc = DOCS_DIR / "ACCESS.md"
    if not doc.is_file():
        return ["docs/ACCESS.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for action in sorted(set(_extract_rust_actions())):
        if action not in text:
            errors.append(f"docs/ACCESS.md не упоминает право {action}")
    for ev_type, ret in _extract_rust_event_types():
        if ret == "Audit" and ev_type.startswith(("identity.", "access.")) and ev_type not in text:
            errors.append(f"docs/ACCESS.md не упоминает событие аудита {ev_type}")
    return errors


def check_event_log_doc() -> list[str]:
    doc = DOCS_DIR / "EVENT_LOG.md"
    if not doc.is_file():
        return ["docs/EVENT_LOG.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for ev_type, _ in sorted(set(_extract_rust_event_types())):
        if ev_type not in text:
            errors.append(f"docs/EVENT_LOG.md не упоминает тип события {ev_type}")
    return errors


def check_development_doc() -> list[str]:
    doc = DOCS_DIR / "DEVELOPMENT.md"
    if not doc.is_file():
        return ["docs/DEVELOPMENT.md не найден"]
    text = doc.read_text(encoding="utf-8")
    documented = set(SETTING_RE.findall(text))
    errors: list[str] = []
    for env_name in sorted(_extract_rust_settings_env_vars()):
        if env_name not in documented:
            errors.append(f"docs/DEVELOPMENT.md не описывает настройку {env_name}")
    return errors


def check_release_doc() -> list[str]:
    doc = DOCS_DIR / "RELEASE.md"
    if not doc.is_file():
        return ["docs/RELEASE.md не найден"]
    text = doc.read_text(encoding="utf-8")
    errors: list[str] = []
    for rel_path in sorted(set(re.findall(r"`(frontend/e2e/[\w/.-]+\.spec\.ts)`", text))):
        if not (REPO_ROOT / rel_path).is_file():
            errors.append(f"docs/RELEASE.md ссылается на несуществующий e2e-файл: {rel_path}")
    return errors


def check_memory_bank() -> list[str]:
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
    "release": check_release_doc,
    "memory_bank": check_memory_bank,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка актуальности документации berry (Rust)")
    parser.add_argument("--only", help=f"Список проверок через запятую ({', '.join(CHECKS)})")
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
