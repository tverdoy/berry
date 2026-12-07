"""Документ docs/EVENT_LOG.md перечисляет все зарегистрированные типы событий."""

from __future__ import annotations

from pathlib import Path

from app.agent.events import DEFINITIONS as AGENT_DEFINITIONS
from app.coo.events import DEFINITIONS as COO_DEFINITIONS
from app.identity.events import DEFINITIONS as IDENTITY_DEFINITIONS
from app.office.events import DEFINITIONS as OFFICE_DEFINITIONS
from app.tools.events import DEFINITIONS as TOOLS_DEFINITIONS
from app.workflow.events import DEFINITIONS as WORKFLOW_DEFINITIONS

EVENT_LOG_DOC = Path(__file__).resolve().parents[3] / "docs" / "EVENT_LOG.md"


def test_event_log_doc_lists_every_registered_type() -> None:
    text = EVENT_LOG_DOC.read_text(encoding="utf-8")

    definitions = (
        *IDENTITY_DEFINITIONS,
        *AGENT_DEFINITIONS,
        *TOOLS_DEFINITIONS,
        *OFFICE_DEFINITIONS,
        *WORKFLOW_DEFINITIONS,
        *COO_DEFINITIONS,
    )

    for definition in definitions:
        assert f"| `{definition.type}` |" in text, definition.type


def test_event_log_doc_describes_new_schema_version() -> None:
    """Версия 2 события запуска песочницы описана с полем режима (D3)."""

    text = EVENT_LOG_DOC.read_text(encoding="utf-8")

    assert "`sandbox.run_started` (v2)" in text
    assert "`docker_mode`" in text
    assert "не переписывается" in text
