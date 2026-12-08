"""Чеклист безопасности в docs/SECURITY.md закрыт и ссылается на существующие проверки."""

from __future__ import annotations

import re
from pathlib import Path

SECURITY_DOC = Path(__file__).resolve().parents[3] / "docs" / "SECURITY.md"
BACKEND_DIR = Path(__file__).resolve().parents[2]
REFERENCE_PATTERN = re.compile(r"`(tests/[\w/]+\.py)(?:::([\w]+))?`")
RESIDUAL_RISKS_HEADING = "## Остаточные риски Phase 8"

# Проверки границ Phase 6: закрытый проект в очередях, получатель уведомления,
# права и области токенов маршрутов поверхностей и секреты настроек.
PHASE_SIX_REFERENCES: tuple[str, ...] = (
    "tests/integration/test_surface_stream_security.py::test_workspace_queues_hide_restricted_project",
    "tests/integration/test_surface_stream_security.py::test_approval_queue_hides_restricted_project",
    "tests/integration/test_surface_stream_security.py::test_restricted_project_filter_is_not_found",
    "tests/integration/test_surface_stream_security.py::test_event_list_hides_notification_of_another_user",
    "tests/integration/test_surface_stream_security.py::test_entity_history_hides_notification_of_another_user",
    "tests/integration/test_surface_stream_security.py::test_event_list_filters_recipient_before_limit",
    "tests/integration/test_surface_stream.py::test_notification_is_delivered_only_to_recipient",
    "tests/integration/test_surface_stream.py::test_stream_narrows_to_project",
    "tests/integration/test_surface_stream.py::test_stream_without_events_read_scope_is_denied",
    "tests/integration/test_surface_stream.py::test_stream_payload_has_no_texts_and_observability_has_no_payload",
    "tests/integration/test_office_queues_routes.py::test_queues_without_scope_is_denied",
    "tests/integration/test_office_queues_routes.py::test_queues_without_approval_scope_is_denied",
    "tests/integration/test_office_queues_routes.py::test_queues_of_foreign_workspace_is_not_found",
    "tests/integration/test_surfaces_routes.py::test_surfaces_route_without_scope_is_denied",
    "tests/integration/test_surfaces_routes.py::test_surfaces_route_of_foreign_project_is_not_found",
    "tests/unit/test_policy.py::test_surface_read_scope_is_separate_from_stream_scope",
    "tests/unit/test_office_surfaces.py::test_event_payloads_carry_no_texts",
    "tests/unit/test_office_surfaces.py::test_surface_metrics_carry_no_payload",
    "tests/unit/test_office_surfaces.py::test_surface_span_carries_only_event_type",
    "tests/integration/test_providers_api.py::test_owner_creates_provider_and_gets_only_the_mask",
    "tests/integration/test_git_repositories.py::test_token_is_encrypted_and_masked",
    "tests/integration/test_mcp_service.py::test_secrets_are_encrypted_and_names_stay_open",
)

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


def _item_text(row: str) -> str:
    """Текст пункта чеклиста: второй столбец таблицы."""

    columns = row.split("|")
    return columns[2].strip() if len(columns) > 2 else ""


def _header(text: str) -> str:
    """Шапка документа: текст до первого раздела."""

    return text.split("\n## ", 1)[0]


def test_every_checklist_item_is_closed() -> None:
    rows = _checklist_rows(SECURITY_DOC.read_text(encoding="utf-8"))

    assert len(rows) >= 95
    for row in rows:
        assert "| закрыт |" in row, row


def test_checklist_covers_sandbox_docker_mode() -> None:
    """Чеклист закрывает пункт о режиме песочницы и ссылается на существующие проверки."""

    text = SECURITY_DOC.read_text(encoding="utf-8")

    assert "BERRY_SANDBOX_DOCKER_MODE" in text
    assert "sandbox_daemon_reachable" in text


def test_phase_six_boundaries_have_closed_checklist_rows() -> None:
    """Каждая граница Phase 6 закрыта пунктом чеклиста со ссылкой на проверку."""

    rows = _checklist_rows(SECURITY_DOC.read_text(encoding="utf-8"))
    for reference in PHASE_SIX_REFERENCES:
        assert any(reference in row for row in rows), reference
        assert any(reference in row and "| закрыт |" in row for row in rows), reference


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
