"""Каталог ролей офиса: состав, наборы тулзов, контракты handoff и схемы payload (D2).

Каталог задан кодом: тест сверяет его с таблицей D2 из `design.md` и следит, чтобы
наборы тулзов ссылались на реальные имена каталога тулзов и на восемь тулзов офиса.
"""

from __future__ import annotations

import pytest
from app.bootstrap import all_tool_specs
from app.office.contracts import RoleContext
from app.office.roles import (
    CANONICAL_ROLE_KEYS,
    OFFICE_TOOL_NAMES,
    ROLE_KEYS,
    ROLES,
    TOOL_GROUPS,
    HandoffContract,
    all_handoff_payload_schemas,
    get_role,
    handoff_contract,
    handoff_payload_schema,
    role_exists,
)
from pydantic import BaseModel, ValidationError

EXPECTED_TOOLS: dict[str, frozenset[str]] = {
    "ceo": frozenset(
        {
            "task_create",
            "task_comment",
            "handoff",
            "artifact_list",
            "open_surface",
            *TOOL_GROUPS["repo_read"],
        }
    ),
    "team_lead": frozenset(
        {
            "task_comment",
            "handoff",
            "ask_human",
            "artifact_create",
            "artifact_list",
            "open_surface",
            "workflow_plan",
            *TOOL_GROUPS["repo_read"],
        }
    ),
    "analyst": frozenset(
        {
            "task_comment",
            "ask_human",
            "handoff",
            "artifact_create",
            "artifact_list",
            "read_file",
            "glob_files",
            "grep_search",
            "fs_read",
            "fs_list",
            "fs_search",
            "open_surface",
        }
    ),
    "developer": frozenset(
        {
            "task_comment",
            "ask_human",
            "handoff",
            "artifact_create",
            "artifact_list",
            "read_file",
            "edit_file",
            "apply_patch",
            "write_file",
            "delete_file",
            "move_file",
            "glob_files",
            "grep_search",
            "fs_read",
            "fs_list",
            "fs_search",
            "fs_write",
            "shell_exec",
            "git_status",
            "git_diff",
            "git_log",
            "git_commit",
            "git_push",
            "git_open_pr",
            "subagent_spawn",
            "open_surface",
        }
    ),
    "tester": frozenset(
        {
            "task_comment",
            "ask_human",
            "handoff",
            "request_acceptance",
            "artifact_create",
            "artifact_list",
            "read_file",
            "edit_file",
            "apply_patch",
            "write_file",
            "delete_file",
            "move_file",
            "glob_files",
            "grep_search",
            "fs_read",
            "fs_list",
            "fs_search",
            "fs_write",
            "shell_exec",
            "git_status",
            "git_diff",
            "git_log",
            "open_surface",
        }
    ),
    "coo": frozenset(
        {
            "imp_create",
            "task_comment",
            "artifact_create",
            "artifact_list",
            "open_surface",
            "coo_query_metrics",
            "coo_list_incident_samples",
            "coo_list_improvements",
            "coo_read_profile_config",
            "coo_read_workflow_plan",
        }
    ),
}

EXPECTED_MCP: dict[str, bool] = {
    "ceo": False,
    "team_lead": False,
    "analyst": False,
    "developer": True,
    "tester": True,
    "coo": False,
}

EXPECTED_HANDOFF: dict[str, frozenset[str]] = {
    "ceo": frozenset({"team_lead"}),
    "team_lead": frozenset({"analyst", "developer", "tester"}),
    "analyst": frozenset({"developer", "team_lead"}),
    "developer": frozenset({"tester", "analyst"}),
    "tester": frozenset({"developer", "team_lead"}),
    "coo": frozenset(),
}

BUILTIN_TOOL_NAMES = frozenset(spec.name for spec in all_tool_specs())


def test_catalog_contains_six_builtin_roles() -> None:
    """В каталоге 6 канонических профилей v2 + 6 legacy-алиасов."""

    assert set(ROLES) == set(ROLE_KEYS)
    assert CANONICAL_ROLE_KEYS == (
        "coordinator",
        "planner",
        "engineer",
        "reviewer",
        "qa_e2e",
        "ops",
    )
    assert len(ROLES) == 12


def test_role_keys_are_unique() -> None:
    """Ключи ролей уникальны: иначе одна роль заменила бы другую в каталоге."""

    assert len(ROLE_KEYS) == len(set(ROLE_KEYS))
    assert len(ROLES) == len(set(ROLES))
    for role in ROLES.values():
        assert ROLES[role.role_key] is role


def test_every_role_has_name_purpose_and_instructions() -> None:
    """У каждой роли есть имя, назначение и системный промпт (D2)."""

    for role in ROLES.values():
        assert role.name.strip(), role.role_key
        assert role.purpose.strip(), role.role_key
        assert role.instructions.strip(), role.role_key


