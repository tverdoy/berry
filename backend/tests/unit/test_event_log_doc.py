"""Документ docs/EVENT_LOG.md перечисляет все зарегистрированные типы событий."""

from __future__ import annotations

from pathlib import Path

import app.agent  # регистрация типов событий agent runtime и провайдеров
import app.identity  # noqa: F401 - регистрация типов событий identity
from app.agent.events import DEFINITIONS as AGENT_DEFINITIONS
from app.identity.events import DEFINITIONS as IDENTITY_DEFINITIONS

EVENT_LOG_DOC = Path(__file__).resolve().parents[3] / "docs" / "EVENT_LOG.md"


def test_event_log_doc_lists_every_registered_type() -> None:
    text = EVENT_LOG_DOC.read_text(encoding="utf-8")

    for definition in (*IDENTITY_DEFINITIONS, *AGENT_DEFINITIONS):
        assert f"| `{definition.type}` |" in text, definition.type
