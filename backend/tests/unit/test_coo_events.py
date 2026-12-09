"""События слоя COO: классы удержания и запрет приватных текстов в payload."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from app.coo.events import (
    COO_ANALYSIS_FINISHED,
    COO_ANALYSIS_STARTED,
    COO_FINDING_DETECTED,
    DEFINITIONS,
    IMP_CONVERTED,
    IMP_CREATED,
    IMP_DECIDED,
    register_coo_events,
)
from app.events.registry import (
    EventValidationError,
    get_latest_definition,
    validate_event,
)

WORKSPACE_ID = uuid.uuid4()
WINDOW_START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 2, tzinfo=UTC)


def _base() -> dict[str, str]:
    return {
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(WORKSPACE_ID),
        "project_id": str(uuid.uuid4()),
    }


def _payloads() -> dict[str, dict[str, object]]:
    analysis = {
        **_base(),
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "trigger": "periodic",
    }
    finding = {
        **_base(),
        "analysis_id": str(uuid.uuid4()),
        "kind": "cycle_time_outlier",
        "severity": "warning",
        "subject_type": "node_type",
        "subject_id": "agent",
        "metric_key": "cycle_time",
        "observed_value": 1200.0,
        "baseline_value": 400.0,
        "threshold": 900.0,
    }
    imp = {**_base(), "status": "proposed", "severity": "warning"}
    base = _base()
    return {
        COO_ANALYSIS_STARTED: analysis,
        COO_ANALYSIS_FINISHED: {**analysis, "status": "succeeded", "consistency": "current"},
        COO_FINDING_DETECTED: finding,
        IMP_CREATED: {**imp, "findings_count": 1},
        # Решение и конвертация не несут серьёзность: она остаётся в карточке IMP.
        IMP_DECIDED: {**base, "status": "accepted", "decision": "accepted"},
        IMP_CONVERTED: {**base, "status": "converted", "result_task_id": str(uuid.uuid4())},
    }


def test_definitions_cover_designed_types_and_retention_classes() -> None:
    register_coo_events()
    register_coo_events()

    classes = {definition.type: definition.retention_class for definition in DEFINITIONS}
    assert classes == {
        COO_ANALYSIS_STARTED: "metrics",
        COO_ANALYSIS_FINISHED: "metrics",
        COO_FINDING_DETECTED: "metrics",
        IMP_CREATED: "default",
        IMP_DECIDED: "audit",
        IMP_CONVERTED: "audit",
    }
    for event_type in classes:
        assert get_latest_definition(event_type) is not None


@pytest.mark.parametrize("event_type", sorted(_payloads()))
def test_valid_payload_is_accepted(event_type: str) -> None:
    definition, payload = validate_event(
        event_type=event_type,
        payload=_payloads()[event_type],
        workspace_id=WORKSPACE_ID,
    )

    assert definition.type == event_type
    assert payload["workspace_id"] == str(WORKSPACE_ID)


@pytest.mark.parametrize(
    ("event_type", "extra"),
    [
        (IMP_CREATED, {"title": "Ускорить ревью", "summary": "Сводка", "problem": "Проблема"}),
        (IMP_DECIDED, {"comment": "Не сейчас"}),
        (COO_FINDING_DETECTED, {"text": "Задача застряла", "task_title": "Название"}),
        (COO_ANALYSIS_FINISHED, {"summary": "Сводка анализа"}),
        (IMP_CONVERTED, {"task_title": "Название задачи"}),
    ],
)
def test_payload_with_private_text_is_rejected(event_type: str, extra: dict[str, str]) -> None:
    """Тексты IMP, задач и комментариев в журнал не попадают: лишние поля отклоняются (D16)."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=event_type,
            payload={**_payloads()[event_type], **extra},
            workspace_id=WORKSPACE_ID,
        )


def test_event_requires_workspace() -> None:
    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type=COO_FINDING_DETECTED,
            payload=_payloads()[COO_FINDING_DETECTED],
            workspace_id=None,
        )
