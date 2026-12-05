"""Чеклист безопасности в docs/SECURITY.md закрыт и ссылается на существующие проверки."""

from __future__ import annotations

import re
from pathlib import Path

SECURITY_DOC = Path(__file__).resolve().parents[3] / "docs" / "SECURITY.md"
BACKEND_DIR = Path(__file__).resolve().parents[2]
REFERENCE_PATTERN = re.compile(r"`(tests/[\w/]+\.py)(?:::([\w]+))?`")


def _checklist_rows(text: str) -> list[str]:
    """Строки таблицы чеклиста: начинаются с номера и содержат ссылки на тесты."""

    return [
        line
        for line in text.splitlines()
        if line.startswith("| ") and "tests/" in line and line[2:3].isdigit()
    ]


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
