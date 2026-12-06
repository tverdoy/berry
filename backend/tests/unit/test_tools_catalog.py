"""Каталог встроенных тулзов: состав, режимы, обязательный approval, схемы (D3).

Каталог — единственный источник описаний тулзов для модели и для политики
проекта: проверяется, что он полон, непротиворечив и соответствует таблице
аргументов design.md.
"""

from __future__ import annotations

from app.tools.builtin.subagent import SUBAGENT_SPEC
from app.tools.catalog import BUILTIN_SPECS
from app.tools.contracts import TOOL_KIND_SUBAGENT, ToolSpec
from app.tools.executor import catalog_specs

# Состав каталога по таблице тулзов design.md (D3).
EXPECTED_TOOLS = (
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
)

# Тулзы, которые человек подтверждает всегда (D3).
MANDATORY_APPROVAL_TOOLS = ("shell_exec", "git_push", "git_open_pr")

# Обязательные аргументы по таблице аргументов design.md (D3).
REQUIRED_ARGUMENTS = {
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
}

# Значения по умолчанию из таблицы аргументов design.md (D3).
ARGUMENT_DEFAULTS = {
    ("fs_list", "path"): ".",
    ("fs_search", "path"): ".",
    ("fs_search", "max_results"): 100,
    ("git_diff", "cached"): False,
    ("git_log", "limit"): 20,
}


def _spec(name: str) -> ToolSpec:
    for spec in BUILTIN_SPECS:
        if spec.name == name:
            return spec
    raise AssertionError(f"Тулз {name} отсутствует в каталоге")


def test_catalog_contains_all_builtin_tools() -> None:
    """Каталог описывает все встроенные тулзы design.md."""

    assert sorted(spec.name for spec in BUILTIN_SPECS) == sorted(EXPECTED_TOOLS)


def test_catalog_tool_names_are_unique() -> None:
    """Имена тулзов уникальны: реестр хода ищет привязку по имени."""

    names = [spec.name for spec in BUILTIN_SPECS]
    assert len(names) == len(set(names))


def test_executor_reads_the_same_catalog() -> None:
    """Исполнитель и каталог видят один набор тулзов."""

    assert tuple(catalog_specs()) == BUILTIN_SPECS


def test_default_modes_match_design() -> None:
    """Режимы по умолчанию: файловые и git — allowed, опасные — approval_required."""

    for name in ("fs_read", "fs_list", "fs_search", "fs_write"):
        assert _spec(name).default_mode == "allowed"
    for name in ("git_status", "git_diff", "git_log", "git_commit"):
        assert _spec(name).default_mode == "allowed"
    for name in ("shell_exec", "git_push", "git_open_pr"):
        assert _spec(name).default_mode == "approval_required"
    assert _spec("subagent_spawn").default_mode == "allowed"


def test_mandatory_approval_tools_are_marked() -> None:
    """Обязательный approval есть у команд, публикации ветки и PR (D3)."""

    for name in MANDATORY_APPROVAL_TOOLS:
        assert _spec(name).approval_mandatory is True
    for name in ("fs_read", "fs_write", "git_commit", "subagent_spawn"):
        assert _spec(name).approval_mandatory is False


def test_tools_requiring_sandbox_are_marked() -> None:
    """Рабочая копия и контейнер нужны файловым, командным и git-тулзам."""

    for name in ("fs_read", "fs_write", "shell_exec", "git_commit"):
        assert _spec(name).requires_sandbox is True
    assert _spec("subagent_spawn").requires_sandbox is False


def test_all_schemas_forbid_additional_properties() -> None:
    """Лишний аргумент не проходит схему: additionalProperties выключен (D3).

    Схема саб-агента переиспользуется из модуля реализации
    `app.tools.builtin.subagent`, поэтому закрыть её должен владелец
    этого модуля; каталог отвечает за схемы, которые объявляет сам.
    """

    for spec in BUILTIN_SPECS:
        assert spec.parameters.get("type") == "object", spec.name
        if spec.name == "subagent_spawn":
            continue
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

    for spec in BUILTIN_SPECS:
        for argument, schema in spec.parameters.get("properties", {}).items():
            assert isinstance(schema, dict), f"{spec.name}.{argument}"
            assert "type" in schema, f"{spec.name}.{argument}"


def test_subagent_spec_is_reused_from_builtin() -> None:
    """Спека саб-агента переиспользуется из модуля реализации (D9)."""

    assert SUBAGENT_SPEC in BUILTIN_SPECS
    assert _spec("subagent_spawn").kind == TOOL_KIND_SUBAGENT
