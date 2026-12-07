"""Чеклист безопасности в docs/SECURITY.md закрыт и ссылается на существующие проверки."""

from __future__ import annotations

import re
from pathlib import Path

SECURITY_DOC = Path(__file__).resolve().parents[3] / "docs" / "SECURITY.md"
BACKEND_DIR = Path(__file__).resolve().parents[2]
REFERENCE_PATTERN = re.compile(r"`(tests/[\w/]+\.py)(?:::([\w]+))?`")
RESIDUAL_RISKS_HEADING = "## Остаточные риски Phase 8"


def _checklist_rows(text: str) -> list[str]:
    """Строки таблицы чеклиста: начинаются с номера и содержат ссылки на тесты."""

    return [
        line
        for line in text.splitlines()
        if line.startswith("| ") and "tests/" in line and line[2:3].isdigit()
    ]


def _section(text: str, heading: str) -> str:
    """Тело раздела до следующего заголовка второго уровня."""

    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def _risk_blocks(section: str) -> list[str]:
    """Блоки остаточных рисков: пункт списка и его продолжение."""

    blocks: list[str] = []
    for line in section.splitlines():
        if line.startswith("- "):
            blocks.append(line)
        elif blocks:
            blocks[-1] = f"{blocks[-1]} {line.strip()}"
    return blocks


def test_every_checklist_item_is_closed() -> None:
    rows = _checklist_rows(SECURITY_DOC.read_text(encoding="utf-8"))

    assert len(rows) >= 15
    for row in rows:
        assert "| закрыт |" in row, row


def test_checklist_covers_sandbox_docker_mode() -> None:
    """Чеклист закрывает пункт о режиме песочницы и ссылается на существующие проверки."""

    text = SECURITY_DOC.read_text(encoding="utf-8")

    assert "BERRY_SANDBOX_DOCKER_MODE" in text
    assert "sandbox_daemon_reachable" in text


def test_checklist_references_existing_tests() -> None:
    text = SECURITY_DOC.read_text(encoding="utf-8")
    references = set(REFERENCE_PATTERN.findall(text))

    assert references
    for path, name in references:
        file = BACKEND_DIR / path
        assert file.exists(), path
        if name:
            assert f"def {name}(" in file.read_text(encoding="utf-8"), (path, name)


def test_checklist_covers_phase_eight_controls() -> None:
    """Чеклист закрывает контроли Phase 8: режим песочницы, пул ожидания, бэкап."""

    text = SECURITY_DOC.read_text(encoding="utf-8")
    rows = _checklist_rows(text)

    for marker in ("режим песочницы", "пул ожидания", "бэкап"):
        assert any(marker in row.lower() for row in rows), marker


def test_phase_eight_residual_risks_have_decisions() -> None:
    """Остаточные риски Phase 8 перечислены, по каждому записано решение."""

    text = SECURITY_DOC.read_text(encoding="utf-8")
    assert RESIDUAL_RISKS_HEADING in text

    blocks = _risk_blocks(_section(text, RESIDUAL_RISKS_HEADING))

    assert len(blocks) >= 3
    for block in blocks:
        assert "Решение:" in block, block


def test_phase_eight_security_review_needs_human_confirmation() -> None:
    """Закрытие ревью безопасности Phase 8 подтверждает человек."""

    text = SECURITY_DOC.read_text(encoding="utf-8")
    section = _section(text, RESIDUAL_RISKS_HEADING)

    assert "подтверждает человек" in section
