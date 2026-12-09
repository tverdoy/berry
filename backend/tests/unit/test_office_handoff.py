"""Универсальный конверт handoff v2: динамический enum `outcome`, `output_schema` и `split_handoff_input`."""

from __future__ import annotations

from app.office.context import HANDOFF_SUMMARY_KEY, split_handoff_input
from app.workflow.tools.handoff import _validate_envelope, build_workflow_handoff_spec


def test_dynamic_handoff_spec_injects_outcomes_and_output_schema() -> None:
    """Динамическая схема `handoff` содержит только допустимые `outcome` и `output_schema`."""

    schema = {
        "type": "object",
        "properties": {"severity": {"type": "string", "enum": ["low", "high"]}},
        "required": ["severity"],
        "additionalProperties": False,
    }
    spec = build_workflow_handoff_spec(
        allowed_outcomes=("success", "rework"),
        output_schema=schema,
    )

    assert spec.parameters["properties"]["outcome"]["enum"] == ["success", "rework"]
    assert spec.parameters["properties"]["details"] == schema
    assert "outcome" in spec.parameters["required"]
    assert "details" in spec.parameters["required"]
    assert "to_role" not in spec.parameters["required"]


def test_validate_envelope_accepts_universal_fields_and_schema() -> None:
    """Валидный универсальный конверт и `details` по `output_schema` проходят без ошибок."""

    schema = {
        "type": "object",
        "properties": {"verdict": {"type": "string", "enum": ["approved", "changes_requested"]}},
        "required": ["verdict"],
    }
    envelope, problems = _validate_envelope(
        arguments={
            "outcome": "success",
            "summary": "Ревью завершено",
            "artifacts": ["art-1"],
            "git_ref": "berry/task-123",
            "details": {"verdict": "approved"},
        },
        outcome="success",
        output_schema=schema,
    )

    assert problems == []
    assert envelope == {
        "outcome": "success",
        "summary": "Ревью завершено",
        "artifacts": ["art-1"],
        "git_ref": "berry/task-123",
        "details": {"verdict": "approved"},
    }


def test_validate_envelope_returns_exact_loc_paths_on_schema_violation() -> None:
    """Невалидный `details` возвращает точные пути `loc` каждого проблемного поля."""

    schema = {
        "type": "object",
        "properties": {
            "nested": {
                "type": "object",
                "properties": {"score": {"type": "integer", "minimum": 1}},
                "required": ["score"],
            }
        },
        "required": ["nested"],
    }
    _envelope, problems = _validate_envelope(
        arguments={"outcome": "success", "details": {"nested": {"score": 0}}},
        outcome="success",
        output_schema=schema,
    )

    assert len(problems) == 1
    assert problems[0]["loc"] == ["details", "nested", "score"]


def test_split_handoff_input_separates_summary() -> None:
    """Вход шага разделяется на сводку и payload."""

    summary, payload = split_handoff_input(
        {"goal": "Цель", "context": "Контекст", HANDOFF_SUMMARY_KEY: "Сводка"}
    )

    assert summary == "Сводка"
    assert payload == {"goal": "Цель", "context": "Контекст"}
    assert HANDOFF_SUMMARY_KEY not in payload


def test_split_handoff_input_without_summary() -> None:
    """Без сводки вход даёт пустую сводку и payload без зарезервированного ключа."""

    assert split_handoff_input(None) == ("", {})
    assert split_handoff_input({"goal": "Цель"}) == ("", {"goal": "Цель"})
