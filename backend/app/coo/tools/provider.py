"""Спецификация и провайдер тулзов слоя COO для `app.bootstrap` (v2, D7)."""

from __future__ import annotations

from collections.abc import Sequence

from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolRegistryBuilder,
    ToolSpec,
    TurnBootstrapContext,
)

IMP_CREATE_SPEC = ToolSpec(
    name="imp_create",
    description="Создать предложение улучшения по находкам анализа.",
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Название предложения: тема, по которой оно открыто.",
            },
            "summary": {
                "type": "string",
                "description": "Сводка предложения: что предлагается изменить.",
            },
            "problem": {
                "type": "string",
                "description": "Описание проблемы: в чём она и почему важна.",
            },
            "finding_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Идентификаторы находок анализа; доказательства собирает система.",
            },
        },
        "required": ["title", "summary", "problem", "finding_ids"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
    read_only=False,
)


class CooToolProvider:
    """Регистрация тулзов Engineering Ops / COO через протокол `ToolProvider`."""

    name = "coo"

    def specs(self) -> Sequence[ToolSpec]:
        return (IMP_CREATE_SPEC,)

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        from app.coo.tools.imp_create import ImpCreateTool

        _ = ctx
        builder.register(ImpCreateTool())
