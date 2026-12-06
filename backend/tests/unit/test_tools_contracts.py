"""Контракты слоя тулзов: пустой реестр не предлагает тулзы модели (D11).

Шов `app.agent.tools` — единственная точка входа рантайма в слой тулзов. Пока реестр
хода пуст, поведение Phase 2 сохраняется: модель не получает описаний тулзов, а любой
вызов тулза остаётся неизвестным.
"""

from __future__ import annotations

from app.agent.adapters import Done, Message
from app.agent.loop import call_model
from app.agent.tools import EMPTY_TOOL_REGISTRY, EmptyToolRegistry
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolBinding,
    ToolResult,
    ToolSpec,
)

from tests.agent_helpers import RecordingFactory, ScriptedAdapter, resolved_model


def test_empty_registry_has_no_definitions() -> None:
    """Пустой реестр: ни описаний, ни привязки по имени."""

    assert EMPTY_TOOL_REGISTRY.definitions() == ()
    assert EMPTY_TOOL_REGISTRY.get("fs_read") is None
    assert EmptyToolRegistry().get("shell_exec") is None


async def test_empty_registry_sends_no_tools_to_model() -> None:
    """Модель с поддержкой тулзов не получает описаний от пустого реестра."""

    resolved = resolved_model(supports_tools=True)
    adapter = ScriptedAdapter([Done("stop")])
    factory = RecordingFactory({resolved.provider.base_url: adapter})

    async for _ in call_model(
        chain=[resolved],
        messages=(Message.text("user", "привет"),),
        registry=EMPTY_TOOL_REGISTRY,
        factory=factory,
    ):
        pass

    assert adapter.requests[0].tools == ()


def test_binding_exposes_tool_description_for_the_model() -> None:
    """Привязка даёт описание тулза для запроса к модели."""

    spec = ToolSpec(
        name="fs_read",
        description="Чтение файла",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_ALLOWED,
    )
    binding = ToolBinding(spec=spec)

    assert binding.name == "fs_read"
    assert binding.kind == TOOL_KIND_BUILTIN
    definition = binding.definition()
    assert definition.name == "fs_read"
    assert definition.description == "Чтение файла"
    assert definition.parameters == spec.parameters


def test_tool_result_marks_error_without_failing_the_turn() -> None:
    """Ошибка тулза — результат для модели, а не отказ хода (D3)."""

    failed = ToolResult(content="нет такого файла", is_error=True, error_code="not_found")

    assert failed.is_error is True
    assert failed.error_code == "not_found"
    assert failed.content == "нет такого файла"
