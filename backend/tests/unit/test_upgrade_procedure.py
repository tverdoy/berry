"""Процедура обновления в docs/OPERATIONS.md совпадает с шагами CI-задания.

Шаги CI-задания проверки апгрейда несут ключи в имени, те же ключи перечислены в
процедуре обновления в документации. Расхождение ключей или порядка шагов ломает
тест: оператор повторяет в установке ровно то, что проверено в CI.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
OPERATIONS_DOC = ROOT / "docs" / "OPERATIONS.md"

SECTION_TITLE = "## Обновление установки и откат (Phase 8)"
CI_SUBSECTION = "Шаги CI-задания проверки апгрейда"
OPERATOR_SUBSECTION = "Порядок обновления оператора"

STEP_KEY_PATTERN = re.compile(r"^\[([a-z0-9-]+)\] ")
DOC_KEY_PATTERN = re.compile(r"^\|\s*`([a-z0-9-]+)`\s*\|")

# Шаги, которые оператор выполняет на установке (D13).
OPERATOR_STEPS = (
    "backup",
    "current-version",
    "stop-writes",
    "apply-migrations",
    "start-services",
    "readiness",
    "rollback",
)


def _ci_step_keys() -> list[str]:
    """Ключи шагов CI-задания проверки апгрейда в порядке следования."""

    data = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = data["jobs"]["upgrade-path"]["steps"]
    keys: list[str] = []
    for step in steps:
        name = step.get("name") or ""
        match = STEP_KEY_PATTERN.match(name)
        if match is not None:
            keys.append(match.group(1))
    return keys


def _doc_section() -> str:
    """Раздел документации о порядке обновления."""

    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    start = text.index(SECTION_TITLE)
    end = text.index("\n## ", start + len(SECTION_TITLE))
    return text[start:end]


def _subsections(section: str) -> dict[str, str]:
    """Подразделы раздела по заголовкам третьего уровня."""

    parts = re.split(r"^### ", section, flags=re.MULTILINE)
    result: dict[str, str] = {}
    for part in parts[1:]:
        title, _, body = part.partition("\n")
        result[title.strip()] = body
    return result


def _doc_keys(body: str) -> list[str]:
    """Ключи шагов из таблицы раздела."""

    keys: list[str] = []
    for line in body.splitlines():
        match = DOC_KEY_PATTERN.match(line)
        if match is not None:
            keys.append(match.group(1))
    return keys


def _row(body: str, key: str) -> str:
    """Строка таблицы по ключу шага."""

    for line in body.splitlines():
        if DOC_KEY_PATTERN.match(line) and f"`{key}`" in line:
            return line
    raise AssertionError(f"Шаг {key} не описан в таблице")


def test_ci_steps_are_documented_in_the_same_order() -> None:
    section = _doc_section()
    subsections = _subsections(section)

    assert CI_SUBSECTION in subsections, "в документации нет шагов CI-задания"

    assert _doc_keys(subsections[CI_SUBSECTION]) == _ci_step_keys()


def test_operator_procedure_covers_all_steps() -> None:
    section = _doc_section()
    subsections = _subsections(section)

    assert OPERATOR_SUBSECTION in subsections, "в документации нет порядка обновления"

    keys = _doc_keys(subsections[OPERATOR_SUBSECTION])

    for step in OPERATOR_STEPS:
        assert step in keys, f"шаг {step} не описан в порядке обновления"


def test_apply_migrations_refers_to_the_ci_step() -> None:
    section = _doc_section()
    body = _subsections(section)[OPERATOR_SUBSECTION]

    row = _row(body, "apply-migrations")

    assert "upgrade-path" in row
    assert "alembic upgrade head" in row


def test_rollback_describes_restore_from_backup() -> None:
    section = _doc_section()
    body = _subsections(section)[OPERATOR_SUBSECTION]

    row = _row(body, "rollback")

    assert "бэкап" in row
    assert "сверк" in row
