"""Каталог встроенных тулзов: состав, режимы, обязательный approval, схемы (D3, D7).

Каталог — единственный источник описаний тулзов для модели и для политики
проекта: проверяется, что он полон, непротиворечив и соответствует таблице
аргументов design.md. Отдельно проверяются тулзы офиса: режим по умолчанию
`allowed`, отсутствие потребности в песочнице и отключение тулза офиса политикой
проекта (D7).
"""

from __future__ import annotations

import uuid
from typing import Any, cast

from app.bootstrap import all_tool_specs
from app.office.contracts import ARTIFACT_KINDS
from app.tools.builtin.subagent import SUBAGENT_SPEC
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_KIND_SUBAGENT,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ToolSpec,
)
from app.tools.executor import catalog_specs
from app.tools.models import ProjectToolPolicy
from app.tools.policy import effective_mode
from app.tools.registry import build_registry
from sqlalchemy.ext.asyncio import AsyncSession

# Состав каталога v2: кодирование 2026 + совместимые fs_* + shell + git + офис + workflow + COO.
EXPECTED_TOOLS = (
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
    "task_create",
    "task_comment",
    "handoff",
    "ask_human",
    "request_acceptance",
    "artifact_create",
    "artifact_list",
    "open_surface",
    "workflow_plan",
    "imp_create",
    "coo_query_metrics",
    "coo_list_incident_samples",
    "coo_list_improvements",
    "coo_read_profile_config",
    "coo_read_workflow_plan",
)

# Тулзы офиса: задачи, handoff, вопросы, приёмка, артефакты и поверхности (D7).
OFFICE_TOOLS = (
    "task_create",
    "task_comment",
    "handoff",
    "ask_human",
    "request_acceptance",
    "artifact_create",
    "artifact_list",
    "open_surface",
)

# Тулз слоя COO: предложение улучшения по находкам анализа (D13).
COO_TOOLS = ("imp_create",)

# Обязательные аргументы по таблице аргументов v2 (D7).
REQUIRED_ARGUMENTS = {
    "read_file": ("path",),
    "edit_file": ("path", "old_string", "new_string"),
    "apply_patch": ("diff",),
    "write_file": ("path", "content"),
    "delete_file": ("path",),
    "move_file": ("src", "dst"),
    "glob_files": ("pattern",),
    "grep_search": ("pattern",),
    "fs_read": ("path",),
    "fs_list": (),
    "fs_search": ("pattern",),
    "fs_write": ("path", "content"),
    "shell_exec": ("command",),
    "git_status": (),
    "git_diff": (),
    "git_log": (),
    "git_commit": ("message",),
    "git_push": (),
    "git_open_pr": ("title",),
    "subagent_spawn": ("task",),
    "task_create": ("title",),
    "task_comment": ("content",),
    "handoff": (),
    "ask_human": ("question",),
    "request_acceptance": ("summary",),
    "artifact_create": ("kind", "title"),
    "artifact_list": (),
    "open_surface": ("surface",),
    "workflow_plan": ("plan",),
    "imp_create": ("title", "summary", "problem", "finding_ids"),
    "coo_query_metrics": (),
    "coo_list_incident_samples": (),
    "coo_list_improvements": (),
    "coo_read_profile_config": (),
    "coo_read_workflow_plan": (),
}

# Значения по умолчанию из таблицы аргументов design.md (D3).
ARGUMENT_DEFAULTS = {
    ("fs_list", "path"): ".",
    ("fs_search", "path"): ".",
    ("fs_search", "max_results"): 100,
    ("git_diff", "cached"): False,
    ("git_log", "limit"): 20,
}

PROJECT_ID = uuid.uuid4()


class _PolicyScalars:
    """Строки результата запроса политик."""

    def __init__(self, policies: list[ProjectToolPolicy]) -> None:
        self._policies = policies

    def all(self) -> list[ProjectToolPolicy]:
        return list(self._policies)


class _PolicyResult:
    """Результат запроса политики: одна строка или их список."""

    def __init__(self, policies: list[ProjectToolPolicy]) -> None:
        self._policies = policies

    def scalar_one_or_none(self) -> ProjectToolPolicy | None:
        return self._policies[0] if self._policies else None

    def scalars(self) -> _PolicyScalars:
        return _PolicyScalars(self._policies)


class _PolicySession:
    """Сессия под тест: политика проекта отключает указанный тулз."""

    def __init__(self, tool_name: str, mode: str) -> None:
        self._tool_name = tool_name
        self._mode = mode

    async def execute(self, statement: Any) -> _PolicyResult:
        return _PolicyResult(
            [
                ProjectToolPolicy(
                    project_id=PROJECT_ID,
                    tool_name=self._tool_name,
                    mode=self._mode,
                )
            ]
        )


