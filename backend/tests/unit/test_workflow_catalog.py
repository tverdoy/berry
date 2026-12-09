"""Каталог типов нод: состав, уникальность ключей и JSON Schema плана (D3)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.workflow import catalog
from app.workflow.contracts import NODE_TYPES
from pydantic import ValidationError

COMMON_FIELDS = {"key", "title", "max_attempts", "max_retries", "type"}


def _plan() -> dict[str, Any]:
    return {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {
                "key": "checks",
                "type": "gate",
                "title": "Проверки",
                "checks": [{"kind": "artifact_exists", "artifact_kind": "report"}],
            },
            {
                "key": "question",
                "type": "question",
                "title": "Уточнение",
                "question": "Какой порт занять?",
            },
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "checks", "condition": "success"},
            {"from_key": "checks", "to_key": "question", "condition": "success"},
            {"from_key": "question", "to_key": "approve", "condition": "success"},
        ],
        "limits": {"max_iterations": 10},
    }


def test_catalog_covers_every_node_type() -> None:
    assert catalog.node_types() == NODE_TYPES
    assert set(catalog.NODE_MODELS) == set(NODE_TYPES)
    assert set(catalog.NODE_PARAMETERS) == set(NODE_TYPES)
    assert set(catalog.NODE_REQUIRED_PARAMETERS) == set(NODE_TYPES)


def test_catalog_keys_are_unique() -> None:
    keys = list(catalog.NODE_MODELS)
    assert len(keys) == len(set(keys))


def test_parameters_match_models() -> None:
    """Параметры каталога совпадают с полями моделей: расхождение ловится здесь."""

    for node_type, model in catalog.NODE_MODELS.items():
        fields = set(model.model_fields) - COMMON_FIELDS
        assert set(catalog.NODE_PARAMETERS[node_type]) == fields, node_type
        required = {
            name for name, info in model.model_fields.items() if info.is_required()
        } - COMMON_FIELDS
        assert set(catalog.NODE_REQUIRED_PARAMETERS[node_type]) == required, node_type


def test_node_model_lookup() -> None:
    assert catalog.node_model("agent") is catalog.AgentNode
    assert catalog.node_model("gate") is catalog.GateNode
    assert catalog.node_model("unknown") is None


def test_gate_check_kinds_are_fixed() -> None:
    assert catalog.GATE_CHECK_KINDS == ("artifact_exists", "artifact_count_min")


def test_plan_json_schema_describes_definition() -> None:
    schema = catalog.plan_json_schema()

    assert schema["type"] == "object"
    assert {"start", "nodes", "edges", "limits"} <= set(schema["properties"])
    for name in ("AgentNode", "HumanApprovalNode", "GateNode", "QuestionNode"):
        assert name in schema["$defs"], name
    assert "discriminator" in json.dumps(schema)


def test_valid_plan_parses_and_finds_nodes_and_edges() -> None:
    plan = catalog.PlanDefinition.model_validate(_plan())

    assert plan.start == "analyst"
    assert plan.node_keys() == ("analyst", "checks", "question", "approve")
    assert plan.node("approve") is not None
    assert plan.node("missing") is None
    edge = plan.edge_for("analyst", "success")
    assert edge is not None
    assert edge.to_key == "checks"
    assert plan.edge_for("analyst", "rework") is None
    assert plan.limits.max_iterations == 10


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        catalog.PlanDefinition.model_validate({**_plan(), "unknown": 1})


def test_unknown_node_type_is_rejected_by_schema() -> None:
    plan = _plan()
    plan["nodes"] = [{"key": "analyst", "type": "unknown", "title": "Аналитик"}]

    with pytest.raises(ValidationError):
        catalog.PlanDefinition.model_validate(plan)


def test_unknown_artifact_kind_is_rejected() -> None:
    plan = _plan()
    plan["nodes"] = [
        {
            "key": "checks",
            "type": "gate",
            "title": "Проверки",
            "checks": [{"kind": "artifact_exists", "artifact_kind": "unknown"}],
        }
    ]

    with pytest.raises(ValidationError):
        catalog.PlanDefinition.model_validate(plan)