def test_role_tool_sets_match_design_table() -> None:
    """Наборы тулзов ролей совпадают с таблицей D2."""

    for role_key, expected in EXPECTED_TOOLS.items():
        role = get_role(role_key)
        assert role is not None, role_key
        assert role.tool_names == expected, role_key


def test_role_tools_reference_existing_tool_names() -> None:
    """Наборы ролей ссылаются только на тулзы каталога и тулзы офиса."""

    allowed = BUILTIN_TOOL_NAMES | OFFICE_TOOL_NAMES
    for role in ROLES.values():
        for tool_name in role.tool_names:
            assert tool_name in allowed, (role.role_key, tool_name)


def test_office_tool_names_match_design() -> None:
    """Восемь тулзов офиса из D7: их набор задан кодом."""

    assert OFFICE_TOOL_NAMES == frozenset(
        {
            "task_create",
            "task_comment",
            "handoff",
            "ask_human",
            "request_acceptance",
            "artifact_create",
            "artifact_list",
            "open_surface",
        }
    )


def test_mcp_access_matches_design_table() -> None:
    """Признак доступа к MCP совпадает с таблицей D2."""

    for role_key, expected in EXPECTED_MCP.items():
        role = get_role(role_key)
        assert role is not None, role_key
        assert role.allow_mcp is expected, role_key


def test_handoff_targets_match_design_table() -> None:
    """Разрешённые handoff совпадают с таблицей D2."""

    for role_key, expected in EXPECTED_HANDOFF.items():
        role = get_role(role_key)
        assert role is not None, role_key
        assert role.handoff_targets == expected, role_key
        assert set(role.handoff_contracts) == expected, role_key


def test_handoff_contract_exists_only_for_allowed_pair() -> None:
    """Контракт передачи есть только у разрешённых пар ролей."""

    for from_role, targets in EXPECTED_HANDOFF.items():
        for to_role in ("ceo", "team_lead", "analyst", "developer", "tester", "coo"):
            contract = handoff_contract(from_role, to_role)
            if to_role in targets:
                assert isinstance(contract, HandoffContract), (from_role, to_role)
                assert contract.from_role == from_role
                assert contract.to_role == to_role
            else:
                assert contract is None, (from_role, to_role)


def test_every_contract_has_json_schema() -> None:
    """JSON Schema каждого контракта доступна и описывает объект."""

    schemas = all_handoff_payload_schemas()
    assert len(schemas) == 10

    for (from_role, to_role), schema in schemas.items():
        assert isinstance(schema, dict), (from_role, to_role)
        assert schema["type"] == "object", (from_role, to_role)
        assert schema["properties"], (from_role, to_role)
        assert schema.get("additionalProperties") is False, (from_role, to_role)
        assert handoff_payload_schema(from_role, to_role) == schema


def test_contract_payload_is_validated_by_schema() -> None:
    """Payload проверяется по схеме получателя: лишнее поле и неверный тип отклоняются."""

    contract = handoff_contract("ceo", "team_lead")
    assert contract is not None

    validated = contract.validate({"goal": "Сделать вход"})
    assert isinstance(validated, BaseModel)
    assert validated.model_dump()["goal"] == "Сделать вход"

    with pytest.raises(ValidationError):
        contract.validate({"goal": "Сделать вход", "unknown": "поле"})
    with pytest.raises(ValidationError):
        contract.validate({})


def test_payload_schema_is_absent_for_forbidden_handoff() -> None:
    """У запрещённой передачи схемы нет: её отклоняет проверка получателя."""

    assert handoff_payload_schema("ceo", "developer") is None
    assert handoff_payload_schema("coo", "ceo") is None
    assert handoff_payload_schema("unknown", "ceo") is None


def test_can_request_acceptance_matches_tool_set() -> None:
    """Право на приёмку есть у роли с тулзом request_acceptance."""

    for role in ROLES.values():
        expected = "request_acceptance" in role.tool_names
        assert role.can_request_acceptance is expected, role.role_key

    tester = get_role("tester")
    assert tester is not None
    assert tester.can_request_acceptance is True


def test_role_context_carries_catalog_values() -> None:
    """Контекст роли для сборки хода совпадает с каталогом (D1)."""

    tester = get_role("tester")
    assert tester is not None

    context = tester.to_context()
    assert isinstance(context, RoleContext)
    assert context.role_key == "tester"
    assert context.name == tester.name
    assert context.instructions == tester.instructions
    assert context.tool_names == tester.tool_names
    assert context.allow_mcp is tester.allow_mcp
    assert context.handoff_targets == tester.handoff_targets
    assert context.can_request_acceptance is tester.can_request_acceptance


def test_unknown_role_is_not_in_catalog() -> None:
    """Неизвестная роль в каталоге не находится."""

    assert get_role("marketing") is None
    assert role_exists("marketing") is False
    assert role_exists("ceo") is True