def _spec(name: str) -> ToolSpec:
    for spec in all_tool_specs():
        if spec.name == name:
            return spec
    raise AssertionError(f"Тулз {name} отсутствует в каталоге")


def _session(tool_name: str, mode: str) -> AsyncSession:
    """Сессия под тест с переопределением режима одного тулза."""

    return cast(AsyncSession, _PolicySession(tool_name, mode))


def test_catalog_contains_all_builtin_tools() -> None:
    """Каталог описывает все встроенные тулзы v2 (D7)."""

    assert sorted(spec.name for spec in all_tool_specs()) == sorted(EXPECTED_TOOLS)


def test_catalog_tool_names_are_unique() -> None:
    """Имена тулзов уникальны: реестр хода ищет привязку по имени."""

    names = [spec.name for spec in all_tool_specs()]
    assert len(names) == len(set(names))


def test_executor_reads_the_same_catalog() -> None:
    """Исполнитель и каталог видят один набор тулзов."""

    assert tuple(catalog_specs()) == all_tool_specs()


def test_default_modes_match_design() -> None:
    """Режимы по умолчанию v2: кодирование и `shell_exec` — allowed; push/PR — approval_required."""

    for name in (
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
    ):
        assert _spec(name).default_mode == TOOL_MODE_ALLOWED, name
    for name in ("git_status", "git_diff", "git_log", "git_commit"):
        assert _spec(name).default_mode == TOOL_MODE_ALLOWED, name
    for name in ("git_push", "git_open_pr"):
        assert _spec(name).default_mode == TOOL_MODE_APPROVAL_REQUIRED, name
    assert _spec("subagent_spawn").default_mode == TOOL_MODE_ALLOWED


def test_configurable_trust_policies_and_read_only_flags() -> None:
    """`shell_exec`, `git_push`, `git_open_pr` настраиваются политикой; read-only отмечены (D7)."""

    for name in ("shell_exec", "git_push", "git_open_pr"):
        assert _spec(name).approval_mandatory is False, name
    for name in (
        "read_file",
        "glob_files",
        "grep_search",
        "fs_read",
        "fs_list",
        "fs_search",
        "git_status",
        "git_diff",
        "git_log",
        "artifact_list",
    ):
        assert _spec(name).read_only is True, name
    for name in ("edit_file", "apply_patch", "write_file", "shell_exec", "git_commit"):
        assert _spec(name).read_only is False, name


def test_tools_requiring_sandbox_are_marked() -> None:
    """Рабочая копия и контейнер нужны файловым, командным и git-тулзам."""

    for name in ("fs_read", "fs_write", "shell_exec", "git_commit"):
        assert _spec(name).requires_sandbox is True
    assert _spec("subagent_spawn").requires_sandbox is False


def test_all_schemas_forbid_additional_properties() -> None:
    """Лишний аргумент не проходит схему: additionalProperties выключен (D3)."""

    for spec in all_tool_specs():
        assert spec.parameters.get("type") == "object", spec.name
        assert spec.parameters.get("additionalProperties") is False, spec.name


def test_required_arguments_match_design() -> None:
    """Обязательные аргументы совпадают с таблицей аргументов design.md."""

    for name, required in REQUIRED_ARGUMENTS.items():
        spec = _spec(name)
        assert tuple(spec.parameters.get("required", ())) == required, name


def test_optional_arguments_have_design_defaults() -> None:
    """Необязательные аргументы с умолчанием из таблицы аргументов design.md."""

    for (name, argument), default in ARGUMENT_DEFAULTS.items():
        properties = _spec(name).parameters.get("properties", {})
        assert argument in properties, f"{name}.{argument}"
        assert properties[argument].get("default") == default, f"{name}.{argument}"


def test_argument_properties_are_typed() -> None:
    """Каждый аргумент объявлен с типом: схема пригодна для проверки аргументов."""

    for spec in all_tool_specs():
        for argument, schema in spec.parameters.get("properties", {}).items():
            assert isinstance(schema, dict), f"{spec.name}.{argument}"
            assert "type" in schema, f"{spec.name}.{argument}"


def test_subagent_spec_is_reused_from_builtin() -> None:
    """Спека саб-агента переиспользуется из модуля реализации (D9)."""

    assert SUBAGENT_SPEC in all_tool_specs()
    assert _spec("subagent_spawn").kind == TOOL_KIND_SUBAGENT


def test_office_tools_are_in_catalog() -> None:
    """Каталог содержит восемь тулзов офиса (D7)."""

    names = {spec.name for spec in all_tool_specs()}
    for name in OFFICE_TOOLS:
        assert name in names, name
    assert len(OFFICE_TOOLS) == 8


def test_office_tools_default_mode_is_allowed() -> None:
    """Режим по умолчанию тулзов офиса — allowed: подтверждает человек офиса (D7)."""

    for name in OFFICE_TOOLS:
        assert _spec(name).default_mode == TOOL_MODE_ALLOWED, name


