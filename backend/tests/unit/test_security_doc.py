"""Чеклист безопасности в docs/SECURITY.md закрыт и ссылается на существующие проверки."""

from __future__ import annotations

import re
from pathlib import Path

SECURITY_DOC = Path(__file__).resolve().parents[3] / "docs" / "SECURITY.md"
BACKEND_DIR = Path(__file__).resolve().parents[2]
REFERENCE_PATTERN = re.compile(r"`(tests/[\w/]+\.py)(?:::([\w]+))?`")
# Change Phase 5: движок workflow. Шапка документа перечисляет фазовые ревью.
PHASE_FIVE_CHANGE = "office-workflow-engine"
# Признаки пункта чеклиста о движке workflow: план, прогон, попытка, бюджет.
WORKFLOW_ITEM_WORDS = ("workflow", "план", "прогон", "попытк", "бюджет")
# Минимум пунктов о движке workflow в чеклисте.
WORKFLOW_ITEMS_MIN = 4


def _checklist_rows(text: str) -> list[str]:
    """Строки таблицы чеклиста: начинаются с номера и содержат ссылки на тесты."""

    return [
        line
        for line in text.splitlines()
        if line.startswith("| ") and "tests/" in line and line[2:3].isdigit()
    ]


def _item_text(row: str) -> str:
    """Текст пункта чеклиста: второй столбец таблицы."""

    columns = row.split("|")
    return columns[2].strip() if len(columns) > 2 else ""


def _header(text: str) -> str:
    """Шапка документа: текст до первого раздела."""

    return text.split("\n## ", 1)[0]


def test_every_checklist_item_is_closed() -> None:
    rows = _checklist_rows(SECURITY_DOC.read_text(encoding="utf-8"))

    assert len(rows) >= 15
    for row in rows:
        assert "| закрыт |" in row, row


def test_checklist_references_existing_tests() -> None:
    text = SECURITY_DOC.read_text(encoding="utf-8")
    references = set(REFERENCE_PATTERN.findall(text))

    assert references
    for path, name in references:
        file = BACKEND_DIR / path
        assert file.exists(), path
        if name:
            assert f"def {name}(" in file.read_text(encoding="utf-8"), (path, name)


def test_header_names_phase_five() -> None:
    """Шапка перечисляет Phase 5 и change движка workflow."""

    header = _header(SECURITY_DOC.read_text(encoding="utf-8"))

    assert "Phase 5" in header
    assert PHASE_FIVE_CHANGE in header


def test_checklist_covers_workflow_items() -> None:
    """Чеклист содержит пункты о движке workflow: плане, прогоне, попытке, бюджете."""

    rows = _checklist_rows(SECURITY_DOC.read_text(encoding="utf-8"))
    items = [_item_text(row).lower() for row in rows]
    workflow_items = [item for item in items if any(word in item for word in WORKFLOW_ITEM_WORDS)]

    assert len(workflow_items) >= WORKFLOW_ITEMS_MIN, workflow_items


def test_phase_five_residual_risks_are_documented() -> None:
    """Раздел остаточных рисков Phase 5 на месте."""

    text = SECURITY_DOC.read_text(encoding="utf-8")

    assert "## Остаточные риски Phase 5" in text
