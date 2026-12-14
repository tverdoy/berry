"""Спецификации и провайдер тулзов Engineering Ops / COO для `app.bootstrap` (v2, D7, D12)."""

from __future__ import annotations

from collections.abc import Sequence

from app.coo.contracts import IMP_CATEGORIES
from app.coo.tools.diagnostics import (
    DIAGNOSTIC_TOOL_SPECS,
    CooListImprovementsTool,
    CooListIncidentSamplesTool,
    CooQueryMetricsTool,
    CooReadProfileConfigTool,
    CooReadWorkflowPlanTool,
)
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolRegistryBuilder,
    ToolSpec,
    TurnBootstrapContext,
)

IMP_CREATE_SPEC = ToolSpec(
    name="imp_create",
    description="Создать доказательное предложение улучшения по находкам текущего анализа.",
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
            "analysis_id": {
                "type": "string",
                "description": "Идентификатор текущего анализа, которому принадлежат находки.",
            },
            "category": {
                "type": "string",
                "enum": list(IMP_CATEGORIES),
                "description": (
                    "Категория улучшения (prompt, playbook, model, environment, policy, process)."
                ),
            },
            "proposed_change": {
                "type": "string",
                "description": (
                    "Конкретное предлагаемое изменение промпта, плейбука, модели или среды."
                ),
            },
            "dedup_key": {
                "type": "string",
                "description": (
                    "Стабильный ключ дедупликации для предотвращения повтора отклонённых идей."
                ),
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
        return (IMP_CREATE_SPEC, *DIAGNOSTIC_TOOL_SPECS)

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        from app.coo.tools.imp_create import ImpCreateTool

        _ = ctx
        builder.register(ImpCreateTool())
        builder.register(CooQueryMetricsTool())
        builder.register(CooListIncidentSamplesTool())
        builder.register(CooListImprovementsTool())
        builder.register(CooReadProfileConfigTool())
        builder.register(CooReadWorkflowPlanTool())