def test_office_tools_do_not_require_sandbox() -> None:
    """Тулзы офиса не работают с рабочей копией: песочница им не нужна (D7)."""

    for name in OFFICE_TOOLS:
        assert _spec(name).requires_sandbox is False, name


def test_office_tools_are_builtin_without_mandatory_approval() -> None:
    """Тулзы офиса — встроенные и без обязательного подтверждения (D7)."""

    for name in OFFICE_TOOLS:
        spec = _spec(name)
        assert spec.kind == TOOL_KIND_BUILTIN, name
        assert spec.approval_mandatory is False, name


def test_office_tools_have_descriptions() -> None:
    """У каждого тулза офиса есть описание для модели."""

    for name in OFFICE_TOOLS:
        assert _spec(name).description.strip(), name


def test_office_tools_have_no_unexpected_arguments() -> None:
    """Схемы тулзов офиса запрещают лишние аргументы (D3)."""

    for name in OFFICE_TOOLS:
        spec = _spec(name)
        assert spec.parameters.get("additionalProperties") is False, name
        required = set(spec.parameters.get("required", ()))
        assert required <= set(spec.parameters.get("properties", {})), name


def test_artifact_kind_enum_matches_office_contract() -> None:
    """Вид артефакта в схеме совпадает с видами офисного контракта (D9)."""

    properties = _spec("artifact_create").parameters.get("properties", {})
    assert properties["kind"].get("enum") == list(ARTIFACT_KINDS)


def test_planning_tool_is_allowed_and_needs_no_sandbox() -> None:
    """Тулз планирования движка: режим allowed, песочница не нужна (D6)."""

    spec = _spec("workflow_plan")
    assert spec.kind == TOOL_KIND_BUILTIN
    assert spec.default_mode == TOOL_MODE_ALLOWED
    assert spec.approval_mandatory is False
    assert spec.requires_sandbox is False
    assert spec.description.strip()


def test_planning_tool_takes_plan_and_summary() -> None:
    """Аргументы тулза планирования: план и необязательное описание изменений (D7)."""

    spec = _spec("workflow_plan")
    properties = spec.parameters["properties"]
    assert set(properties) == {"plan", "summary"}
    assert properties["plan"]["type"] == "object"
    assert set(properties["plan"]["properties"]) == {"start", "nodes", "edges", "limits"}
    assert properties["summary"]["type"] == "string"


def test_coo_tool_is_in_catalog() -> None:
    """Каталог содержит тулз создания предложения улучшения (D13)."""

    names = {spec.name for spec in all_tool_specs()}
    for name in COO_TOOLS:
        assert name in names, name


def test_coo_tool_default_mode_is_allowed() -> None:
    """Режим по умолчанию тулза COO — allowed: решение принимает человек (D13)."""

    for name in COO_TOOLS:
        assert _spec(name).default_mode == TOOL_MODE_ALLOWED, name


def test_coo_tool_does_not_require_sandbox() -> None:
    """Тулз COO работает с состоянием проекта: песочница ему не нужна (D13)."""

    for name in COO_TOOLS:
        assert _spec(name).requires_sandbox is False, name


def test_coo_tool_is_builtin_without_mandatory_approval() -> None:
    """Тулз COO — встроенный и без обязательного подтверждения (D13)."""

    for name in COO_TOOLS:
        spec = _spec(name)
        assert spec.kind == TOOL_KIND_BUILTIN, name
        assert spec.approval_mandatory is False, name


def test_coo_tool_takes_only_formulation_and_finding_ids() -> None:
    """Тулз COO принимает формулировку и идентификаторы находок, не числа (D13)."""

    for name in COO_TOOLS:
        spec = _spec(name)
        assert spec.parameters.get("additionalProperties") is False, name
        assert set(spec.parameters.get("properties", {})) == {
            "title",
            "summary",
            "problem",
            "finding_ids",
            "analysis_id",
            "category",
            "proposed_change",
            "dedup_key",
        }, name
        assert spec.description.strip(), name


async def test_project_policy_disables_office_tool() -> None:
    """Политика проекта отключает тулз офиса: режим `disabled` (D7)."""

    spec = _spec("task_create")
    session = _session("task_create", TOOL_MODE_DISABLED)

    mode = await effective_mode(session, project_id=PROJECT_ID, spec=spec)

    assert mode == TOOL_MODE_DISABLED


async def test_disabled_office_tool_is_not_offered_to_model() -> None:
    """Отключённый тулз офиса не попадает в описания модели, но остаётся известен."""

    session = _session("task_create", TOOL_MODE_DISABLED)

    registry = await build_registry(session, project_id=PROJECT_ID, builtins={})

    assert "task_create" not in {definition.name for definition in registry.definitions()}
    assert registry.get("task_create") is not None
